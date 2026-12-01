#!/bin/bash
# Runs once, on the first start with an empty data volume (official postgres
# image, /docker-entrypoint-initdb.d). Creates the Gemini Vault database and
# the loader login that gemini_vault.py connects as.
set -euo pipefail

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres \
     -v db="$GEMINI_DB" -v loader="$GEMINI_LOADER_USER" -v pw="$GEMINI_LOADER_PASSWORD" <<'SQL'
CREATE ROLE :"loader" LOGIN PASSWORD :'pw';
CREATE DATABASE :"db" OWNER :"loader";
REVOKE ALL ON DATABASE :"db" FROM PUBLIC;
SQL

echo "Created database $GEMINI_DB owned by $GEMINI_LOADER_USER."
