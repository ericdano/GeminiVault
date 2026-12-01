#!/bin/bash
# Nightly backup of the Gemini Vault database to ./backups, keeping KEEP_DAYS
# days (default 14). Schedule with cron on the Docker host, e.g.:
#   30 2 * * *  /path/to/GeminiVault/postgres/backup.sh >> /var/log/gemini-backup.log 2>&1
set -euo pipefail
cd "$(dirname "$0")"
DB=$(grep -E '^GEMINI_DB=' .env | cut -d= -f2- || true)
DB=${DB:-geminivault}
KEEP_DAYS=${KEEP_DAYS:-14}
FILE="$DB-$(date +%F).dump"

docker compose exec -T postgres pg_dump -U postgres -Fc -f "/backups/$FILE" "$DB"
docker compose exec -T postgres pg_dumpall -U postgres --globals-only -f /backups/globals.sql
# Remove this database's dumps older than KEEP_DAYS.
find ./backups -maxdepth 1 -type f -name "$DB-*.dump" -mtime +"$KEEP_DAYS" -delete
echo "$(date '+%F %T') backed up $DB to backups/$FILE"
