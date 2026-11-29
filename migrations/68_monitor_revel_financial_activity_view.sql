-- Read-only view of Revel financial ACTIVITY for the data monitor's historical
-- reconciliation rechecks (monitoring/checks/revel.py, "historical_recheck").
--
-- Why: the monitor re-evaluates only the last `lookback_days` closed business days
-- (plus days with an open incident). A payment, refund, void or ticket change
-- recorded LATER can change an OLDER day's reconciliation -- 2026-11-25 refunds at
-- Shepherd against tickets from 11-04..11-22 made 11-09/11-18/11-19 fail with no
-- incident. This view lets the monitor discover exactly which older store-days
-- recent source activity touched, from data already synced (no Revel API calls).
--
-- One row per payment / order with its business dates and timestamps ONLY:
--   activity_type          PAYMENT | REFUND (amount < 0) | PAYMENT_DELETED | ORDER_CHANGE
--   order_business_date    Chicago date of the order's created_date (v_orders_classified rule)
--   payment_business_date  Chicago date of the payment's created_date (v_payments_daily_v2
--                          rule); NULL for ORDER_CHANGE rows
--   created_at, updated_at source timestamps (the monitor filters on these; both indexed)
--   ingested_at            when OUR sync last wrote the row (a payment updated in Revel
--                          before a recheck but synced after it is still re-selected)
-- It does NOT expose order/payment/customer ids, amounts, tenders, users or any
-- other payment detail. The view runs with its owner's rights (laynes_user, the
-- table owner); the monitor role gets SELECT on the VIEW only -- never on
-- payments_v2 or orders_v2 columns it does not already read.
--
-- Additive only: no table, column, row, existing grant or watermark is touched.
-- Repeatable: CREATE OR REPLACE VIEW + an idempotent GRANT.
-- Rollback: DROP VIEW v_monitor_revel_financial_activity;  (the historical recheck
--           then reports "selection unavailable"; regular checks are unaffected)

CREATE OR REPLACE VIEW v_monitor_revel_financial_activity AS
SELECT p.establishment_id,
       CASE WHEN p.deleted IS TRUE THEN 'PAYMENT_DELETED'
            WHEN p.amount < 0      THEN 'REFUND'
            ELSE 'PAYMENT' END                                   AS activity_type,
       (o.created_date AT TIME ZONE 'America/Chicago')::date     AS order_business_date,
       (p.created_date AT TIME ZONE 'America/Chicago')::date     AS payment_business_date,
       p.created_date                                            AS created_at,
       p.updated_date                                            AS updated_at,
       p.ingested_at                                             AS ingested_at
FROM payments_v2 p
JOIN orders_v2 o ON o.id = p.order_id
UNION ALL
SELECT o.establishment_id,
       'ORDER_CHANGE'                                            AS activity_type,
       (o.created_date AT TIME ZONE 'America/Chicago')::date     AS order_business_date,
       NULL::date                                                AS payment_business_date,
       o.created_date                                            AS created_at,
       o.updated_date                                            AS updated_at,
       o.ingested_at                                             AS ingested_at
FROM orders_v2 o;

COMMENT ON VIEW v_monitor_revel_financial_activity IS
  'Data monitor: Revel payment/order activity dates only (no ids, amounts or payment detail) for historical reconciliation rechecks.';

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'laynes_monitor') THEN
    GRANT SELECT ON v_monitor_revel_financial_activity TO laynes_monitor;
  END IF;
END
$$;
