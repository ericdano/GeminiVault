-- Optional: a workspace database where staff can save their own tables
-- (query results, CSV uploads), one schema per group.
--
-- Run as a superuser, AFTER db_roles.sql:
--
--   psql -h <db-host> -U postgres -d postgres -f workspace.sql -v groups='district,north_high,south_high'
--
-- Variables:
--   groups       comma-separated group names (lowercase letters, digits, _).
--                Default: district. An "uploads" group is always added as the
--                target for Metabase CSV uploads.
--   ws_db        database name (default: workspace).
--   admin_group  group whose members may see the housekeeping view
--                admin.ws_tables (default: district).
--
-- Safe to re-run, e.g. to add a group. New Metabase logins get random
-- passwords, printed once at the end. Copy them into Metabase. Existing
-- passwords are left alone.
--
-- What it builds:
--   database  <ws_db>
--   schemas   <group>_work       one per group
--   roles     ws_<group>         owns <group>_work; members can create, change, drop
--             mb_ws_<group>      Metabase login for that group's workspace
--   admin     ws_groups          the group list
--             ws_objects         who created each table and when
--             ws_tables          housekeeping view: size, creator, last read
--             add_power_user()   give a person their own login (DBeaver, pgAdmin)
--
-- To also link a Canvas Data 2 database read-only, run canvas_link.sql next.
--
-- Deliberately NOT linked: the Gemini database. Student chats stay behind the
-- per-school limits and query logging and can't be copied into workspaces.

\set ON_ERROR_STOP on
\if :{?groups}
\else
  \set groups district
\endif
\if :{?ws_db}
\else
  \set ws_db workspace
\endif
\if :{?admin_group}
\else
  \set admin_group district
\endif

SELECT format('CREATE DATABASE %I', :'ws_db')
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'ws_db') \gexec

\connect :"ws_db"

REVOKE ALL ON DATABASE :"ws_db" FROM PUBLIC;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;

CREATE SCHEMA IF NOT EXISTS admin;
REVOKE ALL ON SCHEMA admin FROM PUBLIC;

-- ------------------------------------------------------------------ groups ---
CREATE TABLE IF NOT EXISTS admin.ws_groups (
    grp         text PRIMARY KEY CHECK (grp ~ '^[a-z][a-z0-9_]*$'),
    description text
);
INSERT INTO admin.ws_groups (grp, description)
SELECT trim(both '_' FROM lower(regexp_replace(trim(g), '[^A-Za-z0-9]+', '_', 'g'))), trim(g)
FROM unnest(string_to_array(:'groups', ',')) AS g
WHERE trim(g) <> ''
ON CONFLICT (grp) DO NOTHING;
INSERT INTO admin.ws_groups (grp, description)
VALUES ('uploads', 'Shared target for Metabase CSV uploads')
ON CONFLICT (grp) DO NOTHING;

SELECT 'CREATE ROLE ws_member NOLOGIN'
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ws_member') \gexec

SELECT format('CREATE ROLE %I NOLOGIN IN ROLE ws_member', 'ws_' || grp)
FROM admin.ws_groups
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ws_' || grp) \gexec

-- Metabase logins, random password for new ones only
CREATE TEMP TABLE new_logins (login text, password text);
INSERT INTO new_logins
SELECT 'mb_ws_' || grp, replace(gen_random_uuid()::text, '-', '')
FROM admin.ws_groups
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mb_ws_' || grp);

SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', login, password) FROM new_logins \gexec

SELECT format('GRANT %I TO %I', 'ws_' || grp, 'mb_ws_' || grp) FROM admin.ws_groups \gexec

GRANT CONNECT, TEMPORARY ON DATABASE :"ws_db" TO ws_member;

SELECT format('CREATE SCHEMA IF NOT EXISTS %I AUTHORIZATION %I', grp || '_work', 'ws_' || grp)
FROM admin.ws_groups \gexec

-- search_path: the group's own schema, plus the Canvas links if canvas_link.sql made them.
CREATE OR REPLACE FUNCTION admin.ws_search_path(p_grp text) RETURNS text
LANGUAGE sql STABLE SET search_path = pg_catalog AS $fn$
    SELECT string_agg(quote_ident(s), ', ' ORDER BY ord)
    FROM (SELECT p_grp || '_work' AS s, 0 AS ord
          UNION ALL
          SELECT nspname, 1 FROM pg_namespace WHERE nspname IN ('cd2', 'cd2_logs', 'cd2_quizzes')) x
$fn$;

SELECT format('ALTER ROLE %I IN DATABASE %I SET %s', 'mb_ws_' || grp, current_database(), s)
FROM admin.ws_groups,
     LATERAL unnest(ARRAY[
        'statement_timeout = ''15min''',
        'idle_in_transaction_session_timeout = ''10min''',
        'log_statement = ''all''',
        'search_path = ' || admin.ws_search_path(grp)]) AS s \gexec

-- --------------------------------------- shared ownership + who-made-what ---
-- Tables are normally owned by whoever created them, so teammates couldn't
-- change or drop them. This trigger hands each new table/view in a *_work
-- schema to the group role that owns the schema, and records the creator.
CREATE TABLE IF NOT EXISTS admin.ws_objects (
    schema_name text NOT NULL,
    object_name text NOT NULL,
    object_type text NOT NULL,
    created_by  text NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (schema_name, object_name)
);

CREATE OR REPLACE FUNCTION admin.ws_on_create() RETURNS event_trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $fn$
DECLARE
    r record;
    grp_owner name;
    obj name;
BEGIN
    FOR r IN SELECT * FROM pg_event_trigger_ddl_commands() LOOP
        CONTINUE WHEN r.schema_name IS NULL OR r.schema_name NOT LIKE '%\_work'
                   OR r.object_type NOT IN ('table', 'view', 'materialized view');
        SELECT pg_get_userbyid(n.nspowner), c.relname INTO grp_owner, obj
          FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE c.oid = r.objid;
        EXECUTE format('ALTER %s %s OWNER TO %I',
                       CASE r.object_type WHEN 'table' THEN 'TABLE'
                                          WHEN 'view' THEN 'VIEW'
                                          ELSE 'MATERIALIZED VIEW' END,
                       r.object_identity, grp_owner);
        INSERT INTO admin.ws_objects (schema_name, object_name, object_type, created_by)
        VALUES (r.schema_name, obj, r.object_type, session_user)
        ON CONFLICT (schema_name, object_name)
        DO UPDATE SET object_type = EXCLUDED.object_type, created_by = EXCLUDED.created_by,
                      created_at = now();
    END LOOP;
END
$fn$;

CREATE OR REPLACE FUNCTION admin.ws_on_drop() RETURNS event_trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $fn$
BEGIN
    DELETE FROM admin.ws_objects o
     USING pg_event_trigger_dropped_objects() d
     WHERE d.schema_name LIKE '%\_work' AND d.object_type IN ('table', 'view', 'materialized view')
       AND o.schema_name = d.schema_name AND o.object_name = d.object_name;
END
$fn$;

REVOKE ALL ON FUNCTION admin.ws_on_create(), admin.ws_on_drop() FROM PUBLIC;

DROP EVENT TRIGGER IF EXISTS ws_on_create;
CREATE EVENT TRIGGER ws_on_create ON ddl_command_end
    WHEN TAG IN ('CREATE TABLE', 'CREATE TABLE AS', 'SELECT INTO',
                 'CREATE VIEW', 'CREATE MATERIALIZED VIEW')
    EXECUTE FUNCTION admin.ws_on_create();

DROP EVENT TRIGGER IF EXISTS ws_on_drop;
CREATE EVENT TRIGGER ws_on_drop ON sql_drop
    WHEN TAG IN ('DROP TABLE', 'DROP VIEW', 'DROP MATERIALIZED VIEW', 'DROP SCHEMA')
    EXECUTE FUNCTION admin.ws_on_drop();

-- ---------------------------------------------------------- housekeeping ---
CREATE OR REPLACE VIEW admin.ws_tables AS
SELECT n.nspname                               AS schema_name,
       c.relname                               AS table_name,
       CASE c.relkind WHEN 'r' THEN 'table' WHEN 'p' THEN 'table'
                      WHEN 'v' THEN 'view' WHEN 'm' THEN 'materialized view' END AS kind,
       pg_get_userbyid(c.relowner)             AS owner,
       o.created_by,
       o.created_at,
       s.n_live_tup                            AS approx_rows,
       pg_size_pretty(pg_total_relation_size(c.oid)) AS size,
       pg_total_relation_size(c.oid)           AS size_bytes,
       greatest(s.last_seq_scan, s.last_idx_scan) AS last_read
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN admin.ws_objects o ON o.schema_name = n.nspname AND o.object_name = c.relname
LEFT JOIN pg_stat_user_tables s ON s.relid = c.oid
WHERE n.nspname LIKE '%\_work' AND c.relkind IN ('r', 'p', 'v', 'm');

SELECT format('GRANT USAGE ON SCHEMA admin TO %I', 'ws_' || grp),
       format('GRANT SELECT ON admin.ws_tables, admin.ws_groups TO %I', 'ws_' || grp)
FROM admin.ws_groups WHERE grp = :'admin_group' \gexec

-- ------------------------------------------------------------ power users ---
-- CALL admin.add_power_user('jsmith', ARRAY['north_high']);   then:  \password jsmith
-- (Setting the password with \password keeps it out of the server log.)
CREATE OR REPLACE PROCEDURE admin.add_power_user(p_login text, p_groups text[])
LANGUAGE plpgsql SET search_path = pg_catalog AS $fn$
DECLARE
    g text;
    db text := current_database();
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = p_login) THEN
        EXECUTE format('CREATE ROLE %I LOGIN', p_login);
    END IF;
    FOREACH g IN ARRAY p_groups LOOP
        IF NOT EXISTS (SELECT 1 FROM admin.ws_groups WHERE grp = g) THEN
            RAISE EXCEPTION 'Unknown workspace group: %', g;
        END IF;
        EXECUTE format('GRANT %I TO %I', 'ws_' || g, p_login);
    END LOOP;
    EXECUTE format('ALTER ROLE %I IN DATABASE %I SET statement_timeout = %L', p_login, db, '30min');
    EXECUTE format('ALTER ROLE %I IN DATABASE %I SET idle_in_transaction_session_timeout = %L', p_login, db, '10min');
    EXECUTE format('ALTER ROLE %I IN DATABASE %I SET log_statement = %L', p_login, db, 'all');
    EXECUTE format('ALTER ROLE %I IN DATABASE %I SET search_path = %s',
                   p_login, db, admin.ws_search_path(p_groups[1]));
    RAISE NOTICE 'Created/updated %. Now set a password with: \password %', p_login, p_login;
END
$fn$;
REVOKE ALL ON PROCEDURE admin.add_power_user(text, text[]) FROM PUBLIC;

-- ----------------------------------------------------------------- output ---
\echo
\echo 'New Metabase workspace logins (shown once; existing logins are not listed):'
SELECT login, password FROM new_logins ORDER BY login;

-- pg_hba.conf additions (then SELECT pg_reload_conf();):
--   host  workspace  +ws_member   <docker-host-ip>/32      scram-sha-256
--   host  workspace  +ws_member   <power-user-subnet>      scram-sha-256
