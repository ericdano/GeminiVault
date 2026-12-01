-- Read-only database logins for Metabase.
-- Run as a superuser (or a role with CREATEROLE), CONNECTED TO THE GEMINI DATABASE,
-- after "python gemini_vault.py initdb" has created the gemini schema:
--
--   psql -h <db-host> -U postgres -d geminivault -f db_roles.sql -v schools='North High,South High'
--
-- Variables:
--   schools      comma-separated school names, exactly as they appear in the
--                "school" column (the OU name just below the root, e.g.
--                /Students/North High -> North High). Optional.
--   canvas_role  optional: also create mb_canvas for a Canvas Data 2 database,
--                with the same read access as this existing read-only role
--                (e.g. -v canvas_role=canvas_readonly).
--   canvas_db    database for mb_canvas (default canvasdata2).
--
-- Safe to re-run, e.g. to add a school. New logins get random passwords,
-- printed ONCE at the end; copy them into Metabase. Existing logins keep their
-- passwords (change one with:  \password mb_gemini_north_high).
--
-- Logins created:
--   mb_gemini_district    every school, plus the export-tracking table
--   mb_gemini_<school>    only that school's prompts and students
--                         (row-level security, gemini.role_schools)
--   mb_canvas             optional, see canvas_role
--
-- Every login: read-only transactions, 5-minute query limit, and every query
-- written to the Postgres server log (log_statement = all). Metabase adds a
-- "-- Metabase:: userID: N ..." comment to each query, so the log shows which
-- Metabase user ran what.

\set ON_ERROR_STOP on
\if :{?schools}
\else
  \set schools ''
\endif
\if :{?canvas_db}
\else
  \set canvas_db canvasdata2
\endif

SELECT pg_get_userbyid(nspowner) AS loader FROM pg_namespace WHERE nspname = 'gemini' \gset
\if :{?loader}
\else
  \echo 'No "gemini" schema in this database. Connect to the Gemini database (-d) and run initdb first.'
  \quit
\endif

-- ------------------------------------------------------------- logins -----
CREATE TEMP TABLE gemini_logins AS
SELECT 'mb_gemini_district'::text AS login, '*'::text AS school
UNION
SELECT 'mb_gemini_' || trim(both '_' FROM lower(regexp_replace(trim(s), '[^A-Za-z0-9]+', '_', 'g'))),
       trim(s)
FROM unnest(string_to_array(:'schools', ',')) AS s
WHERE trim(s) <> '';

CREATE TEMP TABLE new_logins (login text, password text);
INSERT INTO new_logins
SELECT login, replace(gen_random_uuid()::text, '-', '')
FROM gemini_logins
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = login);

SELECT 'CREATE ROLE gemini_reader NOLOGIN'
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gemini_reader') \gexec

SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', login, password) FROM new_logins \gexec
SELECT format('GRANT gemini_reader TO %I', login) FROM gemini_logins \gexec

SELECT format('ALTER ROLE %I SET %s', login, s)
FROM gemini_logins,
     unnest(ARRAY['default_transaction_read_only = on',
                  'statement_timeout = ''5min''',
                  'idle_in_transaction_session_timeout = ''10min''',
                  'log_statement = ''all''']) AS s \gexec

-- -------------------------------------------------------------- grants -----
SELECT format('GRANT CONNECT ON DATABASE %I TO gemini_reader', current_database()) \gexec
GRANT USAGE ON SCHEMA gemini TO gemini_reader;
GRANT SELECT ON gemini.gemini_prompts, gemini.students, gemini.flag_rules,
                gemini.role_schools, gemini.prompts_detail, gemini.flagged_prompts
    TO gemini_reader;
GRANT SELECT ON gemini.vault_exports TO mb_gemini_district;

-- initdb drops and recreates the views, so grant SELECT automatically on
-- anything the loader (owner of the gemini schema) creates there from now on.
ALTER DEFAULT PRIVILEGES FOR ROLE :"loader" IN SCHEMA gemini GRANT SELECT ON TABLES TO gemini_reader;

-- Which schools each login may see (row-level security in schema.sql).
INSERT INTO gemini.role_schools (role_name, school)
SELECT login, school FROM gemini_logins
ON CONFLICT DO NOTHING;

-- ------------------------------------------------- Canvas Data 2 (optional) --
\if :{?canvas_role}
INSERT INTO new_logins
SELECT 'mb_canvas', replace(gen_random_uuid()::text, '-', '')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mb_canvas');
SELECT format('CREATE ROLE mb_canvas LOGIN PASSWORD %L', password)
FROM new_logins WHERE login = 'mb_canvas' \gexec
GRANT :"canvas_role" TO mb_canvas;   -- inherits exactly that role's table access
SELECT format('ALTER ROLE mb_canvas SET %s', s)
FROM unnest(ARRAY['default_transaction_read_only = on',
                  'statement_timeout = ''5min''',
                  'idle_in_transaction_session_timeout = ''10min''',
                  'log_statement = ''all''']) AS s \gexec
GRANT CONNECT ON DATABASE :"canvas_db" TO mb_canvas;
\endif

-- -------------------------------------------------------------- output -----
\echo
\echo 'New Metabase logins (shown once; existing logins are not listed):'
SELECT login, password FROM new_logins ORDER BY login;
\echo 'School limits:'
SELECT role_name, school FROM gemini.role_schools ORDER BY role_name;

-- pg_hba.conf must allow these logins from the Metabase Docker host, e.g.
--   host  geminivault  +gemini_reader  <docker-host-ip>/32  scram-sha-256
--   host  canvasdata2  mb_canvas       <docker-host-ip>/32  scram-sha-256
-- then: SELECT pg_reload_conf();
