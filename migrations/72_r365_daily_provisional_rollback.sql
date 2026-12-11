-- 72_r365_daily_provisional_rollback.sql
-- Undo the EFFECT of the daily PROVISIONAL sync after the code is rolled back
-- (r365-daily-ingest.timer stopped and disabled first). Run as the table owner.
--
--   * Deletes ONLY provisional-only data: daily rows of weeks that have NO graded
--     (COMPLETE/PARTIAL) run. Those days were never verified; the Thursday weekly
--     job loads the finished week again. Verified weeks are never touched.
--   * v_r365_completeness_llm again reads graded runs only (migration 54
--     semantics), so a week the weekly job has not loaded is absent, never
--     PROVISIONAL. The trailing data_through / week_status columns stay: dropping a
--     view column would mean dropping and recreating the dependent views and
--     grants, and code before migration 72 ignores them.
--   * The widened CHECK constraints stay: historical daily run rows remain as
--     provenance (r365_store_daily of graded weeks may reference them), and code
--     before migration 72 never writes those values.
-- Take a pg_dump of r365_* first (see docs/R365_DAILY_SYNC.md, Rollback).

BEGIN;
SET LOCAL lock_timeout = '5s';

DELETE FROM r365_store_daily d
 WHERE NOT EXISTS (SELECT 1 FROM r365_ingest_run r
                    WHERE r.requested_week_start = d.week_start
                      AND r.status IN ('COMPLETE', 'PARTIAL'));

CREATE OR REPLACE VIEW v_r365_completeness_llm AS
WITH latest AS (
    SELECT DISTINCT ON (requested_week_start)
           requested_week_start, requested_week_end, status, source_complete,
           reconciliation_ok, expected_store_count, mapped_observed_count,
           stores_with_full_week, missing_store_days, completed_at
      FROM r365_ingest_run
     WHERE status IN ('COMPLETE', 'PARTIAL')
     ORDER BY requested_week_start, id DESC
), last_attempt AS (
    SELECT DISTINCT ON (requested_week_start)
           requested_week_start, status
      FROM r365_ingest_run
     WHERE status <> 'RUNNING' AND trigger <> 'daily'
     ORDER BY requested_week_start, id DESC
), day_flags AS (
    SELECT d.week_start,
           count(*) FILTER (WHERE d.day_status = 'CLOSED')      AS closed_store_days,
           count(*) FILTER (WHERE d.day_status = 'PRE_OPENING') AS pre_opening_store_days,
           max(d.business_date)                                 AS data_through
      FROM r365_store_daily d
      JOIN r365_store_mapping m ON m.r365_store_id = d.r365_store_id
     WHERE m.status = 'VERIFIED' AND m.active
     GROUP BY d.week_start
)
SELECT l.requested_week_start                         AS week_start,
       l.requested_week_end                           AS week_end,
       p.fiscal_year, p.period_number, p.period_label,
       l.status                                       AS week_status,
       l.source_complete,
       l.reconciliation_ok,
       l.expected_store_count,
       l.mapped_observed_count                        AS observed_store_count,
       l.stores_with_full_week,
       l.missing_store_days,
       COALESCE(f.closed_store_days, 0)               AS closed_store_days,
       COALESCE(f.pre_opening_store_days, 0)          AS pre_opening_store_days,
       (a.status = 'FAILED')                          AS latest_refresh_failed,
       l.completed_at                                 AS loaded_at,
       f.data_through
  FROM latest l
  LEFT JOIN last_attempt a ON a.requested_week_start = l.requested_week_start
  LEFT JOIN day_flags f    ON f.week_start = l.requested_week_start
  LEFT JOIN ayg_business_periods p
         ON l.requested_week_start BETWEEN p.start_date AND p.end_date;

COMMIT;
