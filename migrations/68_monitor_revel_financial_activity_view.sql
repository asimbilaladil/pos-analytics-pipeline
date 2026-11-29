-- Revel financial CHANGE JOURNAL for the data monitor's historical reconciliation
-- rechecks (monitoring/checks/revel.py, "historical_recheck").
--
-- Why: the monitor judges only the last `lookback_days` closed business days (plus
-- days with an open incident). A payment, refund, void, ticket change or line-item
-- change that reaches our database LATER can change an OLDER day's reconciliation
-- (2026-11-25: refunds at Shepherd against tickets from 11-04..11-22 made
-- 11-09/11-18/11-19 fail with no incident). Revel's own created/updated timestamps
-- cannot find all of them (a record can arrive late with old timestamps), and our
-- `ingested_at` cannot either: every upsert rewrites it (`ingested_at = NOW()` in an
-- unconditional ON CONFLICT DO UPDATE), so it also marks thousands of UNCHANGED rows
-- a day. This migration records MEANINGFUL changes only.
--
-- What it adds (all additive; no column is added to, and no row is rewritten in,
-- orders_v2 / payments_v2 / order_items_v2):
--   revel_financial_change_marks   one row per (store, activity type, order business
--       date, payment business date): first/last change time and a change count.
--       Bounded by the number of distinct store x date pairs (a few thousand a year),
--       not by the number of records.
--   revel_financial_change_mark_errors   a failed mark (SQLSTATE only, no message).
--   statement-level AFTER INSERT / UPDATE / DELETE triggers on the three tables. An
--       INSERT or DELETE always marks. An UPDATE marks only when a column the
--       reconciliation verdict reads actually changed (IS DISTINCT FROM between the
--       old and new row); an unchanged row rewritten by the sync marks nothing.
--       A re-dated record marks BOTH its old and its new business date.
--         orders_v2      establishment_id, created_date, final_total, subtotal, tax,
--                        gratuity, discount_total_amount, service_charge, surcharge,
--                        deleted, closed, is_unpaid, remaining_due, exchanged
--         payments_v2    establishment_id, order_id, created_date, amount, tip,
--                        gratuity, deleted, refunded, payment_type
--         order_items_v2 order_id, deleted, is_voided   (item counts decide REAL/COMP)
--       Every writer is covered (daily sync, completeness repairs, catch-ups,
--       backfills, manual fixes) because the database records it, not the writer.
--       A mark failure never fails the writer: it is caught, recorded in the errors
--       table, and the monitor fails CLOSED on it.
--   v_monitor_revel_financial_activity   the marks (store, type, two business dates,
--       first/last change time, count) -- no ids, amounts, tenders or users.
--   v_monitor_revel_change_tracking      triggers installed + recent mark failures.
--   SELECT on the two views only for laynes_monitor (no grant on any table).
--
-- Business dates use the same rule as v_orders_classified / v_payments_daily_v2:
-- the America/Chicago date of the record's created_date.
--
-- Deploy outside the Revel sync window: CREATE TRIGGER briefly takes a SHARE ROW
-- EXCLUSIVE lock on each table (lock_timeout below makes it fail fast instead of
-- queueing behind a running sync). Repeatable.
--
-- Rollback (in this order):
--   DROP TRIGGER IF EXISTS trg_revel_fin_mark_ins ON orders_v2;   (and _upd/_del, and
--     the same three on payments_v2 and order_items_v2)
--   DROP VIEW IF EXISTS v_monitor_revel_change_tracking, v_monitor_revel_financial_activity;
--   DROP FUNCTION IF EXISTS revel_fin_mark_orders(), revel_fin_mark_payments(),
--     revel_fin_mark_items(), revel_fin_mark_apply(text, jsonb);
--   DROP TABLE IF EXISTS revel_financial_change_mark_errors, revel_financial_change_marks;
-- (the monitor then reports "selection unavailable"; regular checks are unaffected)

SET lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS revel_financial_change_marks (
    establishment_id       integer     NOT NULL,
    activity_type          text        NOT NULL CHECK (activity_type IN
                               ('PAYMENT', 'REFUND', 'PAYMENT_DELETED', 'ORDER_CHANGE', 'ITEM_CHANGE')),
    order_business_date    date,
    payment_business_date  date,
    first_changed_at       timestamptz NOT NULL DEFAULT now(),
    last_changed_at        timestamptz NOT NULL DEFAULT now(),
    change_count           bigint      NOT NULL DEFAULT 0,
    CONSTRAINT revel_financial_change_marks_key UNIQUE NULLS NOT DISTINCT
        (establishment_id, activity_type, order_business_date, payment_business_date)
);
CREATE INDEX IF NOT EXISTS ix_rfcm_order_date ON revel_financial_change_marks (order_business_date);
CREATE INDEX IF NOT EXISTS ix_rfcm_payment_date ON revel_financial_change_marks (payment_business_date);
COMMENT ON TABLE revel_financial_change_marks IS
  'Meaningful Revel order/payment/item changes per store and business-date pair (written by triggers; read by the data monitor through v_monitor_revel_financial_activity).';

CREATE TABLE IF NOT EXISTS revel_financial_change_mark_errors (
    id           bigserial   PRIMARY KEY,
    occurred_at  timestamptz NOT NULL DEFAULT now(),
    table_name   text        NOT NULL,
    sqlstate     text
);

-- Record a failed mark without ever failing the writer.
CREATE OR REPLACE FUNCTION revel_fin_mark_error(src text, state text) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
  BEGIN
    INSERT INTO revel_financial_change_mark_errors (table_name, sqlstate) VALUES (src, state);
  EXCEPTION WHEN OTHERS THEN
    NULL;
  END;
  RAISE WARNING 'revel financial change mark failed for % (SQLSTATE %)', src, state;
END $$;

-- Apply one statement's marks: [{e, t, od, pd, n}], already aggregated by the caller.
-- Sorted, so concurrent writers take mark-row locks in one order (no deadlock).
CREATE OR REPLACE FUNCTION revel_fin_mark_apply(src text, marks jsonb) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
  IF marks IS NULL OR jsonb_array_length(marks) = 0 THEN
    RETURN;
  END IF;
  BEGIN
    INSERT INTO revel_financial_change_marks AS m
           (establishment_id, activity_type, order_business_date, payment_business_date,
            first_changed_at, last_changed_at, change_count)
    SELECT (x->>'e')::int, x->>'t', (x->>'od')::date, (x->>'pd')::date, now(), now(),
           sum((x->>'n')::bigint)
    FROM jsonb_array_elements(marks) x
    WHERE x->>'e' IS NOT NULL
    GROUP BY 1, 2, 3, 4
    ORDER BY 1, 2, 3 NULLS FIRST, 4 NULLS FIRST
    ON CONFLICT ON CONSTRAINT revel_financial_change_marks_key DO UPDATE
      SET last_changed_at = greatest(m.last_changed_at, EXCLUDED.last_changed_at),
          change_count    = m.change_count + EXCLUDED.change_count;
  EXCEPTION WHEN OTHERS THEN
    PERFORM revel_fin_mark_error(src, SQLSTATE);
  END;
END $$;

-- orders_v2: ORDER_CHANGE on the order's business date (old and new when re-dated).
CREATE OR REPLACE FUNCTION revel_fin_mark_orders() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE marks jsonb;
BEGIN
  BEGIN
    IF TG_OP = 'INSERT' THEN
      SELECT jsonb_agg(jsonb_build_object('e', e, 't', 'ORDER_CHANGE', 'od', od, 'pd', NULL, 'n', n)) INTO marks
      FROM (SELECT establishment_id e, (created_date AT TIME ZONE 'America/Chicago')::date od, count(*) n
            FROM new_rows GROUP BY 1, 2) s;
    ELSIF TG_OP = 'DELETE' THEN
      SELECT jsonb_agg(jsonb_build_object('e', e, 't', 'ORDER_CHANGE', 'od', od, 'pd', NULL, 'n', n)) INTO marks
      FROM (SELECT establishment_id e, (created_date AT TIME ZONE 'America/Chicago')::date od, count(*) n
            FROM old_rows GROUP BY 1, 2) s;
    ELSE
      SELECT jsonb_agg(jsonb_build_object('e', e, 't', 'ORDER_CHANGE', 'od', od, 'pd', NULL, 'n', n)) INTO marks
      FROM (SELECT e, od, count(*) n FROM (
              SELECT n.establishment_id e, (n.created_date AT TIME ZONE 'America/Chicago')::date od
              FROM new_rows n JOIN old_rows o ON o.id = n.id
              WHERE (n.establishment_id, n.created_date, n.final_total, n.subtotal, n.tax, n.gratuity,
                     n.discount_total_amount, n.service_charge, n.surcharge, n.deleted, n.closed,
                     n.is_unpaid, n.remaining_due, n.exchanged)
                    IS DISTINCT FROM
                    (o.establishment_id, o.created_date, o.final_total, o.subtotal, o.tax, o.gratuity,
                     o.discount_total_amount, o.service_charge, o.surcharge, o.deleted, o.closed,
                     o.is_unpaid, o.remaining_due, o.exchanged)
              UNION ALL
              SELECT o.establishment_id, (o.created_date AT TIME ZONE 'America/Chicago')::date
              FROM new_rows n JOIN old_rows o ON o.id = n.id
              WHERE (o.establishment_id, o.created_date) IS DISTINCT FROM (n.establishment_id, n.created_date)
            ) c GROUP BY 1, 2) s;
    END IF;
  EXCEPTION WHEN OTHERS THEN
    PERFORM revel_fin_mark_error(TG_TABLE_NAME, SQLSTATE);
    RETURN NULL;
  END;
  PERFORM revel_fin_mark_apply(TG_TABLE_NAME, marks);
  RETURN NULL;
END $$;

-- payments_v2: PAYMENT / REFUND (amount < 0) / PAYMENT_DELETED, keyed by the order's
-- business date (NULL if the order is not stored yet; its INSERT marks it later)
-- and the payment's business date.
CREATE OR REPLACE FUNCTION revel_fin_mark_payments() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE marks jsonb;
BEGIN
  BEGIN
    IF TG_OP = 'INSERT' THEN
      SELECT jsonb_agg(jsonb_build_object('e', e, 't', t, 'od', od, 'pd', pd, 'n', n)) INTO marks
      FROM (SELECT p.establishment_id e,
                   CASE WHEN p.deleted IS TRUE THEN 'PAYMENT_DELETED' WHEN p.amount < 0 THEN 'REFUND'
                        ELSE 'PAYMENT' END t,
                   (o.created_date AT TIME ZONE 'America/Chicago')::date od,
                   (p.created_date AT TIME ZONE 'America/Chicago')::date pd, count(*) n
            FROM new_rows p LEFT JOIN orders_v2 o ON o.id = p.order_id GROUP BY 1, 2, 3, 4) s;
    ELSIF TG_OP = 'DELETE' THEN
      SELECT jsonb_agg(jsonb_build_object('e', e, 't', t, 'od', od, 'pd', pd, 'n', n)) INTO marks
      FROM (SELECT p.establishment_id e,
                   CASE WHEN p.deleted IS TRUE THEN 'PAYMENT_DELETED' WHEN p.amount < 0 THEN 'REFUND'
                        ELSE 'PAYMENT' END t,
                   (o.created_date AT TIME ZONE 'America/Chicago')::date od,
                   (p.created_date AT TIME ZONE 'America/Chicago')::date pd, count(*) n
            FROM old_rows p LEFT JOIN orders_v2 o ON o.id = p.order_id GROUP BY 1, 2, 3, 4) s;
    ELSE
      SELECT jsonb_agg(jsonb_build_object('e', e, 't', t, 'od', od, 'pd', pd, 'n', n)) INTO marks
      FROM (SELECT e, t, od, pd, count(*) n FROM (
              SELECT v.establishment_id e,
                     CASE WHEN v.deleted IS TRUE THEN 'PAYMENT_DELETED' WHEN v.amount < 0 THEN 'REFUND'
                          ELSE 'PAYMENT' END t,
                     (ord.created_date AT TIME ZONE 'America/Chicago')::date od,
                     (v.created_date AT TIME ZONE 'America/Chicago')::date pd
              FROM (SELECT n.establishment_id, n.order_id, n.created_date, n.amount, n.deleted
                    FROM new_rows n JOIN old_rows o ON o.id = n.id
                    WHERE (n.establishment_id, n.order_id, n.created_date, n.amount, n.tip, n.gratuity,
                           n.deleted, n.refunded, n.payment_type)
                          IS DISTINCT FROM
                          (o.establishment_id, o.order_id, o.created_date, o.amount, o.tip, o.gratuity,
                           o.deleted, o.refunded, o.payment_type)
                    UNION ALL
                    SELECT o.establishment_id, o.order_id, o.created_date, o.amount, o.deleted
                    FROM new_rows n JOIN old_rows o ON o.id = n.id
                    WHERE (o.establishment_id, o.order_id, o.created_date)
                          IS DISTINCT FROM (n.establishment_id, n.order_id, n.created_date)) v
              LEFT JOIN orders_v2 ord ON ord.id = v.order_id
            ) c GROUP BY 1, 2, 3, 4) s;
    END IF;
  EXCEPTION WHEN OTHERS THEN
    PERFORM revel_fin_mark_error(TG_TABLE_NAME, SQLSTATE);
    RETURN NULL;
  END;
  PERFORM revel_fin_mark_apply(TG_TABLE_NAME, marks);
  RETURN NULL;
END $$;

-- order_items_v2: ITEM_CHANGE on the parent order's business date (an item that
-- arrives before its order is skipped; the order's own INSERT marks that date).
CREATE OR REPLACE FUNCTION revel_fin_mark_items() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE marks jsonb;
BEGIN
  BEGIN
    IF TG_OP = 'INSERT' THEN
      SELECT jsonb_agg(jsonb_build_object('e', e, 't', 'ITEM_CHANGE', 'od', od, 'pd', NULL, 'n', n)) INTO marks
      FROM (SELECT o.establishment_id e, (o.created_date AT TIME ZONE 'America/Chicago')::date od, count(*) n
            FROM new_rows i JOIN orders_v2 o ON o.id = i.order_id GROUP BY 1, 2) s;
    ELSIF TG_OP = 'DELETE' THEN
      SELECT jsonb_agg(jsonb_build_object('e', e, 't', 'ITEM_CHANGE', 'od', od, 'pd', NULL, 'n', n)) INTO marks
      FROM (SELECT o.establishment_id e, (o.created_date AT TIME ZONE 'America/Chicago')::date od, count(*) n
            FROM old_rows i JOIN orders_v2 o ON o.id = i.order_id GROUP BY 1, 2) s;
    ELSE
      SELECT jsonb_agg(jsonb_build_object('e', e, 't', 'ITEM_CHANGE', 'od', od, 'pd', NULL, 'n', n)) INTO marks
      FROM (SELECT o.establishment_id e, (o.created_date AT TIME ZONE 'America/Chicago')::date od, count(*) n
            FROM (SELECT n.order_id FROM new_rows n JOIN old_rows x ON x.id = n.id
                  WHERE (n.order_id, n.deleted, n.is_voided) IS DISTINCT FROM (x.order_id, x.deleted, x.is_voided)
                  UNION ALL
                  SELECT x.order_id FROM new_rows n JOIN old_rows x ON x.id = n.id
                  WHERE n.order_id IS DISTINCT FROM x.order_id) c
            JOIN orders_v2 o ON o.id = c.order_id GROUP BY 1, 2) s;
    END IF;
  EXCEPTION WHEN OTHERS THEN
    PERFORM revel_fin_mark_error(TG_TABLE_NAME, SQLSTATE);
    RETURN NULL;
  END;
  PERFORM revel_fin_mark_apply(TG_TABLE_NAME, marks);
  RETURN NULL;
END $$;

DROP TRIGGER IF EXISTS trg_revel_fin_mark_ins ON orders_v2;
DROP TRIGGER IF EXISTS trg_revel_fin_mark_upd ON orders_v2;
DROP TRIGGER IF EXISTS trg_revel_fin_mark_del ON orders_v2;
CREATE TRIGGER trg_revel_fin_mark_ins AFTER INSERT ON orders_v2
  REFERENCING NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION revel_fin_mark_orders();
CREATE TRIGGER trg_revel_fin_mark_upd AFTER UPDATE ON orders_v2
  REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION revel_fin_mark_orders();
CREATE TRIGGER trg_revel_fin_mark_del AFTER DELETE ON orders_v2
  REFERENCING OLD TABLE AS old_rows FOR EACH STATEMENT EXECUTE FUNCTION revel_fin_mark_orders();

DROP TRIGGER IF EXISTS trg_revel_fin_mark_ins ON payments_v2;
DROP TRIGGER IF EXISTS trg_revel_fin_mark_upd ON payments_v2;
DROP TRIGGER IF EXISTS trg_revel_fin_mark_del ON payments_v2;
CREATE TRIGGER trg_revel_fin_mark_ins AFTER INSERT ON payments_v2
  REFERENCING NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION revel_fin_mark_payments();
CREATE TRIGGER trg_revel_fin_mark_upd AFTER UPDATE ON payments_v2
  REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION revel_fin_mark_payments();
CREATE TRIGGER trg_revel_fin_mark_del AFTER DELETE ON payments_v2
  REFERENCING OLD TABLE AS old_rows FOR EACH STATEMENT EXECUTE FUNCTION revel_fin_mark_payments();

DROP TRIGGER IF EXISTS trg_revel_fin_mark_ins ON order_items_v2;
DROP TRIGGER IF EXISTS trg_revel_fin_mark_upd ON order_items_v2;
DROP TRIGGER IF EXISTS trg_revel_fin_mark_del ON order_items_v2;
CREATE TRIGGER trg_revel_fin_mark_ins AFTER INSERT ON order_items_v2
  REFERENCING NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION revel_fin_mark_items();
CREATE TRIGGER trg_revel_fin_mark_upd AFTER UPDATE ON order_items_v2
  REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION revel_fin_mark_items();
CREATE TRIGGER trg_revel_fin_mark_del AFTER DELETE ON order_items_v2
  REFERENCING OLD TABLE AS old_rows FOR EACH STATEMENT EXECUTE FUNCTION revel_fin_mark_items();

-- One-time seed so changes made BEFORE the triggers existed are not lost: every
-- order and payment whose Revel created/updated time is in the last 7 days (the
-- completeness-sweep window), marked as changed now. Index scans on the existing
-- created_date / updated_date indexes; writes only to the small marks table.
-- ON CONFLICT DO NOTHING: re-running the migration does not re-mark.
INSERT INTO revel_financial_change_marks
       (establishment_id, activity_type, order_business_date, payment_business_date, change_count)
SELECT establishment_id, 'ORDER_CHANGE', (created_date AT TIME ZONE 'America/Chicago')::date, NULL::date, count(*)
FROM orders_v2
WHERE created_date >= now() - interval '7 days' OR updated_date >= now() - interval '7 days'
GROUP BY 1, 3
ON CONFLICT ON CONSTRAINT revel_financial_change_marks_key DO NOTHING;
INSERT INTO revel_financial_change_marks
       (establishment_id, activity_type, order_business_date, payment_business_date, change_count)
SELECT p.establishment_id,
       CASE WHEN p.deleted IS TRUE THEN 'PAYMENT_DELETED' WHEN p.amount < 0 THEN 'REFUND' ELSE 'PAYMENT' END,
       (o.created_date AT TIME ZONE 'America/Chicago')::date,
       (p.created_date AT TIME ZONE 'America/Chicago')::date, count(*)
FROM payments_v2 p LEFT JOIN orders_v2 o ON o.id = p.order_id
WHERE p.created_date >= now() - interval '7 days' OR p.updated_date >= now() - interval '7 days'
GROUP BY 1, 2, 3, 4
ON CONFLICT ON CONSTRAINT revel_financial_change_marks_key DO NOTHING;

-- The monitor's views: marks without ids or amounts, and tracking health.
CREATE OR REPLACE VIEW v_monitor_revel_financial_activity AS
SELECT establishment_id, activity_type, order_business_date, payment_business_date,
       first_changed_at, last_changed_at, change_count
FROM revel_financial_change_marks;
COMMENT ON VIEW v_monitor_revel_financial_activity IS
  'Data monitor: meaningful Revel order/payment/item changes per store and business-date pair (no ids, amounts or payment detail).';

CREATE OR REPLACE VIEW v_monitor_revel_change_tracking AS
SELECT (SELECT count(*) FROM pg_trigger t
         WHERE NOT t.tgisinternal AND t.tgenabled <> 'D'
           AND t.tgname IN ('trg_revel_fin_mark_ins', 'trg_revel_fin_mark_upd', 'trg_revel_fin_mark_del')
           AND t.tgrelid IN ('orders_v2'::regclass, 'payments_v2'::regclass, 'order_items_v2'::regclass)
       )::int AS triggers_enabled,
       9 AS triggers_expected,
       (SELECT count(*) FROM revel_financial_change_mark_errors
         WHERE occurred_at >= now() - interval '7 days')::int AS mark_errors_7d,
       (SELECT max(occurred_at) FROM revel_financial_change_mark_errors) AS last_mark_error_at,
       (SELECT min(first_changed_at) FROM revel_financial_change_marks) AS tracking_since;
COMMENT ON VIEW v_monitor_revel_change_tracking IS
  'Data monitor: whether the Revel financial change triggers are installed and enabled, and recent mark failures (counts and times only).';

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'laynes_monitor') THEN
    GRANT SELECT ON v_monitor_revel_financial_activity, v_monitor_revel_change_tracking TO laynes_monitor;
  END IF;
END
$$;

RESET lock_timeout;
