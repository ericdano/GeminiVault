-- Optional: read-only links from the workspace database to a Canvas Data 2
-- database on the same Postgres server, so staff can build tables straight
-- from Canvas data (CREATE TABLE north_high_work.x AS SELECT ... FROM cd2.submissions).
--
-- Run as a superuser, AFTER db_roles.sql (with -v canvas_role=...) and workspace.sql:
--
--   psql -h <db-host> -U postgres -d workspace -f canvas_link.sql -v pw_canvas=<mb_canvas password>
--
-- Variables:
--   pw_canvas    mb_canvas's password (printed by db_roles.sql). Required.
--   canvas_db    Canvas Data 2 database (default canvasdata2).
--   canvas_host  host the link connects to (default 127.0.0.1, this server).
--
-- Builds schemas cd2, cd2_logs, cd2_quizzes linking to canvas, canvas_logs and
-- new_quizzes, and admin.refresh_cd2() to pick up new Canvas tables later.
-- Every workspace user reads Canvas as mb_canvas (read-only, 5-minute limit).
-- No one but superusers gets USAGE on the server, so the password stays hidden.

\set ON_ERROR_STOP on
\if :{?pw_canvas}
\else
  \echo 'Pass the mb_canvas password: -v pw_canvas=...'
  \quit
\endif
\if :{?canvas_db}
\else
  \set canvas_db canvasdata2
\endif
\if :{?canvas_host}
\else
  \set canvas_host 127.0.0.1
\endif

SELECT to_regprocedure('admin.ws_search_path(text)') IS NOT NULL AS is_workspace \gset
\if :is_workspace
\else
  \echo 'Run this connected to the workspace database (-d), after workspace.sql.'
  \quit
\endif

CREATE EXTENSION IF NOT EXISTS postgres_fdw;

SELECT format('CREATE SERVER cd2_server FOREIGN DATA WRAPPER postgres_fdw OPTIONS (host %L, port %L, dbname %L, fetch_size %L, use_remote_estimate %L)',
              :'canvas_host', '5432', :'canvas_db', '10000', 'true')
WHERE NOT EXISTS (SELECT 1 FROM pg_foreign_server WHERE srvname = 'cd2_server') \gexec

DROP USER MAPPING IF EXISTS FOR PUBLIC SERVER cd2_server;
CREATE USER MAPPING FOR PUBLIC SERVER cd2_server
    OPTIONS (user 'mb_canvas', password :'pw_canvas');

CREATE SCHEMA IF NOT EXISTS cd2;
CREATE SCHEMA IF NOT EXISTS cd2_logs;
CREATE SCHEMA IF NOT EXISTS cd2_quizzes;
GRANT USAGE ON SCHEMA cd2, cd2_logs, cd2_quizzes TO ws_member;

-- Imports any Canvas tables not linked yet (re-run after Canvas adds tables).
CREATE OR REPLACE FUNCTION admin.refresh_cd2() RETURNS text
LANGUAGE plpgsql SET search_path = pg_catalog AS $fn$
DECLARE
    m record;
    existing text;
    before int;
    added int := 0;
BEGIN
    FOR m IN SELECT * FROM (VALUES ('canvas', 'cd2'), ('canvas_logs', 'cd2_logs'),
                                   ('new_quizzes', 'cd2_quizzes')) AS t(remote, local) LOOP
        SELECT string_agg(quote_ident(c.relname), ', '), count(*)
          INTO existing, before
          FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname = m.local AND c.relkind = 'f';
        EXECUTE format('IMPORT FOREIGN SCHEMA %I %s FROM SERVER cd2_server INTO %I',
                       m.remote,
                       CASE WHEN existing IS NULL THEN '' ELSE 'EXCEPT (' || existing || ')' END,
                       m.local);
        EXECUTE format('GRANT SELECT ON ALL TABLES IN SCHEMA %I TO ws_member', m.local);
        added := added + (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                          WHERE n.nspname = m.local AND c.relkind = 'f') - before;
    END LOOP;
    RETURN format('%s new Canvas tables linked', added);
END
$fn$;
REVOKE ALL ON FUNCTION admin.refresh_cd2() FROM PUBLIC;
SELECT admin.refresh_cd2();

-- Add the Canvas schemas to every workspace login's search_path.
SELECT format('ALTER ROLE %I IN DATABASE %I SET search_path = %s',
              'mb_ws_' || grp, current_database(), admin.ws_search_path(grp))
FROM admin.ws_groups \gexec

-- pg_hba.conf must allow the link itself:
--   host  canvasdata2  mb_canvas  127.0.0.1/32  scram-sha-256
-- then: SELECT pg_reload_conf();
