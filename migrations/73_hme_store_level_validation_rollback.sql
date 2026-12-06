-- 73_hme_store_level_validation_rollback.sql
-- Undo migration 73 AFTER the code is rolled back (hme_load < 1.8.0 never writes
-- the new reason codes or attempt rows). Run as the table owner, after a
-- pg_dump -t 'hme_*' (see docs/HME_RECOVERY.md, Rollback).
--
--   * Store results written with the new reason codes are re-expressed in the
--     old vocabulary BEFORE the CHECK is narrowed, so nothing is deleted:
--       PARTIAL / GOAL_UNVERIFIED -> PARTIAL / FACT_SET_MISSING (detail kept;
--         the old view grades it UNVERIFIED, exactly as an old loader would
--         have graded a store without a goal row);
--       SKIPPED / VERIFIED_KEPT   -> SKIPPED / UNMAPPED is NOT acceptable
--         (it would claim the store is unmapped), so those audit rows are
--         re-labelled INGEST_ERROR with status FAILED in a row of a run that
--         did not write the store -- the trust view only grades the run that
--         WROTE a row, so served trust is unchanged.
--   * v_hme_store_day_trust_llm returns to the binary VERIFIED / UNVERIFIED
--     definition of migration 65.
--   * hme_extract_attempt is kept (audit history); drop it by hand only if
--     you are sure it is no longer wanted.

BEGIN;
SET LOCAL lock_timeout = '5s';

UPDATE hme_store_ingest_result
   SET reason_code = 'FACT_SET_MISSING',
       detail = COALESCE(detail, '{}'::jsonb) || '{"rolled_back_from": "GOAL_UNVERIFIED"}'
 WHERE reason_code = 'GOAL_UNVERIFIED';
UPDATE hme_store_ingest_result
   SET status = 'FAILED', reason_code = 'INGEST_ERROR',
       detail = COALESCE(detail, '{}'::jsonb) || '{"rolled_back_from": "VERIFIED_KEPT"}'
 WHERE reason_code = 'VERIFIED_KEPT';

ALTER TABLE hme_store_ingest_result DROP CONSTRAINT IF EXISTS hme_store_ingest_result_goal_ck;
ALTER TABLE hme_store_ingest_result DROP CONSTRAINT IF EXISTS hme_store_ingest_result_reason_ck;
ALTER TABLE hme_store_ingest_result ADD CONSTRAINT hme_store_ingest_result_reason_ck
    CHECK (reason_code IN ('OK', 'FACT_SET_MISSING', 'RECONCILIATION_MISMATCH',
                           'UNMAPPED', 'NO_ACCESS', 'NO_DATA', 'INGEST_ERROR'));

CREATE OR REPLACE VIEW v_hme_store_day_trust_llm AS
SELECT m.revel_establishment_id                         AS establishment_id,
       m.revel_store_name                               AS store_name,
       d.business_date,
       CASE
         WHEN x.status IS NOT NULL THEN
           CASE WHEN x.status = 'SUCCESS' THEN 'VERIFIED' ELSE 'UNVERIFIED' END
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


COMMIT;
