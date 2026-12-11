-- 73_hme_store_level_validation.sql
-- HME store-level validation results and an audit of every extraction attempt.
--
-- 2026-12-04 and 2026-12-05 were lost for all 11 stores because ONE store's
-- goal report (Shepherd, HME 115) counted a few more cars than its Performance
-- Analysis report, and the extractor refused the whole day. hme_querydata 1.9.0
-- now quarantines only that store's goal observation; this migration lets the
-- pipeline record that precisely, and lets recovery jobs count their attempts.
--
--   1. hme_store_ingest_result.reason_code gains
--        GOAL_UNVERIFIED  the store's PA / Trend / Outliers figures loaded and
--                         passed their own checks, but its goal observation
--                         failed validation (quarantined; never folded into
--                         goal history). status is always PARTIAL.
--        VERIFIED_KEPT    this run's figures for the store did NOT verify, and
--                         the store-day already held VERIFIED figures, so the
--                         run did not overwrite them. status is SKIPPED.
--   2. v_hme_store_day_trust_llm.trust_status gains a third value, PARTIAL:
--        the row actually loaded is a GOAL_UNVERIFIED store-day. Its figures are
--        NOT final; AI Chat and MCP still serve only 'VERIFIED' (every consumer
--        that only knows VERIFIED keeps failing closed). Same columns, same
--        order; every existing row keeps exactly the trust_status it had,
--        because no existing result carries GOAL_UNVERIFIED.
--   3. hme_extract_attempt: one row per extractor invocation (daily, retry,
--        gap sweep, backfill), with its outcome, whether it is recoverable, and
--        whether a password was submitted and failed -- the login guard reads
--        it so automation can never approach HME's 5-failed-login lockout.
--
-- Additive: one CHECK widened, one CHECK added, one new table, two views
-- replaced with identical columns (v_hme_store_status_llm ignores VERIFIED_KEPT
-- audit rows when choosing a store's latest result). No existing row is changed. Rollback: 73_hme_store_level_validation_rollback.sql.

BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE hme_store_ingest_result DROP CONSTRAINT IF EXISTS hme_store_ingest_result_reason_ck;
ALTER TABLE hme_store_ingest_result ADD CONSTRAINT hme_store_ingest_result_reason_ck
    CHECK (reason_code IN ('OK', 'FACT_SET_MISSING', 'RECONCILIATION_MISMATCH',
                           'UNMAPPED', 'NO_ACCESS', 'NO_DATA', 'INGEST_ERROR',
                           'GOAL_UNVERIFIED', 'VERIFIED_KEPT'));
ALTER TABLE hme_store_ingest_result DROP CONSTRAINT IF EXISTS hme_store_ingest_result_goal_ck;
ALTER TABLE hme_store_ingest_result ADD CONSTRAINT hme_store_ingest_result_goal_ck
    CHECK ((reason_code <> 'GOAL_UNVERIFIED' OR status = 'PARTIAL')
       AND (reason_code <> 'VERIFIED_KEPT' OR status = 'SKIPPED'));

CREATE TABLE IF NOT EXISTS hme_extract_attempt (
    attempt_id      bigserial   PRIMARY KEY,
    business_date   date        NOT NULL,
    trigger         text        NOT NULL,
    store_scope     text[],
    attempt         integer     NOT NULL DEFAULT 1,
    started_at      timestamptz NOT NULL,
    finished_at     timestamptz NOT NULL DEFAULT now(),
    extractor_rc    integer,
    outcome         text        NOT NULL,
    recoverable     boolean     NOT NULL,
    login_failed    boolean     NOT NULL DEFAULT false,
    run_id          bigint      REFERENCES hme_ingest_run(run_id),
    dry_run         boolean     NOT NULL DEFAULT false,
    detail          jsonb,
    CONSTRAINT hme_extract_attempt_trigger_ck
        CHECK (trigger IN ('daily', 'retry', 'sweep', 'backfill', 'manual')),
    CONSTRAINT hme_extract_attempt_outcome_ck
        CHECK (outcome IN ('LOADED', 'NOT_FRESH', 'LOGIN_REJECTED', 'LOGIN_UNAVAILABLE',
                           'EXTRACT_ERROR', 'LOAD_ABORTED', 'DATE_MISMATCH',
                           'SKIPPED_LOGIN_GUARD', 'ESCALATED')),
    CONSTRAINT hme_extract_attempt_scope_ck
        CHECK (store_scope IS NULL OR cardinality(store_scope) >= 1)
);
CREATE INDEX IF NOT EXISTS hme_extract_attempt_date_idx
    ON hme_extract_attempt (business_date, attempt_id DESC);
CREATE INDEX IF NOT EXISTS hme_extract_attempt_login_idx
    ON hme_extract_attempt (finished_at DESC) WHERE login_failed;

COMMENT ON TABLE hme_extract_attempt IS
  'One row per HME extractor invocation (daily / retry / sweep / backfill / manual) with its '
  'outcome, recoverability and whether a submitted login failed. Audit only: never read by '
  'AI Chat. The login guard and the recovery attempt limits are computed from it.';

CREATE OR REPLACE VIEW v_hme_store_day_trust_llm AS
SELECT m.revel_establishment_id                         AS establishment_id,
       m.revel_store_name                               AS store_name,
       d.business_date,
       CASE
         WHEN x.status IS NOT NULL THEN
           CASE WHEN x.status = 'SUCCESS' THEN 'VERIFIED'
                WHEN x.status = 'PARTIAL' AND x.reason_code = 'GOAL_UNVERIFIED' THEN 'PARTIAL'
                ELSE 'UNVERIFIED' END
         WHEN r.run_id IS NOT NULL
              AND r.status IN ('succeeded', 'partial')
              AND r.reconciliation_ok IS TRUE THEN 'VERIFIED'
         ELSE 'UNVERIFIED'
       END                                              AS trust_status,
       CASE WHEN x.status IS NOT NULL THEN 'STORE_RESULT'
            WHEN r.run_id IS NOT NULL THEN 'NETWORK_RUN'
            ELSE 'NONE' END                             AS grade_source,
       x.status                                         AS store_result_status,
       x.reason_code                                    AS store_result_reason,
       COALESCE(x.detail ->> 'store_check_failed' = 'true', false)
                                                        AS store_check_failed,
       CASE WHEN jsonb_typeof(x.detail -> 'day_checks_failed') = 'array'
            THEN jsonb_array_length(x.detail -> 'day_checks_failed') > 0
            ELSE false END                              AS day_check_failed,
       (r.store_scope IS NOT NULL)                      AS loaded_by_store_scoped_run
  FROM hme_store_daily d
  JOIN hme_store_mapping m ON m.hme_store_number = d.hme_store_number
  LEFT JOIN hme_ingest_run r ON r.run_id = d.run_id
  LEFT JOIN hme_store_ingest_result x
         ON x.run_id = d.run_id
        AND x.revel_establishment_id = m.revel_establishment_id
 WHERE m.mapping_status = 'VERIFIED' AND m.active;

COMMENT ON VIEW v_hme_store_day_trust_llm IS
  'Per-store-day HME trust grade of the row actually loaded: VERIFIED (served), PARTIAL '
  '(figures loaded, but this store''s goal observation failed validation -- not final, not '
  'served), UNVERIFIED (did not reconcile). From the per-store result of the run that wrote '
  'the row (or, for rows that predate per-store results, that network run''s '
  'reconciliation). No HME identifiers.';

-- v_hme_store_status_llm: a VERIFIED_KEPT row only records that a run did NOT
-- overwrite verified figures; it is never the store's "latest result".
CREATE OR REPLACE VIEW v_hme_store_status_llm AS
WITH latest_row AS (
    SELECT m.revel_establishment_id AS establishment_id, max(d.business_date) AS latest_business_date
      FROM hme_store_daily d
      JOIN hme_store_mapping m ON m.hme_store_number = d.hme_store_number
     WHERE m.mapping_status = 'VERIFIED' AND m.active
     GROUP BY 1
), latest_result AS (
    SELECT DISTINCT ON (r.revel_establishment_id)
           r.revel_establishment_id AS establishment_id, r.business_date,
           r.status, r.reason_code, r.recorded_at
      FROM hme_store_ingest_result r
     WHERE r.revel_establishment_id IS NOT NULL
       AND r.reason_code <> 'VERIFIED_KEPT'
     ORDER BY r.revel_establishment_id, r.business_date DESC, r.run_id DESC
), latest_success AS (
    SELECT r.revel_establishment_id AS establishment_id, max(r.business_date) AS d
      FROM hme_store_ingest_result r
     WHERE r.status IN ('SUCCESS', 'PARTIAL')
     GROUP BY 1
)
SELECT e.id   AS establishment_id,
       e.name AS store_name,
       CASE WHEN m.revel_establishment_id IS NULL THEN 'UNMAPPED' ELSE 'VERIFIED' END
              AS hme_mapping_status,
       lr.latest_business_date,
       lres.business_date AS latest_result_date,
       lres.status        AS latest_result_status,
       lres.reason_code   AS latest_result_reason,
       ls.d               AS latest_graded_success_date
  FROM establishments e
  LEFT JOIN hme_store_mapping m
         ON m.revel_establishment_id = e.id AND m.mapping_status = 'VERIFIED' AND m.active
  LEFT JOIN latest_row lr     ON lr.establishment_id = e.id
  LEFT JOIN latest_result lres ON lres.establishment_id = e.id
  LEFT JOIN latest_success ls ON ls.establishment_id = e.id;


DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'laynes_monitor') THEN
        GRANT SELECT ON hme_extract_attempt TO laynes_monitor;
    END IF;
END $$;

COMMIT;
