-- Read-only view of the Revel completeness sweep for the data monitor (PR #52 axis 2).
--
-- The monitor role (laynes_monitor) gets SELECT on this VIEW only -- never on
-- revel_completeness_sweeps itself. The view exposes statuses, counts and
-- timestamps; it does NOT expose the repaired/pending/unresolved id arrays,
-- the details JSON (events, reasons), or any order/payment/customer data.
-- The view runs with its owner's rights (the table owner, laynes_user), so no
-- table-level privilege is granted to anyone.
--
-- Additive only: no table, column, row, existing grant or watermark is touched.
-- Repeatable: CREATE OR REPLACE VIEW + an idempotent GRANT.
-- Requires migration 66 (revel_completeness_sweeps).
-- Rollback: DROP VIEW v_monitor_revel_completeness;   (the monitor check then
--           reports completeness as NOT VERIFIED / unavailable; nothing else changes)

CREATE OR REPLACE VIEW v_monitor_revel_completeness AS
SELECT s.id                                         AS sweep_id,
       s.run_id,
       s.establishment_id,
       s.window_start,
       s.window_end,
       s.status,
       s.started_at,
       s.finished_at,
       s.updated_at,
       s.attempts,
       s.source_orders,
       s.local_orders,
       s.source_payments,
       s.local_payments,
       s.orders_missing,
       s.orders_stale,
       s.payments_missing,
       s.payments_stale,
       cardinality(s.repaired_order_ids)            AS orders_repaired,
       cardinality(s.repaired_payment_ids)          AS payments_repaired,
       cardinality(s.pending_dependent_order_ids)   AS pending_dependents,
       cardinality(s.unresolved_payment_ids)        AS unresolved_payments,
       COALESCE(s.local_orders_not_in_source, 0)
         + COALESCE(s.local_payments_not_in_source, 0) AS local_only_rows,
       (s.status = 'VERIFIED' AND s.details ? 'verification') AS has_verification_evidence,
       left(s.error, 300)                           AS error
FROM revel_completeness_sweeps s
WHERE s.target = 'shadow_v2';

COMMENT ON VIEW v_monitor_revel_completeness IS
  'Data monitor: Revel completeness sweep status/counts only (no ids, no details JSON). PR #52 axis 2.';

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'laynes_monitor') THEN
    GRANT SELECT ON v_monitor_revel_completeness TO laynes_monitor;
  END IF;
END
$$;
