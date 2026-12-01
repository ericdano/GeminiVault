"""
Gemini prompt pipeline: Google Vault (via GAM7) -> XML -> PostgreSQL.

Commands
--------
  python gemini_vault.py initdb
      Create tables/indexes/views from schema.sql.

  python gemini_vault.py backfill --start 2026-08-01 [--end 2026-11-28] [--chunk-days 31] [--wait]
      Create one Vault export per OU per date chunk, then (optionally) wait for
      them and load them.

  python gemini_vault.py daily [--wait]
      Create an export for YESTERDAY for each OU (skipped if one already exists),
      then download/parse/load every export that has completed.
      Exports still running are left PENDING and picked up on the next run.

  python gemini_vault.py process [--wait]
      Only check pending exports and load the ones that are complete.

  python gemini_vault.py status
      Show the export-tracking table.

  python gemini_vault.py refresh-students
      Reload the students table (name, OU, school) from GAM. Also runs at the
      start of every daily run.

  python gemini_vault.py parse <folder>
      Parse a folder of already-downloaded XML into the DB (no Vault calls).

Configuration lives in config.ini (copy config.example.ini).
"""

import argparse
import configparser
import csv
import hashlib
import io
import json
import logging
import os
import re
import shutil
import smtplib
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

import psycopg

BASE_DIR = Path(__file__).resolve().parent
log = logging.getLogger("gemini_vault")


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
class Config:
    def __init__(self, path: Path):
        if not path.exists():
            sys.exit(f"Config file not found: {path} (copy config.example.ini to config.ini)")
        cp = configparser.ConfigParser()
        cp.read(path, encoding="utf-8")

        self.gam = cp.get("gam", "gam_path", fallback=r"C:\GAM7\gam.exe")
        self.matter_id = cp.get("gam", "matter_id")
        self.ous = [o.strip() for o in cp.get("gam", "org_units", fallback="/Students").split(",") if o.strip()]
        # Vault fails Gemini exports on very large OUs, so by default each listed
        # OU is replaced by its direct child OUs (each export includes sub-OUs).
        self.expand_children = cp.getboolean("gam", "expand_children", fallback=True)
        self.tz = cp.get("gam", "timezone", fallback="America/Los_Angeles")
        self.poll_seconds = cp.getint("gam", "poll_seconds", fallback=300)
        self.max_wait_minutes = cp.getint("gam", "max_wait_minutes", fallback=240)

        self.download_dir = Path(cp.get("paths", "download_dir", fallback=str(BASE_DIR / "downloads")))
        self.log_dir = Path(cp.get("paths", "log_dir", fallback=str(BASE_DIR / "logs")))
        self.keep_downloads = cp.getboolean("paths", "keep_downloads", fallback=False)

        # Email reports through an SMTP relay (no authentication).
        self.email_enabled = cp.getboolean("email", "enabled", fallback=False)
        self.email_notify = cp.get("email", "notify", fallback="always").lower()  # always|errors|never
        self.smtp_server = cp.get("email", "smtp_server", fallback="")
        self.smtp_port = cp.getint("email", "smtp_port", fallback=25)
        self.email_from = cp.get("email", "from", fallback="")
        self.email_to = cp.get("email", "to", fallback="")
        if self.email_enabled and not (self.smtp_server and self.email_from and self.email_to):
            sys.exit("[email] is enabled but smtp_server, from or to is missing in config.ini")

        self.dsn = cp.get("postgres", "dsn")
        # Allow the password to come from the environment instead of the file.
        pw = os.environ.get("GEMINI_PG_PASSWORD")
        if pw and "password" not in self.dsn:
            self.dsn += f" password={pw}"


# --------------------------------------------------------------------------- #
# GAM helpers
# --------------------------------------------------------------------------- #
def run_gam(cfg: Config, args: list[str], check: bool = True) -> str:
    cmd = [cfg.gam] + args
    log.debug("GAM: %s", " ".join(cmd))
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if check and proc.returncode != 0:
        raise RuntimeError(f"GAM failed ({proc.returncode}): {' '.join(args)}\n{proc.stdout}\n{proc.stderr}")
    return proc.stdout


def resolve_ous(cfg: Config) -> list[str]:
    """Expand each configured OU into its direct child OUs (if enabled).

    Vault FAILS Gemini exports for OUs with no users, so child OUs with no users
    anywhere beneath them are skipped. GAM's minusercount only counts users placed
    directly in an OU, so we list every OU (any depth) that directly holds users
    and keep each child that is, or contains, one of those.
    """
    if not cfg.expand_children:
        return cfg.ous

    def gam_ou_paths(args):
        out = run_gam(cfg, ["print", "orgs"] + args + ["fields", "orgunitpath"])
        return [r["orgUnitPath"] for r in csv.DictReader(io.StringIO(out)) if r.get("orgUnitPath")]

    result = []
    for ou in cfg.ous:
        children = gam_ou_paths(["fromparent", ou, "toplevelonly"])
        if not children:
            result.append(ou)
            continue
        populated = gam_ou_paths(["fromparent", ou, "minusercount", "1"])
        keep = [c for c in children if any(p == c or p.startswith(c + "/") for p in populated)]
        if any(p == ou for p in populated):
            log.warning("%s has users directly in it; they are NOT covered by child-OU exports.", ou)
        log.info("Expanded %s into %d child OUs with users (skipped %d empty: %s)",
                 ou, len(keep), len(children) - len(keep),
                 ", ".join(c for c in children if c not in keep))
        result.extend(keep)
    return result


def gam_create_export(cfg: Config, ou: str, start: date, end_exclusive: date) -> str:
    # How Vault applies the window to Gemini (verified Nov 2026 by comparing turn
    # timestamps with the query): GAM sends plain dates as midnight UTC (it also
    # drops any offset you give it), and Vault then treats start/end as whole
    # calendar days in `timezone`, with the END DATE INCLUDED. It returns every
    # conversation with activity in that range, including the conversation's
    # earlier turns. So "start D, end D+1" covers D and D+1 (up to export time).
    # Consecutive runs therefore overlap by a day, which is deliberate: no gaps,
    # and the prompt_hash de-duplication drops the repeats.
    name = f"Gemini {ou} {start.isoformat()} to {(end_exclusive - timedelta(days=1)).isoformat()}"
    out = run_gam(cfg, [
        "create", "vaultexport", "matter", f"uid:{cfg.matter_id}",
        "name", name,
        "corpus", "gemini",
        "orgunit", ou,
        "scope", "all_data",
        "start", start.isoformat(),
        "end", end_exclusive.isoformat(),
        "timezone", cfg.tz,
        "returnidonly",
    ])
    export_id = out.strip().splitlines()[-1].strip() if out.strip() else ""
    if not export_id or " " in export_id:
        raise RuntimeError(f"Could not read export id from GAM output:\n{out}")
    log.info("Created export %s (%s)", export_id, name)
    return export_id


def gam_export_info(cfg: Config, export_id: str) -> dict:
    out = run_gam(cfg, ["info", "vaultexport", f"uid:{export_id}", "matter", f"uid:{cfg.matter_id}",
                        "fields", "id,name,status,stats", "formatjson"])
    start, end = out.find("{"), out.rfind("}")
    if start == -1:
        raise RuntimeError(f"Unexpected GAM info output:\n{out}")
    return json.loads(out[start:end + 1])


def gam_download_export(cfg: Config, export_id: str) -> Path:
    target = cfg.download_dir / export_id
    target.mkdir(parents=True, exist_ok=True)
    run_gam(cfg, ["download", "vaultexport", f"uid:{export_id}", "matter", f"uid:{cfg.matter_id}",
                  "targetfolder", str(target), "targetname", "#filename#.#extension#", "noverify",
                  "downloadattempts", "3", "retryinterval", "30"])
    return target


# --------------------------------------------------------------------------- #
# XML parsing (same structure as the original GeminiParser.py)
# --------------------------------------------------------------------------- #
_BAD_CHARS = re.compile(r"[\x00]")
_XML_ILLEGAL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")
_LINE_SEPS = re.compile(r"[\u2028\u2029\u0085]")


def _clean(s: str | None) -> str | None:
    if s is None:
        return None
    return _LINE_SEPS.sub("\n", _BAD_CHARS.sub("", s)).strip()


def _text(elem, path: str) -> str | None:
    found = elem.find(path)
    if found is None:
        return None
    # itertext() also captures text split across child tags
    return _clean("".join(found.itertext()))


def _parse_ts(raw: str | None):
    if not raw:
        return None
    try:
        ts = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def parse_xml_file(xml_file: Path):
    """Yield one dict per ConversationTurn in the file."""
    try:
        root = ET.parse(xml_file).getroot()
    except ET.ParseError:
        # Vault sometimes writes raw control characters (e.g. \x05) from pasted
        # text into the XML, which XML 1.0 forbids. Strip them and retry.
        text = xml_file.read_bytes().decode("utf-8", errors="replace")
        root = ET.fromstring(_XML_ILLEGAL.sub("", text).encode("utf-8"))
        log.info("Removed illegal control characters from %s", xml_file.name)

    # Map each element to its parent so every turn can be attributed to the
    # nearest enclosing <User><Email>, even if one file holds several users.
    parent = {c: p for p in root.iter() for c in p}
    file_email = _text(root, ".//User/Email")

    def owner_email(turn):
        node = parent.get(turn)
        while node is not None:
            email = _text(node, "User/Email")
            if email:
                return email
            node = parent.get(node)
        return file_email

    def conversation_id(turn):
        node = parent.get(turn)
        while node is not None:
            for key in ("ConversationId", "ConversationID", "Id", "ID"):
                if node.get(key):
                    return node.get(key)
                v = _text(node, key)
                if v:
                    return v
            node = parent.get(node)
        return None

    def conversation_topic(turn):
        node = parent.get(turn)
        while node is not None:
            if node.tag == "Conversation":
                return _text(node, "ConversationTopic")
            node = parent.get(node)
        return None

    # Real export layout (verified Nov 2026):
    # GeminiUserConversationHistory/User/Email
    # .../Conversations/Conversation/{ConversationId,ConversationTopic,ConversationTurns/ConversationTurn}
    # ConversationTurn/{Timestamp,RequestId,ParentRequestId,ModelVersion,Prompt/Text,PrimaryResponse/Text}
    # An empty Prompt/Text means an image/file-only prompt (attachments are not exported).
    for turn in root.iter("ConversationTurn"):
        prompt = _text(turn, "Prompt/Text") or ""
        response = _text(turn, "PrimaryResponse/Text") or _text(turn, "Response/Text")
        raw_ts = _text(turn, "Timestamp")
        email = (owner_email(turn) or "unknown").lower()
        yield {
            "user_email": email,
            "prompt_ts": _parse_ts(raw_ts),
            "prompt_ts_raw": raw_ts,
            "prompt": prompt,
            "response": response,
            "conversation_id": conversation_id(turn),
            "conversation_topic": conversation_topic(turn),
            "request_id": _text(turn, "RequestId"),
            "model_version": _text(turn, "ModelVersion"),
            "source_file": xml_file.name,
            "prompt_hash": hashlib.sha256(f"{email}|{raw_ts}|{prompt}".encode("utf-8")).hexdigest(),
        }


def parse_folder(folder: Path):
    files = sorted(folder.rglob("*.xml"))
    log.info("Parsing %d XML file(s) in %s", len(files), folder)
    for f in files:
        if f.name.endswith("-errors.xml"):
            try:
                root = ET.parse(f).getroot()
                errs = int(root.findtext(".//AccountErrorsCount") or 0)
                partial = int(root.findtext(".//PartialAccountErrorsCount") or 0)
                if errs or partial:
                    log.warning("Vault reported %d account errors and %d partial errors in %s",
                                errs, partial, f.name)
            except (ET.ParseError, ValueError) as e:
                log.warning("Could not read errors file %s: %s", f.name, e)
            continue
        try:
            yield from parse_xml_file(f)
        except ET.ParseError as e:
            log.error("XML parse error in %s: %s", f, e)


# --------------------------------------------------------------------------- #
# Database
# --------------------------------------------------------------------------- #
INSERT_SQL = """
INSERT INTO gemini_prompts
    (user_email, prompt_ts, prompt_ts_raw, prompt, response, conversation_id,
     conversation_topic, request_id, model_version,
     org_unit, export_id, source_file, prompt_hash)
VALUES (%(user_email)s, %(prompt_ts)s, %(prompt_ts_raw)s, %(prompt)s, %(response)s, %(conversation_id)s,
        %(conversation_topic)s, %(request_id)s, %(model_version)s,
        %(org_unit)s, %(export_id)s, %(source_file)s, %(prompt_hash)s)
ON CONFLICT (prompt_hash) DO NOTHING
"""


def load_rows(conn, rows, org_unit: str | None, export_id: str | None) -> tuple[int, int]:
    seen = inserted = 0
    batch = []
    with conn.cursor() as cur:
        for r in rows:
            r["org_unit"], r["export_id"] = org_unit, export_id
            batch.append(r)
            seen += 1
            if len(batch) >= 1000:
                cur.executemany(INSERT_SQL, batch)
                inserted += cur.rowcount if cur.rowcount > 0 else 0
                batch.clear()
        if batch:
            cur.executemany(INSERT_SQL, batch)
            inserted += cur.rowcount if cur.rowcount > 0 else 0
    return seen, inserted


SHARED_COPY_SQL = """
UPDATE gemini_prompts p SET is_shared_copy = x.copy
FROM (SELECT q.id,
             EXISTS (SELECT 1 FROM gemini_prompts o
                     WHERE o.request_id = q.request_id AND o.user_email <> q.user_email
                       AND o.prompt_ts < q.prompt_ts) AS copy
      FROM gemini_prompts q
      WHERE q.request_id IN (SELECT request_id FROM gemini_prompts
                             GROUP BY request_id HAVING count(DISTINCT user_email) > 1)) x
WHERE p.id = x.id AND p.is_shared_copy IS DISTINCT FROM x.copy
"""


def refresh_shared_copies(conn) -> int:
    """Mark turns copied in from another student's shared chat (same RequestId)."""
    changed = conn.execute(SHARED_COPY_SQL).rowcount
    conn.commit()
    if changed:
        log.info("Updated shared-copy marker on %d prompts.", changed)
    return changed


def refresh_students(cfg, conn) -> int:
    """Upsert every user under the configured root OUs into the students table.

    school = first path component below the root (/Students/North High/Seniors -> North High),
    sub_ou = the rest (Seniors). Users no longer found are kept but marked
    in_scope = false so their prompts still show a name.
    """
    seen = []
    for root in cfg.ous:
        out = run_gam(cfg, ["ou_and_children", root, "print", "users",
                            "fields", "primaryemail,fullname,orgunitpath,suspended"])
        prefix = root.rstrip("/") + "/"
        for r in csv.DictReader(io.StringIO(out)):
            email = (r.get("primaryEmail") or "").strip().lower()
            path = r.get("orgUnitPath") or ""
            if not email:
                continue
            rel = path[len(prefix):] if path.startswith(prefix) else ""
            school, _, sub = rel.partition("/")
            seen.append({
                "user_email": email,
                "full_name": r.get("name.fullName") or None,
                "org_unit_path": path,
                "school": school or None,
                "sub_ou": sub or None,
                "suspended": (r.get("suspended") or "").lower() == "true",
            })
    if not seen:
        raise RuntimeError("GAM returned no users; students table left unchanged")

    with conn.cursor() as cur:
        cur.executemany("""
            INSERT INTO students (user_email, full_name, org_unit_path, school, sub_ou, suspended, in_scope, last_seen)
            VALUES (%(user_email)s, %(full_name)s, %(org_unit_path)s, %(school)s, %(sub_ou)s, %(suspended)s, true, now())
            ON CONFLICT (user_email) DO UPDATE SET
                full_name = EXCLUDED.full_name, org_unit_path = EXCLUDED.org_unit_path,
                school = EXCLUDED.school, sub_ou = EXCLUDED.sub_ou, suspended = EXCLUDED.suspended,
                in_scope = true, last_seen = now()
        """, seen)
        cur.execute("UPDATE students SET in_scope = false WHERE in_scope AND NOT (user_email = ANY(%s))",
                    ([s["user_email"] for s in seen],))
        left = cur.rowcount
    conn.commit()
    log.info("Student directory refreshed: %d users (%d no longer under %s).",
             len(seen), left, ", ".join(cfg.ous))
    return len(seen)


def export_exists(conn, ou, start, end_exclusive) -> bool:
    row = conn.execute(
        "SELECT 1 FROM vault_exports WHERE org_unit=%s AND start_date=%s AND end_date=%s "
        "AND status <> 'FAILED'", (ou, start, end_exclusive)).fetchone()
    return row is not None


def create_exports(cfg, conn, start: date, end_exclusive: date, chunk_days: int):
    ous = resolve_ous(cfg)
    cur = start
    while cur < end_exclusive:
        chunk_end = min(cur + timedelta(days=chunk_days), end_exclusive)
        for ou in ous:
            if export_exists(conn, ou, cur, chunk_end):
                log.info("Export already exists for %s %s..%s, skipping", ou, cur, chunk_end)
                continue
            export_id = gam_create_export(cfg, ou, cur, chunk_end)
            conn.execute(
                "INSERT INTO vault_exports (export_id, org_unit, start_date, end_date, status) "
                "VALUES (%s,%s,%s,%s,'PENDING')", (export_id, ou, cur, chunk_end))
            conn.commit()
        cur = chunk_end


def process_pending(cfg, conn, wait: bool):
    deadline = time.time() + cfg.max_wait_minutes * 60
    while True:
        pending = conn.execute(
            "SELECT export_id, org_unit FROM vault_exports WHERE status IN ('PENDING','IN_PROGRESS') "
            "ORDER BY start_date").fetchall()
        if not pending:
            log.info("No pending exports.")
            return

        still_running = 0
        for export_id, ou in pending:
            try:
                info = gam_export_info(cfg, export_id)
            except Exception as e:
                log.error("Could not get status for %s: %s", export_id, e)
                still_running += 1
                continue

            status = info.get("status", "UNKNOWN")
            stats = info.get("stats", {}) or {}
            total = int(stats.get("totalArtifactCount", 0) or 0)

            if status == "IN_PROGRESS":
                still_running += 1
                conn.execute("UPDATE vault_exports SET status='IN_PROGRESS', checked_at=now() "
                             "WHERE export_id=%s", (export_id,))
                conn.commit()
                continue

            if status != "COMPLETED":
                log.error("Export %s ended with status %s", export_id, status)
                conn.execute("UPDATE vault_exports SET status='FAILED', checked_at=now(), note=%s "
                             "WHERE export_id=%s", (f"Vault status {status}", export_id))
                conn.commit()
                continue

            if total == 0:
                log.info("Export %s (%s) completed with no data.", export_id, ou)
                conn.execute("UPDATE vault_exports SET status='LOADED', artifact_count=0, rows_parsed=0, "
                             "rows_inserted=0, loaded_at=now() WHERE export_id=%s", (export_id,))
                conn.commit()
                continue

            try:
                folder = gam_download_export(cfg, export_id)
                seen, inserted = load_rows(conn, parse_folder(folder), ou, export_id)
                conn.execute(
                    "UPDATE vault_exports SET status='LOADED', artifact_count=%s, rows_parsed=%s, "
                    "rows_inserted=%s, loaded_at=now() WHERE export_id=%s",
                    (total, seen, inserted, export_id))
                conn.commit()
                log.info("Export %s (%s): parsed %d prompts, inserted %d new.", export_id, ou, seen, inserted)
                if not cfg.keep_downloads:
                    shutil.rmtree(folder, ignore_errors=True)
            except Exception as e:
                conn.rollback()
                log.exception("Failed to download/load export %s: %s", export_id, e)
                conn.execute("UPDATE vault_exports SET note=%s, checked_at=now() WHERE export_id=%s",
                             (str(e)[:1000], export_id))
                conn.commit()

        if not wait or still_running == 0:
            if still_running:
                log.info("%d export(s) still running; they will be processed on the next run.", still_running)
            return
        if time.time() > deadline:
            log.warning("Gave up waiting after %d minutes; %d export(s) still running.",
                        cfg.max_wait_minutes, still_running)
            return
        log.info("%d export(s) still running; checking again in %ds...", still_running, cfg.poll_seconds)
        time.sleep(cfg.poll_seconds)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
class _ProblemCollector(logging.Handler):
    """Keeps every WARNING/ERROR logged during the run for the email report."""

    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.records: list[logging.LogRecord] = []

    def emit(self, record):
        self.records.append(record)

    @property
    def errors(self):
        return [r for r in self.records if r.levelno >= logging.ERROR]


PROBLEMS = _ProblemCollector()


def setup_logging(cfg: Config, verbose: bool) -> Path:
    cfg.log_dir.mkdir(parents=True, exist_ok=True)
    logfile = cfg.log_dir / f"gemini_vault_{date.today().isoformat()}.log"
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.StreamHandler(), logging.FileHandler(logfile, encoding="utf-8"), PROBLEMS],
    )
    return logfile


# --------------------------------------------------------------------------- #
# Email report (SMTP relay)
# --------------------------------------------------------------------------- #
def build_report(cfg: Config, cmd: str, run_start, started_local: datetime, logfile: Path,
                 crash: str | None) -> tuple[str, str]:
    """Return (subject, body). Contains counts/statuses only, never prompt text."""
    lines = [
        f"Command:  gemini_vault.py {cmd}",
        f"Host:     {os.environ.get('COMPUTERNAME', '')}",
        f"Started:  {started_local:%Y-%m-%d %H:%M}",
        f"Finished: {datetime.now():%Y-%m-%d %H:%M}",
        f"Log file: {logfile}",
        "",
    ]
    new_prompts = students = None
    pending = []
    if crash:
        lines += ["THE RUN STOPPED WITH AN ERROR:", crash, ""]

    if run_start is not None:
        try:
            with psycopg.connect(cfg.dsn) as conn:
                new_prompts, students = conn.execute(
                    "SELECT count(*), count(DISTINCT user_email) FROM gemini_prompts WHERE loaded_at >= %s",
                    (run_start,)).fetchone()
                lines += [f"New prompts loaded: {new_prompts:,} from {students:,} students", ""]

                touched = conn.execute(
                    "SELECT org_unit, start_date, end_date - 1, status, rows_inserted, note FROM vault_exports "
                    "WHERE created_at >= %(t)s OR loaded_at >= %(t)s OR checked_at >= %(t)s "
                    "ORDER BY start_date, org_unit", {"t": run_start}).fetchall()
                if touched:
                    lines.append("Exports handled this run:")
                    for ou, s, e, st, ins, note in touched:
                        rng = f"{s}" if s == e else f"{s} to {e}"
                        extra = f", {ins:,} new" if ins is not None else ""
                        extra += f"  ({note[:120]})" if note and st != "LOADED" else ""
                        lines.append(f"  {st:<11} {ou}  {rng}{extra}")
                    lines.append("")

                pending = conn.execute(
                    "SELECT org_unit, start_date, end_date - 1, status, created_at FROM vault_exports "
                    "WHERE status IN ('PENDING','IN_PROGRESS') ORDER BY start_date, org_unit").fetchall()
                if pending:
                    lines.append(f"Still waiting on Vault ({len(pending)}), will be picked up next run:")
                    for ou, s, e, st, created in pending:
                        lines.append(f"  {st:<11} {ou}  {s} to {e}  (requested {created:%Y-%m-%d %H:%M})")
                    lines.append("")

                flags = conn.execute(
                    "SELECT f.category, f.severity, count(*), count(DISTINCT f.user_email) "
                    "FROM flagged_prompts f JOIN gemini_prompts p ON p.id = f.id "
                    "WHERE p.loaded_at >= %s GROUP BY 1, 2 ORDER BY 2 DESC, 3 DESC", (run_start,)).fetchall()
                if flags:
                    lines.append("Flag matches in the new prompts (keyword rules; review in the database):")
                    for cat, sev, n, u in flags:
                        lines.append(f"  severity {sev}  {cat:<15} {n:>5} prompts  {u:>4} students")
                    lines.append("")
        except Exception as e:  # report must not fail because the DB is down
            lines += [f"Could not read summary from the database: {e}", ""]

    if PROBLEMS.records:
        lines.append(f"Warnings and errors ({len(PROBLEMS.records)}):")
        for r in PROBLEMS.records[:40]:
            lines.append(f"  {r.levelname}: {r.getMessage()[:300]}")
        if len(PROBLEMS.records) > 40:
            lines.append(f"  ... {len(PROBLEMS.records) - 40} more in the log file")
        lines.append("")

    if crash:
        status = "FAILED"
    elif PROBLEMS.errors:
        status = f"completed with {len(PROBLEMS.errors)} error(s)"
    elif PROBLEMS.records:
        status = f"OK with {len(PROBLEMS.records)} warning(s)"
    else:
        status = "OK"
    detail = f" - {new_prompts:,} new prompts" if new_prompts is not None else ""
    detail += f", {len(pending)} pending" if pending else ""
    return f"[Gemini Vault] {cmd} {status}{detail}", "\n".join(lines)


def send_report(cfg: Config, subject: str, body: str):
    if not cfg.email_enabled:
        return
    is_problem = bool(PROBLEMS.records) or "FAILED" in subject
    if cfg.email_notify == "never" or (cfg.email_notify == "errors" and not is_problem):
        return
    (cfg.log_dir / "last_report.txt").write_text(f"Subject: {subject}\n\n{body}", encoding="utf-8")
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = cfg.email_from
    msg["To"] = cfg.email_to
    msg.set_content(body)
    try:
        with smtplib.SMTP(cfg.smtp_server, cfg.smtp_port, timeout=60) as server:
            server.send_message(msg)
        log.info("Emailed report to %s via %s", cfg.email_to, cfg.smtp_server)
    except Exception as e:
        log.error("Could not send email report: %s", e)


def main():
    ap = argparse.ArgumentParser(description="Google Vault Gemini prompts -> PostgreSQL")
    ap.add_argument("--config", default=str(BASE_DIR / "config.ini"))
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("initdb")
    sub.add_parser("status")
    sub.add_parser("refresh-students")

    b = sub.add_parser("backfill")
    b.add_argument("--start", required=True, type=date.fromisoformat)
    b.add_argument("--end", type=date.fromisoformat, default=date.today(),
                   help="Last day to include (inclusive). Default: today")
    b.add_argument("--chunk-days", type=int, default=31)
    b.add_argument("--wait", action="store_true")

    d = sub.add_parser("daily")
    d.add_argument("--wait", action="store_true")

    p = sub.add_parser("process")
    p.add_argument("--wait", action="store_true")

    pf = sub.add_parser("parse")
    pf.add_argument("folder", type=Path)
    pf.add_argument("--org-unit", default=None)

    args = ap.parse_args()
    cfg = Config(Path(args.config))
    logfile = setup_logging(cfg, args.verbose)

    if args.cmd in ("daily", "backfill", "process"):
        started_local = datetime.now()
        run_start, crash = None, None
        try:
            with psycopg.connect(cfg.dsn) as conn:
                run_start = conn.execute("SELECT now()").fetchone()[0]
                if args.cmd == "backfill":
                    create_exports(cfg, conn, args.start, args.end + timedelta(days=1), args.chunk_days)
                elif args.cmd == "daily":
                    try:
                        refresh_students(cfg, conn)
                    except Exception as e:  # stale directory is not worth failing the run
                        conn.rollback()
                        log.warning("Could not refresh student directory: %s", e)
                    yesterday = date.today() - timedelta(days=1)
                    create_exports(cfg, conn, yesterday, yesterday + timedelta(days=1), 1)
                process_pending(cfg, conn, args.wait)
                refresh_shared_copies(conn)
        except Exception as e:
            log.exception("Run failed: %s", e)
            crash = f"{type(e).__name__}: {e}"
        subject, body = build_report(cfg, args.cmd, run_start, started_local, logfile, crash)
        send_report(cfg, subject, body)
        # Non-zero exit makes failures visible in Task Scheduler's "Last Run Result".
        sys.exit(1 if crash or PROBLEMS.errors else 0)

    with psycopg.connect(cfg.dsn) as conn:
        if args.cmd == "initdb":
            conn.execute((BASE_DIR / "schema.sql").read_text(encoding="utf-8"))
            conn.commit()
            log.info("Schema created/updated.")

        elif args.cmd == "status":
            for r in conn.execute(
                    "SELECT export_id, org_unit, start_date, end_date, status, rows_parsed, rows_inserted, "
                    "loaded_at, note FROM vault_exports ORDER BY start_date, org_unit"):
                print(" | ".join("" if v is None else str(v) for v in r))

        elif args.cmd == "refresh-students":
            refresh_students(cfg, conn)

        elif args.cmd == "parse":
            seen, inserted = load_rows(conn, parse_folder(args.folder), args.org_unit, None)
            conn.commit()
            log.info("Parsed %d prompts, inserted %d new.", seen, inserted)


if __name__ == "__main__":
    main()
