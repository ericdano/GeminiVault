#!/usr/bin/env python3
"""Keep Metabase accounts in step with Google OUs (via GAM).

People in the configured OUs (and their sub-OUs) get a Metabase account; people
who leave those OUs, or are suspended in Google, are deactivated. Optionally,
each person is put in Metabase groups according to their OU ([metabase_groups]).

OFF until you set  enabled = true  in [metabase_sync] of config.ini.
  python metabase/metabase_sync.py --dry-run   # preview, works while disabled; changes nothing
  python metabase/metabase_sync.py             # apply (only when enabled)

What it touches, and what it never touches:
  * Every account it creates or adopts is put in the "managed group"
    (default "Synced from Google"). Only members of that group are ever
    deactivated, reactivated or removed from groups. Accounts you make by hand
    for people outside the OUs are left alone.
  * Admins (superusers) and anyone listed in  exclude  are never changed.
  * Only groups named in [metabase_groups] are managed. Group memberships you
    add by hand in other groups are left alone.
  * If more than  max_deactivate  accounts would be deactivated in one run
    (e.g. a GAM or OU problem), no one is deactivated and the run reports an error.

New accounts get Metabase's invitation email (set a password). With Google
sign-in on (metabase/docker-compose.google.yml) they can use Google instead.
"""
from __future__ import annotations

import argparse
import configparser
import csv
import io
import json
import logging
import os
import smtplib
import sys
import urllib.error
import urllib.request
from datetime import date
from email.message import EmailMessage
from pathlib import Path

# Lives in metabase/ but shares config.ini and the GAM helpers with the
# pipeline in the repo root.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from gemini_vault import BASE_DIR, PROBLEMS, Config, run_gam  # noqa: E402

log = logging.getLogger("metabase_sync")


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #
class SyncSettings:
    def __init__(self, path: Path):
        cp = configparser.ConfigParser()
        cp.read(path, encoding="utf-8")
        s = cp["metabase_sync"] if cp.has_section("metabase_sync") else {}
        get = lambda k, d="": (s.get(k, d) or d).strip()

        self.enabled = get("enabled", "false").lower() in ("1", "true", "yes", "on")
        self.url = get("url").rstrip("/")
        self.api_key = os.environ.get("METABASE_API_KEY") or get("api_key")
        self.org_units = [o.strip() for o in get("org_units").split(",") if o.strip()]
        # Sub-OUs to leave out (and their sub-OUs), e.g. service accounts.
        self.exclude_ous = [o.strip().rstrip("/").lower()
                            for o in get("exclude_ous").split(",") if o.strip()]
        self.managed_group = get("managed_group", "Synced from Google")
        self.deactivate = get("deactivate", "true").lower() in ("1", "true", "yes", "on")
        self.max_deactivate = int(get("max_deactivate", "10"))
        self.exclude = {e.strip().lower() for e in get("exclude").split(",") if e.strip()}
        self.notify = get("notify", "changes").lower()   # changes|always|errors|never

        # [metabase_groups]  /OU/path = Group A, Group B   (applies to sub-OUs too)
        self.group_map: dict[str, list[str]] = {}
        if cp.has_section("metabase_groups"):
            for ou, groups in cp.items("metabase_groups"):
                names = [g.strip() for g in groups.split(",") if g.strip()]
                if names:
                    self.group_map[ou.strip().rstrip("/").lower()] = names

    def groups_for(self, ou_path: str) -> set[str]:
        p = ou_path.rstrip("/").lower()
        out: set[str] = set()
        for ou, names in self.group_map.items():
            if p == ou or p.startswith(ou + "/"):
                out.update(names)
        return out

    def ou_excluded(self, ou_path: str) -> bool:
        p = ou_path.rstrip("/").lower()
        return any(p == o or p.startswith(o + "/") for o in self.exclude_ous)

    @property
    def mapped_groups(self) -> set[str]:
        return {g for names in self.group_map.values() for g in names}


# --------------------------------------------------------------------------- #
# Google side (GAM)
# --------------------------------------------------------------------------- #
def google_users(cfg: Config, ss: SyncSettings) -> dict[str, dict]:
    """email -> {first, last, ou} for active users in the OUs and their sub-OUs."""
    users: dict[str, dict] = {}
    suspended = skipped = 0
    for root in ss.org_units:
        out = run_gam(cfg, ["ou_and_children", root, "print", "users",
                            "fields", "primaryemail,name,orgunitpath,suspended"])
        n = 0
        for r in csv.DictReader(io.StringIO(out)):
            email = (r.get("primaryEmail") or "").strip().lower()
            if not email:
                continue
            if (r.get("suspended") or "").lower() == "true":
                suspended += 1
                continue
            if ss.ou_excluded(r.get("orgUnitPath") or ""):
                skipped += 1
                continue
            users[email] = {
                "first": (r.get("name.givenName") or "").strip() or email.split("@")[0],
                "last": (r.get("name.familyName") or "").strip() or "-",
                "ou": r.get("orgUnitPath") or root,
            }
            n += 1
        log.info("GAM: %d active users in %s (and sub-OUs)", n, root)
        if n == 0:
            log.warning("GAM returned no active users for %s; check the OU path", root)
    if skipped:
        log.info("GAM: %d users in exclude_ous skipped", skipped)
    if suspended:
        log.info("GAM: %d suspended users skipped (treated as not in the OUs)", suspended)
    return users


# --------------------------------------------------------------------------- #
# Metabase side (REST API, admin API key)
# --------------------------------------------------------------------------- #
class Metabase:
    def __init__(self, url: str, api_key: str):
        self.url, self.api_key = url, api_key

    def call(self, method: str, path: str, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + "/api" + path, data=data, method=method,
                                     headers={"x-api-key": self.api_key,
                                              "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:500]
            raise RuntimeError(f"Metabase {method} {path} -> HTTP {e.code}: {detail}") from None
        return json.loads(raw) if raw.strip() else None

    def users(self) -> list[dict]:
        res = self.call("GET", "/user?status=all")
        return res["data"] if isinstance(res, dict) else res

    def groups(self) -> dict[str, int]:
        return {g["name"]: g["id"] for g in self.call("GET", "/permissions/group")}

    def memberships(self) -> dict[int, dict[int, int]]:
        """user_id -> {group_id: membership_id}"""
        out: dict[int, dict[int, int]] = {}
        for uid, rows in (self.call("GET", "/permissions/membership") or {}).items():
            out[int(uid)] = {r["group_id"]: r["membership_id"] for r in rows}
        return out


# --------------------------------------------------------------------------- #
# Sync
# --------------------------------------------------------------------------- #
class Plan:
    def __init__(self):
        self.create: list[tuple[str, dict, set[str]]] = []
        self.adopt: list[tuple[dict, str]] = []
        self.reactivate: list[dict] = []
        self.deactivate: list[dict] = []
        self.add: list[tuple[dict, str]] = []
        self.remove: list[tuple[dict, str, int]] = []
        self.skipped_inactive: list[dict] = []

    @property
    def changes(self) -> int:
        return (len(self.create) + len(self.adopt) + len(self.reactivate)
                + len(self.deactivate) + len(self.add) + len(self.remove))


def build_plan(ss: SyncSettings, google: dict[str, dict], mb_users: list[dict],
               groups: dict[str, int], members: dict[int, dict[int, int]]) -> Plan:
    plan = Plan()
    managed_id = groups.get(ss.managed_group)
    group_names = {v: k for k, v in groups.items()}
    mapped = ss.mapped_groups
    for g in sorted(mapped - groups.keys()):
        log.warning("Group %r in [metabase_groups] doesn't exist in Metabase; create it "
                    "(Admin -> People -> Groups). Skipped this run.", g)

    by_email = {u["email"].lower(): u for u in mb_users}
    for email, g in sorted(google.items()):
        if email in ss.exclude:
            continue
        want = ss.groups_for(g["ou"]) & groups.keys()
        u = by_email.get(email)
        if u is None:
            plan.create.append((email, g, want))
            continue
        if u.get("is_superuser"):
            continue
        has = members.get(u["id"], {})
        is_managed = managed_id is not None and managed_id in has
        if not u.get("is_active", True):
            if is_managed:
                plan.reactivate.append(u)
            else:
                plan.skipped_inactive.append(u)   # deactivated by hand: leave it
                continue
        if not is_managed:
            plan.adopt.append((u, ss.managed_group))
        for name in sorted(want):
            if groups[name] not in has:
                plan.add.append((u, name))
        for gid, mid in has.items():
            name = group_names.get(gid)
            if name in mapped and name not in want:
                plan.remove.append((u, name, mid))

    if ss.deactivate and managed_id is not None:
        for u in mb_users:
            email = u["email"].lower()
            if (u.get("is_active", True) and not u.get("is_superuser")
                    and email not in google and email not in ss.exclude
                    and managed_id in members.get(u["id"], {})):
                plan.deactivate.append(u)
    return plan


def describe(plan: Plan) -> list[str]:
    lines = []
    for email, g, want in plan.create:
        lines.append(f"  create      {email}  ({g['ou']})" + (f"  groups: {', '.join(sorted(want))}" if want else ""))
    for u, grp in plan.adopt:
        lines.append(f"  adopt       {u['email']}  (existing account -> {grp})")
    for u in plan.reactivate:
        lines.append(f"  reactivate  {u['email']}")
    for u, name in plan.add:
        lines.append(f"  add         {u['email']} -> {name}")
    for u, name, _ in plan.remove:
        lines.append(f"  remove      {u['email']} -x {name}")
    for u in plan.deactivate:
        lines.append(f"  deactivate  {u['email']}")
    for u in plan.skipped_inactive:
        lines.append(f"  (skipped)   {u['email']} is in the OU but was deactivated by hand; "
                     f"reactivate in Metabase or add to exclude")
    return lines


def apply_plan(mb: Metabase, ss: SyncSettings, plan: Plan, groups: dict[str, int]):
    managed_id = groups[ss.managed_group]
    for email, g, want in plan.create:
        mb.call("POST", "/user", {
            "first_name": g["first"], "last_name": g["last"], "email": email,
            "user_group_memberships": [{"id": managed_id}] + [{"id": groups[n]} for n in sorted(want)],
        })
        log.info("Created %s", email)
    for u, _ in plan.adopt:
        mb.call("POST", "/permissions/membership", {"group_id": managed_id, "user_id": u["id"]})
        log.info("Adopted %s", u["email"])
    for u in plan.reactivate:
        mb.call("PUT", f"/user/{u['id']}/reactivate")
        log.info("Reactivated %s", u["email"])
    for u, name in plan.add:
        mb.call("POST", "/permissions/membership", {"group_id": groups[name], "user_id": u["id"]})
        log.info("Added %s to %s", u["email"], name)
    for u, name, mid in plan.remove:
        mb.call("DELETE", f"/permissions/membership/{mid}")
        log.info("Removed %s from %s", u["email"], name)
    if len(plan.deactivate) > ss.max_deactivate:
        log.error("%d accounts would be deactivated, more than max_deactivate = %d. "
                  "Nobody was deactivated; check the OUs/GAM output, or raise the limit "
                  "for one run if it's expected.", len(plan.deactivate), ss.max_deactivate)
    else:
        for u in plan.deactivate:
            mb.call("DELETE", f"/user/{u['id']}")
            log.info("Deactivated %s", u["email"])


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def send_email(cfg: Config, subject: str, body: str):
    if not (cfg.email_enabled and cfg.smtp_server and cfg.email_to):
        return
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, cfg.email_from, cfg.email_to
    msg.set_content(body)
    try:
        with smtplib.SMTP(cfg.smtp_server, cfg.smtp_port, timeout=60) as server:
            server.send_message(msg)
    except Exception as e:
        log.error("Could not send email report: %s", e)


def main() -> int:
    ap = argparse.ArgumentParser(description="Sync Metabase accounts from Google OUs (GAM)")
    ap.add_argument("--config", default=str(BASE_DIR / "config.ini"))
    ap.add_argument("--dry-run", action="store_true", help="show what would change; change nothing")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    cfg = Config(Path(args.config))
    ss = SyncSettings(Path(args.config))
    cfg.log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.StreamHandler(),
                  logging.FileHandler(cfg.log_dir / f"metabase_sync_{date.today().isoformat()}.log",
                                      encoding="utf-8"),
                  PROBLEMS],
    )

    if not ss.enabled and not args.dry_run:
        log.info("Metabase sync is disabled ([metabase_sync] enabled = false). Nothing done. "
                 "Preview with --dry-run.")
        return 0
    if not ss.org_units:
        log.error("[metabase_sync] org_units is empty")
        return 1

    mode = "DRY RUN" if args.dry_run else "SYNC"
    lines = [f"Metabase account sync ({mode})", f"OUs: {', '.join(ss.org_units)}", ""]
    try:
        google = google_users(cfg, ss)
        if not google:
            raise RuntimeError("GAM returned no users at all; nothing changed")

        if not (ss.url and ss.api_key):
            if not args.dry_run:
                raise RuntimeError("[metabase_sync] url and api_key (or METABASE_API_KEY) are required")
            log.info("No Metabase url/api_key yet: showing the Google side only.")
            for email, g in sorted(google.items()):
                grp = ", ".join(sorted(ss.groups_for(g["ou"]))) or "-"
                print(f"  {email:<45} {g['ou']:<40} {grp}")
            print(f"\n{len(google)} people would have Metabase accounts.")
            return 0

        mb = Metabase(ss.url, ss.api_key)
        groups = mb.groups()
        if ss.managed_group not in groups:
            if args.dry_run:
                log.info("Managed group %r doesn't exist yet; it will be created.", ss.managed_group)
                groups[ss.managed_group] = -1
            else:
                groups[ss.managed_group] = mb.call("POST", "/permissions/group",
                                                   {"name": ss.managed_group})["id"]
                log.info("Created group %r", ss.managed_group)
        plan = build_plan(ss, google, mb.users(), groups, mb.memberships())
        detail = describe(plan)
        lines += detail or ["  no changes"]
        lines.append("")
        lines.append(f"{len(google)} people in the OUs; {len(plan.create)} to create, "
                     f"{len(plan.deactivate)} to deactivate, {plan.changes} changes in all.")
        if args.dry_run:
            print("\n".join(lines))
            return 0
        apply_plan(mb, ss, plan, groups)
    except Exception as e:
        log.error("%s", e)
        lines += ["", f"FAILED: {e}"]

    errors = PROBLEMS.errors
    status = "FAILED" if errors else "OK"
    if PROBLEMS.records:
        lines += ["", "Warnings/errors:"] + [f"  {r.levelname}: {r.getMessage()}" for r in PROBLEMS.records]
    changed = "plan" in locals() and plan.changes > 0
    if (ss.notify == "always" or (ss.notify == "changes" and (changed or PROBLEMS.records))
            or (ss.notify == "errors" and PROBLEMS.records)):
        n = plan.changes if "plan" in locals() else 0
        send_email(cfg, f"[Metabase sync] {status} - {n} changes", "\n".join(lines))
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
