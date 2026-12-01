# Optional: PostgreSQL in Docker

If you don't already have a PostgreSQL server, this folder runs one in a Docker container, set up for Gemini Vault. Skip it if you already have one: the pipeline only needs a database and a login that can create a schema in it.

It runs the official `postgres` image (version 18 by default) on a Linux host with Docker. The data lives in a Docker volume on that host, under your district's control. On first start it creates:

- the **`geminivault`** database;
- the **`gemini_loader`** login, which owns that database. `gemini_vault.py` connects as this login;
- daily server log files kept for a month. The Metabase logins write every query to them.

The built-in **`postgres`** superuser is for admin work only: `metabase/db_roles.sql`, `metabase/workspace.sql` and backups.

| File | Purpose |
|---|---|
| `docker-compose.yml` | The PostgreSQL container |
| `.env.example` | Settings. Copy to `.env` (never commit it) |
| `initdb/01-geminivault.sh` | Creates the database and loader login on first start |
| `backup.sh` | Nightly `pg_dump` to `./backups` |

## 1. Start it

```bash
cd postgres
cp .env.example .env        # set POSTGRES_PASSWORD and GEMINI_LOADER_PASSWORD
docker compose up -d
docker compose logs postgres   # look for "Created database geminivault"
```

The setup script runs only on the **first** start, with an empty data volume. If you change the database name, login or loader password in `.env` afterwards, change them in Postgres too (e.g. `ALTER ROLE gemini_loader PASSWORD '...'`), because editing `.env` alone doesn't.

## 2. Firewall it

The port (5432) is published to the network so the Windows machine running `gemini_vault.py`, and Metabase if you use it, can connect. Allow only those hosts. Docker publishes ports *around* ufw, so use Docker's `DOCKER-USER` chain (replace `eth0` and the IPs):

```bash
sudo iptables -I DOCKER-USER -i eth0 -p tcp -m conntrack --ctorigdstport 5432 -j DROP
sudo iptables -I DOCKER-USER -i eth0 -p tcp -m conntrack --ctorigdstport 5432 -s <pipeline-pc-IP> -j ACCEPT
sudo iptables -I DOCKER-USER -i eth0 -p tcp -m conntrack --ctorigdstport 5432 -s <metabase-host-IP> -j ACCEPT
sudo apt install iptables-persistent && sudo netfilter-persistent save   # keep it after reboot
```

Inside Postgres, the image accepts password logins from any address. The firewall is what limits who can reach it, and every login needs its password.

If the pipeline and Metabase both run on this same host, set `PG_BIND=127.0.0.1` in `.env` instead, and nothing is exposed.

## 3. Point the pipeline at it

In `config.ini` on the Windows machine:

```ini
[postgres]
dsn = host=<docker-host> port=5432 dbname=geminivault user=gemini_loader options='-c search_path=gemini'
```

Set the password with the `GEMINI_PG_PASSWORD` environment variable (or add `password=...` to the dsn), then run `python gemini_vault.py initdb`.

## 4. Metabase logins (optional)

Run the Metabase scripts as the `postgres` superuser through the container. You don't need psql on your own machine:

```bash
docker compose exec -T postgres psql -U postgres -d geminivault -v schools='North High,South High' < ../metabase/db_roles.sql
docker compose exec -T postgres psql -U postgres -d postgres -v groups='district,north_high' < ../metabase/workspace.sql
```

You can skip the `pg_hba.conf` steps in the Metabase README; the firewall above does that job here. In Metabase, the database host is this Docker host's address.

## 5. Backups

`backup.sh` writes a compressed dump of the database (plus logins, in `globals.sql`) to `./backups` and keeps 14 days. Schedule it with root's crontab, because the backup folder belongs to root:

```bash
sudo crontab -e
30 2 * * *  /path/to/GeminiVault/postgres/backup.sh >> /var/log/gemini-backup.log 2>&1
```

Copy `./backups` somewhere else as well, such as another server or your backup system, since a backup on the same disk doesn't help if that disk fails.

**Restore** into an empty database:

```bash
docker compose exec -T postgres psql -U postgres -f /backups/globals.sql          # logins (errors for ones that exist are fine)
docker compose exec -T postgres createdb -U postgres -O gemini_loader geminivault
docker compose exec -T postgres pg_restore -U postgres -d geminivault /backups/geminivault-YYYY-MM-DD.dump
```

## Operations

- **Server logs** (connections, and every query from the Metabase logins):
  `docker compose exec postgres sh -c 'ls $PGDATA/log'`, then `docker compose exec postgres sh -c 'tail -f $PGDATA/log/postgresql-$(date +%d).log'`
- **psql as superuser:** `docker compose exec postgres psql -U postgres -d geminivault`
- **Minor updates** (18.1 to 18.2): `docker compose pull && docker compose up -d`.
- **Upgrading** to a new major version (18 to 19): data files aren't compatible between major versions. Take a backup, stop the container, change `PG_VERSION`, start with a fresh volume (`docker compose down -v` deletes the old data, so be sure the backup is good), then restore.
- **Memory:** set `PG_SHARED_BUFFERS` to about a quarter of the RAM you give the database and `PG_EFFECTIVE_CACHE_SIZE` to about three quarters.
