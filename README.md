# Gemini Vault

Pulls students' Gemini app prompts out of Google Vault with [GAM7](https://github.com/GAM-team/GAM), parses the XML exports, and loads them into a PostgreSQL database that **your district hosts and controls**. From there you can query, flag and review them, for example to spot suspicious activity.

Everything runs on your own servers. The prompts go straight from your Google Workspace tenant to your database, with no third-party service or outside vendor in between: GAM talks only to Google's own APIs. Your district decides who can see the data, how long it's kept, and when it's deleted.

- A **daily job** exports the previous day for your student OUs, loads it, and emails a report.
- A **backfill** command loads everything since a start date, such as the first day of school.
- Results are tagged with each student's **school** (from their OU) and include a current student directory from GAM.
- **Optional:** a self-hosted [Metabase](https://www.metabase.com/) front end with per-school access limits, run as Docker containers with Docker Compose (in [`metabase/`](metabase/README.md)). It needs a Linux host with Docker. Skip it if you only want the data in Postgres.
- **Optional:** no Postgres server yet? [`postgres/`](postgres/README.md) runs one in a Docker container, already set up with the database, the loader login, query logging and nightly backups.

Runs on Windows (Task Scheduler and PowerShell wrappers). The Python itself is cross-platform.

## Files

| File | Purpose |
|---|---|
| `gemini_vault.py` | Main pipeline: create Vault exports, wait, download, parse, load |
| `schema.sql` | Tables (`vault_exports`, `gemini_prompts`, `students`, `flag_rules`, `role_schools`), views (`prompts_detail`, `flagged_prompts`) and per-school row-level security |
| `queries.sql` | Starter queries for spotting suspicious activity |
| `config.example.ini` | Copy to `config.ini` and fill in |
| `run_daily.ps1`, `register_task.ps1`, `find_python.ps1` | Windows Task Scheduler setup |
| `metabase/` | **Optional** Metabase front end (Docker Compose). See [`metabase/README.md`](metabase/README.md) |
| `postgres/` | **Optional** PostgreSQL server in Docker, if you don't have one. See [`postgres/README.md`](postgres/README.md) |

## Prerequisites

- **GAM7** authorized with the **Vault** and **Cloud Storage** (Vault export download) scopes. If downloads fail with a scope error, run `gam oauth create` and include both.
- A Google admin with Vault **Manage Exports** and **Manage Searches**, and a **Vault matter** shared with them. Its ID goes in `config.ini` (`gam print vaultmatters`).
- **Python 3.10+** with `pip install "psycopg[binary]"`.
- **PostgreSQL** 15 or later, with a database (e.g. `geminivault`) and a login that can create a schema in it. If you don't have a server, use [`postgres/`](postgres/README.md).

## Setup

```powershell
copy config.example.ini config.ini     # set matter_id, org_units, dsn, [email]
$env:GEMINI_PG_PASSWORD = "..."        # or put it in the dsn / pgpass.conf
python gemini_vault.py initdb          # creates the "gemini" schema
```

## Backfill

```powershell
python gemini_vault.py backfill --start 2026-08-01 --wait
```

This creates one export per OU per 31-day chunk (`--chunk-days`). A large export can take hours. If `--wait` times out (`max_wait_minutes`), run `python gemini_vault.py process --wait` later to pick up the rest. `python gemini_vault.py status` shows progress.

## Daily run

`daily` refreshes the student directory, creates an export for **yesterday**, and loads every export that has completed. An export that's still running stays pending and is picked up the next morning, so a slow export never leaves a gap.

Schedule it for 6:00 AM by running this from the repo folder. It prompts for the Windows password of the account the task runs as, which defaults to you; use `-User DOMAIN\name` for another account.

```powershell
powershell -ExecutionPolicy Bypass -File .\register_task.ps1
Start-ScheduledTask -TaskName "Gemini Vault Daily"   # optional test run
```

The task account must be able to run GAM (set `GAMCFGDIR` machine-wide if GAM's config isn't in that account's profile) and read `config.ini`. Re-run `register_task.ps1` after a Windows password change. If the task can't find Python, set the `GEMINI_VAULT_PYTHON` environment variable to `python.exe`'s full path.

## Email reports

With `[email] enabled = true`, `daily`, `backfill` and `process` send a report through an SMTP relay. `notify` can be `always`, `errors` or `never`. The report lists:

- new prompts and students loaded
- every export handled, and any still waiting on Vault
- flag-rule match counts by category (counts only, never prompt text)
- every warning and error, or the crash message if the run stopped

The subject starts with `[Gemini Vault]` and ends with `OK`, `OK with N warning(s)`, `completed with N error(s)` or `FAILED`. A run with errors exits with code 1, which shows in Task Scheduler's *Last Run Result*.

## How OUs are exported

Vault **fails** Gemini exports for very large OUs (a `/Students` OU with thousands of users) and for OUs with no users. With `expand_children = true` (the default), the script reads the direct child OUs of each root on every run, drops the ones with no users anywhere beneath them, and creates one export per remaining OU. Each export includes that OU's sub-OUs, so `/Students/North High` covers all of its grade-level OUs.

Vault treats the export window as whole calendar days in the matter's time zone (`timezone`), **including the end date**, and returns every conversation with activity in that range, including its earlier turns. The daily export therefore covers yesterday and today so far, and consecutive runs overlap by a day. That's deliberate: there are no gaps, and duplicate turns are dropped on load.

## What the data does and doesn't include

- In testing, every export's parsed turn count matched Vault's item count exactly, and Vault searched every account in each OU. Each run warns if Vault reports account errors (`-errors.xml`).
- The XML holds only: user email, conversation ID and topic, and per turn the timestamp, request ID, model version, prompt text and Gemini's primary response. **Images and files students upload aren't exported**, so an image-only prompt has an empty `prompt`, though Gemini's response is still there.
- **Shared chats:** when a student continues someone else's shared conversation, the earlier turns appear in their history too. Check `is_shared_copy` (in `gemini_prompts`, `prompts_detail` and `flagged_prompts`; recomputed after every run) before attributing a prompt to a student.
- Exports cover students' **current** OU. A student moved out of the exported OUs (e.g. to a disabled-accounts OU) stops being exported from then on.
- Some exports contain control characters that aren't valid XML. The parser strips them and retries, and logs that it did.

## Schools and student directory

- `gemini_prompts.school` is the OU just below the root when the prompt was loaded (`/Students/North High/Seniors` gives `North High`). It's derived from the export OU, so it stays correct for history even if a student later transfers.
- The `students` table holds the current directory from GAM: name, full OU path, `school`, `sub_ou` (e.g. `Seniors`), `suspended`, and `in_scope` (false once the account is no longer under the roots). It's refreshed at the start of every daily run, or on demand with `python gemini_vault.py refresh-students`.
- **`prompts_detail`** is the view reviewers should use: every prompt with `full_name`, `school`, `current_school`, `current_sub_ou`, `current_org_unit` and `is_shared_copy`. `flagged_prompts` has the same columns.

```sql
SET search_path TO gemini;
SELECT * FROM prompts_detail WHERE school = 'North High' AND prompt_ts >= now() - interval '7 days';
SELECT * FROM prompts_detail WHERE current_school = 'North High' AND current_sub_ou = 'Seniors';
```

## Per-school access

`role_schools` maps a Postgres login to the schools it may see (`'*'` for all), enforced by row-level security on `gemini_prompts` and `students`. The loader login that owns the tables isn't limited. [`metabase/db_roles.sql`](metabase/db_roles.sql) creates read-only logins this way, and you can use it without Metabase for any tool that connects to Postgres.

## Duplicates

Each prompt is keyed by `sha256(email | timestamp | prompt)`, so overlapping or re-run exports never insert the same prompt twice.

## Flagging

`flag_rules` holds case-insensitive regular expressions grouped by category and severity, with a few starter rules. The `flagged_prompts` view applies the active rules to every prompt. Tune them for your schools with plain SQL:

```sql
INSERT INTO flag_rules (category, pattern, severity) VALUES ('custom', '\msome phrase\M', 2);
UPDATE flag_rules SET active = false WHERE category = 'academic';
```

## Privacy

This collects students' chats. Keep `config.ini`, the database and the logs restricted. Downloaded XML is deleted after loading unless `keep_downloads = true`, and email reports contain counts only, never prompt text. Follow your district's policies on student data and on who may review it.

## License

GNU General Public License v3.0. See [LICENSE](LICENSE).
