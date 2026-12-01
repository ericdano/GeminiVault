-- Useful queries for reviewing Gemini activity.
-- Run this first in a new session (tables live in the "gemini" schema):
SET search_path TO gemini;

-- prompts_detail is the main view: every prompt with student name, school
-- (school = when the prompt was loaded; current_school / current_sub_ou = today).

-- One school's prompts this week
SELECT prompt_ts AT TIME ZONE 'America/Los_Angeles' AS local_time, full_name, user_email, current_sub_ou,
       left(prompt, 300) AS prompt
FROM prompts_detail
WHERE school = 'North High' AND prompt_ts >= now() - interval '7 days'
ORDER BY prompt_ts DESC;

-- Flagged prompts for one school, ignoring turns copied from someone else's shared chat
SELECT prompt_ts AT TIME ZONE 'America/Los_Angeles' AS local_time, full_name, current_sub_ou, category, severity,
       left(prompt, 300) AS prompt
FROM flagged_prompts
WHERE school = 'South High' AND NOT is_shared_copy
ORDER BY severity DESC, prompt_ts DESC;

-- Usage by school and grade OU this month
SELECT current_school, current_sub_ou, count(*) AS prompts, count(DISTINCT user_email) AS students
FROM prompts_detail
WHERE prompt_ts >= date_trunc('month', now())
GROUP BY 1, 2
ORDER BY 1, 2;

-- Flag counts by school
SELECT school, category, count(*) AS prompts, count(DISTINCT user_email) AS students
FROM flagged_prompts
GROUP BY 1, 2
ORDER BY 1, 3 DESC;

-- Flagged prompts from the last 7 days, most severe first
SELECT prompt_ts AT TIME ZONE 'America/Los_Angeles' AS local_time, user_email, category, severity, left(prompt, 300) AS prompt
FROM flagged_prompts
WHERE prompt_ts >= now() - interval '7 days'
ORDER BY severity DESC, prompt_ts DESC;

-- Students with the most flagged prompts since Aug 1
SELECT user_email, count(*) AS flags, string_agg(DISTINCT category, ', ') AS categories
FROM flagged_prompts
WHERE prompt_ts >= '2026-08-01'
GROUP BY user_email
ORDER BY flags DESC
LIMIT 50;

-- Full-text search (stemmed): e.g. anything about "weapon"
SELECT prompt_ts, user_email, left(prompt, 300)
FROM gemini_prompts
WHERE to_tsvector('english', prompt) @@ websearch_to_tsquery('english', 'weapon')
ORDER BY prompt_ts DESC;

-- Late-night usage (11pm-5am local)
SELECT user_email, count(*) AS late_prompts
FROM gemini_prompts
WHERE extract(hour FROM prompt_ts AT TIME ZONE 'America/Los_Angeles') >= 23
   OR extract(hour FROM prompt_ts AT TIME ZONE 'America/Los_Angeles') < 5
GROUP BY user_email
ORDER BY late_prompts DESC
LIMIT 50;

-- Heaviest users yesterday
SELECT user_email, count(*) AS prompts
FROM gemini_prompts
WHERE (prompt_ts AT TIME ZONE 'America/Los_Angeles')::date = current_date - 1
GROUP BY user_email
ORDER BY prompts DESC
LIMIT 25;

-- Whole conversation for a student on a day (context for a flag)
SELECT prompt_ts, prompt, response
FROM gemini_prompts
WHERE user_email = 'student@example.org'
  AND (prompt_ts AT TIME ZONE 'America/Los_Angeles')::date = '2026-11-20'
ORDER BY prompt_ts;

-- Pipeline health
SELECT status, count(*), sum(rows_inserted) FROM vault_exports GROUP BY status;
