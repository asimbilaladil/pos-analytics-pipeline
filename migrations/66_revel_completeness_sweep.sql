-- Revel completeness sweep: durable per-store sweep state (PR #51).
--
-- One row per (run, establishment) sweep. Written by revel_completeness.py only.
-- The REPAIRING transition is written in the SAME transaction as the order/
-- payment upserts it describes, so:
--   RUNNING      -> nothing has been written (a crash here leaves ABANDONED)
--   REPAIRING    -> repairs committed, dependents (items/modifiers/history)
--                   not yet confirmed; pending_dependent_order_ids is durable
--   PARTIAL      -> dependents failed; retried by the next scheduled run,
--                   at most REVEL_COMPLETENESS_MAX_ATTEMPTS times, then
--                   RETRY_EXHAUSTED (operator review)
--   VERIFIED     -> source == local on the compared fields and every
--                   repaired order with money has items
--   NEEDS_REVIEW -> local rows absent from the source, payments whose order
--                   cannot be resolved, payments moved to another order, or a
--                   residual difference after repair. Nothing is deleted.
--   SOURCE_INCOMPLETE / BLOCKED_MASS_DIFFERENCE / SKIPPED_* -> nothing written
--
-- Additive only: no existing table, view, grant or watermark is touched.
-- Rollback: DROP TABLE revel_completeness_sweeps;  (with the sweep disabled)

CREATE TABLE IF NOT EXISTS revel_completeness_sweeps (
    id                            BIGSERIAL PRIMARY KEY,
    run_id                        VARCHAR(100) NOT NULL,
    establishment_id              INTEGER NOT NULL REFERENCES establishments(id),
    target                        VARCHAR(20)  NOT NULL CHECK (target IN ('shadow_v2', 'production')),
    window_start                  TIMESTAMPTZ,
    window_end                    TIMESTAMPTZ,
    status                        VARCHAR(30)  NOT NULL CHECK (status IN (
                                      'RUNNING', 'REPAIRING', 'PARTIAL', 'VERIFIED', 'NEEDS_REVIEW',
                                      'SOURCE_INCOMPLETE', 'BLOCKED_MASS_DIFFERENCE', 'SKIPPED_LOCKED',
                                      'SKIPPED_PRIMARY_FAILED', 'ABANDONED', 'RETRY_EXHAUSTED')),
    started_at                    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at                    TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at                   TIMESTAMPTZ,
    attempts                      INTEGER NOT NULL DEFAULT 0,      -- dependent retries used
    source_orders                 INTEGER,
    source_payments               INTEGER,
    local_orders                  INTEGER,
    local_payments                INTEGER,
    orders_missing                INTEGER,
    orders_stale                  INTEGER,
    payments_missing              INTEGER,
    payments_stale                INTEGER,
    linked_orders_fetched         INTEGER,
    local_orders_not_in_source    INTEGER,
    local_payments_not_in_source  INTEGER,
    repaired_order_ids            BIGINT[] NOT NULL DEFAULT '{}',
    repaired_payment_ids          BIGINT[] NOT NULL DEFAULT '{}',
    pending_dependent_order_ids   BIGINT[] NOT NULL DEFAULT '{}',
    unresolved_payment_ids        BIGINT[] NOT NULL DEFAULT '{}',
    local_only_order_ids          BIGINT[] NOT NULL DEFAULT '{}',
    local_only_payment_ids        BIGINT[] NOT NULL DEFAULT '{}',
    feature_dates                 DATE[]   NOT NULL DEFAULT '{}',  -- queued for feature recompute
    reconciliation_dates          DATE[]   NOT NULL DEFAULT '{}',  -- order + payment business dates touched
    details                       JSONB    NOT NULL DEFAULT '{}'::jsonb,
    error                         TEXT
);

CREATE INDEX IF NOT EXISTS ix_revel_completeness_sweeps_store_status
    ON revel_completeness_sweeps (establishment_id, target, status);
CREATE INDEX IF NOT EXISTS ix_revel_completeness_sweeps_run
    ON revel_completeness_sweeps (run_id);
