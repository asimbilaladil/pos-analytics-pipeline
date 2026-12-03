-- 72_r365_daily_provisional.sql
-- Daily PROVISIONAL R365 sales & labour, alongside the unchanged weekly load.
--
-- What this adds (additive only; no data is rewritten):
--   * r365_ingest_run.status may be 'PROVISIONAL' and trigger may be 'daily'.
--     A daily run loads DAILY rows of a week the weekly job has not graded yet
--     (the in-progress week, or the week that closed last night before the
--     Thursday 20:00 weekly run). It never writes the official weekly row and
--     never grades a week: COMPLETE / PARTIAL still come ONLY from the weekly,
--     manual or backfill path and its daily-vs-weekly reconciliation.
--   * v_r365_completeness_llm: a graded run (COMPLETE / PARTIAL) always wins
--     over a PROVISIONAL one for the same week, whatever their ids, so a daily
--     load can never stand in for -- or demote -- a graded week. A week with
--     only daily runs reports week_status = 'PROVISIONAL'. New trailing column
--     data_through = newest business date loaded for the week.
--   * v_r365_store_daily_llm: new trailing column week_status, so every daily
--     row says whether its week is COMPLETE (verified), PARTIAL or PROVISIONAL.
--
-- Columns are only APPENDED (CREATE OR REPLACE VIEW rule), so dependent views
-- (v_r365_store_weekly_llm -> v_r365_store_period_llm) and the laynes_ro
-- grants from migration 55 are unaffected. Run as the table owner.
-- Rollback: migrations/72_r365_daily_provisional_rollback.sql (see the PR).

BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE r365_ingest_run DROP CONSTRAINT r365_ingest_run_status_check;
ALTER TABLE r365_ingest_run ADD CONSTRAINT r365_ingest_run_status_check
    CHECK (status IN ('RUNNING', 'COMPLETE', 'PARTIAL', 'PROVISIONAL', 'FAILED'));
ALTER TABLE r365_ingest_run DROP CONSTRAINT r365_ingest_run_trigger_check;
ALTER TABLE r365_ingest_run ADD CONSTRAINT r365_ingest_run_trigger_check
    CHECK (trigger IN ('scheduled', 'backfill', 'manual', 'daily'));
-- A daily run is provisional or failed, never a grade.
ALTER TABLE r365_ingest_run ADD CONSTRAINT r365_ingest_run_daily_never_grades
    CHECK (trigger <> 'daily' OR status IN ('RUNNING', 'PROVISIONAL', 'FAILED'));
ALTER TABLE r365_ingest_run ADD CONSTRAINT r365_ingest_run_provisional_is_daily
    CHECK (status <> 'PROVISIONAL' OR trigger = 'daily');

CREATE OR REPLACE VIEW v_r365_completeness_llm AS
WITH latest AS (
    -- Graded runs first (status = 'PROVISIONAL' sorts false < true), then newest.
    SELECT DISTINCT ON (requested_week_start)
           requested_week_start, requested_week_end, status, source_complete,
           reconciliation_ok, expected_store_count, mapped_observed_count,
           stores_with_full_week, missing_store_days, completed_at
      FROM r365_ingest_run
     WHERE status IN ('COMPLETE', 'PARTIAL', 'PROVISIONAL')
     ORDER BY requested_week_start, (status = 'PROVISIONAL'), id DESC
), last_attempt AS (
    SELECT DISTINCT ON (requested_week_start)
           requested_week_start, status
      FROM r365_ingest_run
     WHERE status <> 'RUNNING'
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

COMMENT ON VIEW v_r365_completeness_llm IS
  'One row per loaded R365 week (Thursday->Wednesday, America/Chicago). '
  'week_status COMPLETE = every expected mapped store present for all 7 days, '
  'source flagged complete, and daily sums reconcile to the official weekly '
  'row (VERIFIED). PARTIAL = a completed week where any of those failed. '
  'PROVISIONAL = days loaded by the daily sync from a week the weekly job has '
  'not graded yet: figures may still change, no official weekly row exists, '
  'never call them final or verified. data_through = newest loaded business '
  'date. A week absent from this view is NOT loaded -- never zero. '
  'latest_refresh_failed = a later re-fetch failed and the loaded data is from '
  'the last successful run.';

CREATE OR REPLACE VIEW v_r365_store_daily_llm AS
SELECT d.establishment_id,
       e.name                                                   AS store_name,
       d.business_date,
       d.week_start,
       p.fiscal_year, p.period_number, p.period_label,
       d.day_status,
       -- SALES
       d.net_sales, d.gross_sales, d.guest_count, d.check_count,
       CASE WHEN d.check_count > 0 THEN d.net_sales / d.check_count END AS avg_check,
       CASE WHEN d.guest_count > 0 THEN d.net_sales / d.guest_count END AS avg_per_guest,
       -- LABOUR
       d.labor_hours, d.labor_cost,
       CASE WHEN d.net_sales <> 0 THEN d.labor_cost / d.net_sales * 100 END AS labor_pct,
       CASE WHEN d.labor_hours > 0 THEN d.net_sales / d.labor_hours END   AS sales_per_labor_hour,
       -- CASH
       d.total_deposit, d.expected_cash, d.paid_in, d.paid_out, d.over_short,
       -- DISCOUNTS
       d.discounts, d.comps, d.coupons, d.total_discounts,
       CASE WHEN d.net_sales <> 0 THEN d.total_discounts / d.net_sales * 100 END AS discount_pct,
       -- GIFT CARDS / TIPS / VOIDS
       d.gift_cards_redeemed, d.gift_cards_sold,
       d.tips_declared, d.credit_card_tips,
       d.void_count, d.void_amount,
       -- FORECAST: 0 is the source's no-forecast placeholder -> NULL here
       CASE WHEN d.forecasted_sales > 0 THEN d.forecasted_sales END        AS forecasted_sales,
       CASE WHEN d.forecasted_sales > 0 THEN d.net_sales END               AS forecast_sales_base,
       CASE WHEN d.forecasted_sales > 0 THEN d.sales_vs_forecast_amount END AS sales_vs_forecast_amount,
       CASE WHEN d.forecasted_sales > 0
            THEN d.sales_vs_forecast_amount / d.forecasted_sales * 100 END AS sales_vs_forecast_pct,
       -- TRUST (migration 72): the week's grade; PROVISIONAL = not yet verified
       c.week_status
  FROM r365_store_daily d
  JOIN r365_store_mapping m ON m.r365_store_id = d.r365_store_id
  JOIN establishments e     ON e.id = d.establishment_id
  LEFT JOIN ayg_business_periods p
         ON d.business_date BETWEEN p.start_date AND p.end_date
  LEFT JOIN v_r365_completeness_llm c ON c.week_start = d.week_start
 WHERE m.status = 'VERIFIED' AND m.active;

COMMENT ON VIEW v_r365_store_daily_llm IS
  'R365 daily store metrics. Grain establishment_id + business_date (America/'
  'Chicago). Percentages are POINTS (20.5 = 20.5%). NULL ratio = undefined '
  '(zero denominator) or no forecast. A missing row is NOT zero. day_status '
  'CLOSED/PRE_OPENING rows are genuine source rows with zero trading. Finest '
  'R365 grain is daily: no hours, items or employees exist. week_status: '
  'COMPLETE = verified week; PARTIAL = completed week with gaps or failed '
  'reconciliation; PROVISIONAL = loaded by the daily sync before the week was '
  'graded, may still change -- label such figures provisional.';
COMMENT ON COLUMN v_r365_store_daily_llm.labor_pct IS
  'labor_cost / net_sales x 100, recomputed from source numerators (the '
  'source''s own daily laborPct is rounded to whole percent). NULL when '
  'net_sales = 0.';
COMMENT ON COLUMN v_r365_store_daily_llm.forecasted_sales IS
  'NULL when no forecast was entered (source placeholder 0). Such a day is '
  'neither a forecast hit nor a miss.';
COMMENT ON COLUMN v_r365_store_daily_llm.forecast_sales_base IS
  'net_sales on forecast-covered days only, else NULL. Roll up forecast '
  'variance as SUM(forecast_sales_base) - SUM(forecasted_sales).';

COMMIT;
