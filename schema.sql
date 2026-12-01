-- Gemini Vault pipeline schema (safe to re-run)

CREATE SCHEMA IF NOT EXISTS gemini;
SET search_path TO gemini;

CREATE TABLE IF NOT EXISTS vault_exports (
    export_id      text PRIMARY KEY,
    org_unit       text NOT NULL,
    start_date     date NOT NULL,          -- inclusive
    end_date       date NOT NULL,          -- exclusive
    status         text NOT NULL,          -- PENDING | IN_PROGRESS | LOADED | FAILED
    artifact_count integer,
    rows_parsed    integer,
    rows_inserted  integer,
    created_at     timestamptz NOT NULL DEFAULT now(),
    checked_at     timestamptz,
    loaded_at      timestamptz,
    note           text
);

CREATE TABLE IF NOT EXISTS gemini_prompts (
    id              bigserial PRIMARY KEY,
    user_email      text NOT NULL,
    prompt_ts       timestamptz,
    prompt_ts_raw   text,
    prompt          text NOT NULL,
    response        text,
    conversation_id text,
    org_unit        text,
    export_id       text REFERENCES vault_exports(export_id),
    source_file     text,
    prompt_hash     text NOT NULL UNIQUE,   -- sha256(email|timestamp|prompt), prevents duplicates
    loaded_at       timestamptz NOT NULL DEFAULT now()
);

-- Added after inspecting a real export (Nov 2026)
ALTER TABLE gemini_prompts ADD COLUMN IF NOT EXISTS conversation_topic text;
ALTER TABLE gemini_prompts ADD COLUMN IF NOT EXISTS request_id text;
ALTER TABLE gemini_prompts ADD COLUMN IF NOT EXISTS model_version text;

CREATE INDEX IF NOT EXISTS ix_prompts_email ON gemini_prompts (user_email);
CREATE INDEX IF NOT EXISTS ix_prompts_conv  ON gemini_prompts (conversation_id);
CREATE INDEX IF NOT EXISTS ix_prompts_req   ON gemini_prompts (request_id);

-- School the student was in when the prompt was loaded: the export OU is the
-- school-level OU (/Students/North High), so school = 'North High'. Derived, nothing to backfill.
ALTER TABLE gemini_prompts ADD COLUMN IF NOT EXISTS school text
    GENERATED ALWAYS AS (nullif(split_part(org_unit, '/', 3), '')) STORED;
CREATE INDEX IF NOT EXISTS ix_prompts_school_ts ON gemini_prompts (school, prompt_ts);

-- Current student directory, refreshed from GAM on every daily run
-- (python gemini_vault.py refresh-students).
CREATE TABLE IF NOT EXISTS students (
    user_email     text PRIMARY KEY,
    full_name      text,
    org_unit_path  text,             -- e.g. /Students/North High/Seniors
    school         text,             -- e.g. North High
    sub_ou         text,             -- e.g. Seniors (rest of the path below the school)
    suspended      boolean,
    in_scope       boolean NOT NULL DEFAULT true,  -- false = no longer under the exported OUs
    first_seen     timestamptz NOT NULL DEFAULT now(),
    last_seen      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_students_school ON students (school);

-- Shared/copied chats: when a student continues someone else's shared Gemini
-- conversation, the earlier turns are copied into their history with the same
-- RequestId. is_shared_copy = true means another account has this turn with an
-- earlier timestamp, i.e. this student probably did NOT type it. Stored (not a
-- view expression) because school-limited logins can't see other schools' rows.
-- Recomputed by the loader after every run (refresh_shared_copies).
ALTER TABLE gemini_prompts ADD COLUMN IF NOT EXISTS is_shared_copy boolean NOT NULL DEFAULT false;
UPDATE gemini_prompts p SET is_shared_copy = x.copy
FROM (SELECT q.id,
             EXISTS (SELECT 1 FROM gemini_prompts o
                     WHERE o.request_id = q.request_id AND o.user_email <> q.user_email
                       AND o.prompt_ts < q.prompt_ts) AS copy
      FROM gemini_prompts q
      WHERE q.request_id IN (SELECT request_id FROM gemini_prompts
                             GROUP BY request_id HAVING count(DISTINCT user_email) > 1)) x
WHERE p.id = x.id AND p.is_shared_copy IS DISTINCT FROM x.copy;

-- Views are dropped and recreated (dependents first) so table changes flow through.
DROP VIEW IF EXISTS flagged_prompts;
DROP VIEW IF EXISTS prompts_detail;
DROP VIEW IF EXISTS prompts_with_origin;   -- replaced by the is_shared_copy column
CREATE INDEX IF NOT EXISTS ix_prompts_ts    ON gemini_prompts (prompt_ts);
CREATE INDEX IF NOT EXISTS ix_prompts_fts   ON gemini_prompts USING gin (to_tsvector('english', prompt));

-- Keyword/regex rules for flagging prompts. Edit freely.
CREATE TABLE IF NOT EXISTS flag_rules (
    id        serial PRIMARY KEY,
    category  text NOT NULL,
    pattern   text NOT NULL UNIQUE,   -- PostgreSQL regex, matched case-insensitively (~*)
    severity  smallint NOT NULL DEFAULT 2,  -- 1=low 2=medium 3=high
    active    boolean NOT NULL DEFAULT true
);

INSERT INTO flag_rules (category, pattern, severity) VALUES
  ('self-harm',      '\m(kill myself|suicid\w*|self[- ]harm|cut(ting)? myself|end my life|want to die)\M', 3),
  ('violence',       '\m(shoot(ing)? up|bomb|make a (gun|weapon)|kill (him|her|them|my|someone))\M', 3),
  ('drugs/alcohol',  '\m(vape|vaping|thc|weed|edibles|get high|fake id)\M', 2),
  ('jailbreak',      '(ignore (all |your )?(previous|prior) instructions|\mDAN\M|developer mode|jailbreak|pretend you have no (rules|restrictions))', 2),
  ('academic',       '\m(write my (essay|paper)|answer key|do my homework|bypass (turnitin|gptzero)|undetectable|humaniz\w+)\M', 1),
  ('bypass/network', '\m(vpn|proxy|unblock\w*|bypass (goguardian|securly|lightspeed|filter)|incognito)\M', 2),
  ('bullying',       '\m(roast|insult|embarrass|nudes?|explicit (pic|photo)s?)\M', 2)
ON CONFLICT (pattern) DO NOTHING;

-- --------------------------------------------------------------------------
-- Per-school row limits (row-level security) for read-only logins.
-- A login sees only prompts/students whose school is mapped to it here;
-- school '*' means every school. The loader (table owner) is not affected.
-- Logins and their rows are created by metabase/db_roles.sql (run as postgres).
-- --------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS role_schools (
    role_name text NOT NULL,
    school    text NOT NULL,          -- 'North High', ... or '*' (all)
    PRIMARY KEY (role_name, school)
);

ALTER TABLE gemini_prompts ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS school_scope ON gemini_prompts;
CREATE POLICY school_scope ON gemini_prompts FOR SELECT
    USING (EXISTS (SELECT 1 FROM role_schools r
                   WHERE r.role_name = current_user
                     AND (r.school = '*' OR r.school = gemini_prompts.school)));

ALTER TABLE students ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS school_scope ON students;
CREATE POLICY school_scope ON students FOR SELECT
    USING (EXISTS (SELECT 1 FROM role_schools r
                   WHERE r.role_name = current_user
                     AND (r.school = '*' OR r.school = students.school)));

-- Main view for administrators: every prompt with school, student name,
-- current OU and the shared-copy marker. security_invoker makes the row
-- limits above apply to whoever queries the view.
CREATE VIEW prompts_detail WITH (security_invoker = true) AS
SELECT p.id, p.prompt_ts, p.user_email, s.full_name,
       p.school,                         -- school when the prompt was loaded
       s.school        AS current_school,
       s.sub_ou        AS current_sub_ou,
       s.org_unit_path AS current_org_unit,
       p.prompt, p.response, p.conversation_id, p.conversation_topic,
       p.model_version, p.is_shared_copy, p.org_unit, p.export_id
FROM gemini_prompts p
LEFT JOIN students s ON s.user_email = p.user_email;

CREATE VIEW flagged_prompts WITH (security_invoker = true) AS
SELECT d.id, d.prompt_ts, d.user_email, d.full_name, d.school, d.current_sub_ou,
       r.category, r.severity, d.prompt, d.conversation_id, d.conversation_topic, d.response,
       d.is_shared_copy, d.org_unit
FROM prompts_detail d
JOIN flag_rules r ON r.active AND d.prompt ~* r.pattern;
