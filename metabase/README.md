# Optional: Metabase front end

A self-hosted [Metabase](https://www.metabase.com/), run as Docker containers with Docker Compose, so staff can browse, filter and chart the Gemini data in a web browser, with **per-school limits enforced by Postgres**. You can point it at any other Postgres databases you have too; Canvas Data 2 is supported as an optional extra.

It runs as two containers: the official `metabase/metabase` image and a small `postgres` container that stores Metabase's own settings (users, groups, saved questions). An optional Caddy container can handle HTTPS. Your data stays in your own Postgres server, and Metabase connects to it with read-only logins (the optional workspaces in section 7 are the only place it can write).

None of this is needed for the pipeline in the repo root. Skip this folder if you don't want a web front end.

- Users sign in with an email and password per account. Accounts are made by an admin, or kept in step with Google OUs by `metabase_sync.py` (section 8). Google sign-in is an optional add-on.
- Metabase runs every question as a query on Postgres, so large tables aren't a problem for Metabase itself.

| File | Purpose |
|---|---|
| `docker-compose.yml` | Metabase + its own settings database, with optional Caddy (HTTPS) |
| `.env.example` | Settings. Copy to `.env` (never commit it) |
| `docker-compose.npm.yml` | Add-on for option A: joins Metabase to Nginx Proxy Manager's network |
| `docker-compose.google.yml` | Add-on: Google sign-in (off by default) |
| `Caddyfile` | Only for option C (Caddy on the Metabase host) |
| `db_roles.sql` | Read-only database logins for Metabase, one per school. Run as a Postgres superuser |
| `workspace.sql` | Optional workspace database where staff save their own tables |
| `canvas_link.sql` | Optional read-only links from the workspace to a Canvas Data 2 database |
| `metabase_sync.py`, `run_metabase_sync.ps1` | Optional: create and deactivate Metabase accounts from Google OUs with GAM |

## 1. Pick a host

Any Linux server with Docker and about 4 GB of RAM to spare. It needs to reach your Postgres server on port 5432. Running it on the Postgres server itself works, but a separate Docker host keeps Metabase's memory use off the database.

## 2. HTTPS front end: pick one

Serve it over HTTPS: passwords travel over it, and Google sign-in requires it. Keep it on your internal network.

### Option A (recommended): same Docker host as Nginx Proxy Manager

Metabase joins NPM's Docker network, so nothing is published to the network and no firewall rule is needed.

```
users --HTTPS--> NPM --docker network--> Metabase --> Postgres
```

1. **DNS:** point `MB_HOSTNAME` at the NPM host.
2. **Find NPM's network name:**
   ```bash
   docker inspect nginx-proxy-manager -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}'
   ```
3. **`.env`:** keep `COMPOSE_FILE=docker-compose.yml:docker-compose.npm.yml`, set `NPM_NETWORK` to that name, and leave `METABASE_BIND=127.0.0.1` with a free `METABASE_PORT` (default 3030). That port is reachable only from the host itself, for health checks.
4. **NPM → Proxy Hosts → Add Proxy Host** (settings below): forward host **`metabase-app`**, port **`3000`**.

### Option B: reverse proxy on another server

Set `METABASE_BIND=0.0.0.0`, remove the `COMPOSE_FILE` line, and point the proxy at `http://<metabase-host>:<METABASE_PORT>`. Then firewall that port so only the proxy can reach it. Docker publishes ports *around* ufw, so use Docker's `DOCKER-USER` chain (replace `eth0`, the port and the IP):

```bash
sudo iptables -I DOCKER-USER -i eth0 -p tcp -m conntrack --ctorigdstport 3030 ! -s <proxy-IP> -j DROP
sudo apt install iptables-persistent && sudo netfilter-persistent save   # keep it after reboot
```

### NPM proxy host settings (options A and B)

- Domain: `MB_HOSTNAME`; scheme `http`; forward host and port as above.
- Turn on *Block Common Exploits*. Websockets support isn't needed.
- **SSL tab:** your certificate (or Let's Encrypt), *Force SSL*, *HTTP/2*, *HSTS*.
- **Advanced tab:** paste the lines below. Without them, nginx gives up on Metabase queries after 60 seconds (users see a 504) and rejects CSV uploads over 1 MB:

  ```nginx
  proxy_read_timeout 600s;
  proxy_send_timeout 600s;
  client_max_body_size 100m;
  ```

### Option C: Caddy on the Metabase host

Needs ports 80/443 free on that host. Remove the `COMPOSE_FILE` line, point `MB_HOSTNAME` at the host, and put your certificate in `./certs/` as `fullchain.pem` and `privkey.pem`. Without a certificate, switch the Caddyfile to `tls internal` and push Caddy's root CA to users' machines. Start it with `docker compose --profile caddy up -d`. If 80/443 are taken, set `HTTP_PORT`/`HTTPS_PORT` and `MB_SITE_URL` (with the port) in `.env`.

## 3. Database logins (Postgres superuser, once)

Using the Docker Postgres in [`../postgres/`](../postgres/README.md)? Its README shows how to run these scripts through the container, without installing psql.

The pipeline's loader login normally can't create roles, so a superuser runs this, connected to the Gemini database. List your schools exactly as they appear in the `school` column (`SELECT DISTINCT school FROM gemini.students`):

```
psql -h <db-host> -U postgres -d geminivault -f db_roles.sql -v schools='North High,South High'
```

It prints a random password for each new login, once. Copy them into Metabase in step 5.

| Login | Sees |
|---|---|
| `mb_gemini_district` | every school, plus export tracking |
| `mb_gemini_<school>` (e.g. `mb_gemini_north_high`) | only that school's prompts and students |
| `mb_canvas` (optional) | a Canvas Data 2 database; add `-v canvas_role=<existing read-only role>` and, if it isn't `canvasdata2`, `-v canvas_db=<name>` |

Every login is read-only, has a 5-minute query limit, and has every query written to the Postgres server log. The per-school limit is enforced by Postgres (row-level security in `../schema.sql`), so it holds whatever someone clicks or types in Metabase. Re-run the script with more schools to add them; existing logins keep their passwords.

Then allow the logins from the Metabase host in `pg_hba.conf` and reload (`SELECT pg_reload_conf();`):

```
host  geminivault  +gemini_reader  <metabase-host-ip>/32  scram-sha-256
host  canvasdata2  mb_canvas       <metabase-host-ip>/32  scram-sha-256
```

**If Metabase runs on the Postgres server itself,** its container connects from its Docker network's range, not the server's own IP. Find the range with `docker network inspect metabase_default -f '{{(index .IPAM.Config 0).Subnet}}'` and allow that.

## 4. Start it

```
cp .env.example .env     # fill in every value; generate the two secrets
docker compose up -d                     # options A and B
# docker compose --profile caddy up -d   # option C
docker compose logs -f metabase          # first start takes 1-2 minutes
curl -s http://localhost:3030/api/health # {"status":"ok"} when ready (METABASE_PORT)
```

Browse to `https://<MB_HOSTNAME>` and create the first **admin** account. Keep its password safe: it's your way in if everything else breaks. Then add people under **Admin → People → Invite someone**, or let `metabase_sync.py` do it (section 8). With SMTP set in `.env`, invitees get an email to set their own password. Without it, Metabase shows you a password to pass on.

## 5. Connect the databases (Admin → Databases → Add)

Add one PostgreSQL connection per login, with your database host, port `5432`, and SSL as your server requires:

| Display name | Database | Login | Schemas |
|---|---|---|---|
| Gemini - District | geminivault | mb_gemini_district | only `gemini` |
| Gemini - North High | geminivault | mb_gemini_north_high | only `gemini` |
| ... one per school | | | |
| Canvas Data 2 (optional) | canvasdata2 | mb_canvas | `canvas`, `canvas_logs`, `new_quizzes` |

For large databases such as Canvas Data 2, open the connection's advanced options and set scans to happen **daily, after hours**, or turn off "scan for filter values". Scanning very large tables during the day slows everyone down.

## 6. Groups and permissions (Admin → People / Permissions)

Every account is also in **All Users**, so lock that group down first:

1. **All Users**: *Blocked* (or no access) on every database. A new account sees nothing until it's in a group.
2. Create groups and give each **only** its connection:

   | Group | Data access |
   |---|---|
   | Gemini - District | Gemini - District |
   | Gemini - North High, ... | that school's connection |
   | Canvas Data (optional) | Canvas Data 2 |

   Give *query builder* access; allow *native SQL* only to people who need it. Even with SQL, the per-school logins can't see other schools.
3. Make a **collection per group** (Our analytics → New collection) for that group's saved questions and dashboards, and give other groups no access to it.

A useful starting point for the Gemini groups: the **Prompts Detail** and **Flagged Prompts** tables (views), filtered by `School`, `Current Sub OU` and date. Untick **Is Shared Copy** before attributing a prompt to a student.

### Google sign-in (optional)

1. In the Google Cloud console, in a project in your Workspace organization: **APIs & Services → OAuth consent screen**, user type **Internal**.
2. **Credentials → Create credentials → OAuth client ID → Web application.** Set Authorized JavaScript origins to `https://<MB_HOSTNAME>`, and the redirect URI to the same URL.
3. Put the **Client ID** in `GOOGLE_CLIENT_ID` in `.env` (Metabase doesn't need the secret), append `:docker-compose.google.yml` to `COMPOSE_FILE`, and run `docker compose up -d`.

Only people who already have a Metabase account can then sign in with Google; accounts aren't created on first sign-in. To limit who gets an account to certain OUs, use `metabase_sync.py` (section 8).

## 7. Workspaces: saving your own tables (optional)

The data databases stay read-only. With `workspace.sql`, staff save query results and uploads in a separate database (default name `workspace`), with one schema per group:

| Schema | Who can create, change and drop tables in it |
|---|---|
| `<group>_work`, e.g. `district_work`, `north_high_work` | members of that group |
| `uploads_work` | target for Metabase CSV uploads |
| `cd2`, `cd2_logs`, `cd2_quizzes` (only with `canvas_link.sql`) | nobody. These are read-only links to Canvas Data 2 |

**Gemini data isn't linked**, on purpose. Students' chats stay behind the per-school limits and query logging and can't be copied into workspaces.

### Set up (Postgres superuser)

```
psql -h <db-host> -U postgres -d postgres -f workspace.sql -v groups='district,north_high,south_high'
# optional, Canvas Data 2 on the same server (after db_roles.sql with canvas_role):
psql -h <db-host> -U postgres -d workspace -f canvas_link.sql -v pw_canvas=<mb_canvas password>
```

`workspace.sql` prints a random password for each new Metabase workspace login (`mb_ws_district`, `mb_ws_north_high`, ...). Copy them into Metabase. Allow them in `pg_hba.conf`:

```
host  workspace    +ws_member  <metabase-host-ip>/32  scram-sha-256
host  workspace    +ws_member  <power-user-subnet>    scram-sha-256
host  canvasdata2  mb_canvas   127.0.0.1/32           scram-sha-256   # only with canvas_link.sql
```

Re-run `workspace.sql` with more groups to add them. Re-run `canvas_link.sql` afterwards so new groups get the Canvas links in their search path.

### Metabase

- **Add one connection per group:** "Workspace - North High" and so on, database `workspace`, login `mb_ws_north_high`. Under schemas, choose **only `north_high_work`**. Don't let Metabase scan the `cd2*` linked schemas, which is slow; people browse Canvas through the "Canvas Data 2" connection.
- **Give each Metabase group access** to its workspace connection.
- **Turn on CSV uploads** under Admin → Settings → Uploads, pointing at the "Workspace - Uploads" connection, schema `uploads_work`.

**Saving a result from Metabase:** run the question, download it as CSV, then upload the CSV. That suits up to tens of thousands of rows; Metabase caps upload size. `CREATE TABLE ... AS` in Metabase's SQL editor isn't reliable, because Metabase expects queries to return rows.

### Power users (DBeaver, pgAdmin, psql)

Give a person their own login and one or more groups:

```sql
-- as a superuser, connected to the workspace database
CALL admin.add_power_user('jsmith', ARRAY['north_high']);
\password jsmith
```

With `canvas_link.sql`, they can build tables straight from Canvas data:

```sql
CREATE TABLE north_high_work.late_submissions_fall AS
SELECT s.user_id, s.assignment_id, s.submitted_at, s.cached_due_date
FROM cd2.submissions s
WHERE s.submitted_at > s.cached_due_date
  AND s.submitted_at >= '2026-08-01';
```

Filters and totals run on the Canvas database's side. Joins of two very large Canvas tables pull a lot of rows across the link, so filter first. Reads through the link use `mb_canvas`, so its 5-minute query limit applies to the Canvas part of the query.

New tables automatically belong to the group, not just their creator, so teammates can change or drop them. The creator and time are recorded either way.

### Housekeeping

```sql
-- as a superuser, or a member of admin_group (default: district)
SELECT * FROM admin.ws_tables ORDER BY size_bytes DESC;                      -- biggest
SELECT * FROM admin.ws_tables WHERE last_read < now() - interval '90 days';  -- unused
SELECT admin.refresh_cd2();   -- after Canvas adds tables (superuser)
```

## 8. Accounts from Google OUs (`metabase_sync.py`, off until enabled)

`metabase_sync.py` runs on the same Windows machine as the pipeline and shares its `config.ini` and GAM. It gives everyone in chosen OUs, including their sub-OUs, a Metabase account. It deactivates accounts for people who leave those OUs or are suspended in Google, and can put people in Metabase groups by OU. Settings are in `[metabase_sync]` and `[metabase_groups]` in `config.ini`.

**Safety rules:**
- Accounts it creates or adopts go in the **Synced from Google** group, and only members of that group are ever deactivated or have groups changed. Accounts you make by hand for people outside the OUs are left alone.
- Admins and anyone in `exclude` are never changed. Whole sub-OUs, such as service accounts, can be skipped with `exclude_ous`.
- Only groups listed in `[metabase_groups]` are managed, and for synced users the sync both adds and removes them. Manage every other group by hand.
- If more than `max_deactivate` accounts would be deactivated in one run, nobody is deactivated and the run reports an error.
- To keep someone in the OU out of Metabase, add them to `exclude`. Deactivating a synced account by hand gets undone on the next run.

**Turning it on:**

1. Set `org_units`, `exclude_ous` and optionally `[metabase_groups]`, then preview the Google side. This works while disabled and needs no API key:
   `python metabase\metabase_sync.py --dry-run`
2. In Metabase, create an API key: **Admin → Settings → Authentication → API Keys**, group **Administrators**. Put it in `api_key` (or the `METABASE_API_KEY` environment variable) along with `url`. Run `--dry-run` again to see exactly what would change.
3. Create any groups named in `[metabase_groups]` in Metabase. The sync creates **Synced from Google** itself.
4. Set `enabled = true`, run `python metabase\metabase_sync.py` once, then schedule it:
   `powershell -ExecutionPolicy Bypass -File .\register_task.ps1 -Job MetabaseSync` (daily 5:30 AM).

**Email:** every account it creates gets Metabase's invitation email (if SMTP is set), so the first run emails everyone in the OUs at once. Group changes and deactivations send nothing. The sync's own report goes through `[email]` when something changes or fails (`notify`).

## Operations

- **Upgrades:** `METABASE_VERSION=v0.64-lts` follows the long-term-support line. Back up first, then `docker compose pull && docker compose up -d`.
- **Backups:** Metabase's settings (users, groups, questions, dashboards) live in the `metabase-db` volume:
  `docker compose exec metabase-db pg_dump -U metabase metabase > metabase-backup.sql`
  Also keep `MB_ENCRYPTION_SECRET_KEY` somewhere safe. Without it, saved database passwords can't be decrypted.
- **Who looked at what:** every query from the `mb_*` logins is in the Postgres server log, tagged with the Metabase user ID (Admin → People shows the ID).
- **New school:** re-run `db_roles.sql` with the school added to `schools`, then add a connection and group in Metabase.
