-- 70_bank_chat_access.sql
-- BANK INTELLIGENCE for AI Chat: per-user authorization + read-only views.
--
-- PREREQUISITE (superuser, once; roles are cluster-wide and laynes_user has no
-- CREATEROLE -- see docs/BANK_INTELLIGENCE_CHAT.md):
--     CREATE ROLE laynes_bank_ro LOGIN PASSWORD '<from /etc/laynes/bank-chat.env>'
--            NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT;
--     ALTER ROLE laynes_bank_ro SET search_path = public;
--     REVOKE CREATE ON SCHEMA public FROM laynes_bank_ro;   -- harmless on PG15+
--     REVOKE TEMPORARY ON DATABASE laynes FROM PUBLIC is NOT required; the role
--     only ever runs the application's fixed SQL.
-- Apply THIS file as the table owner (laynes_user). It refuses to run if the
-- role is missing, so nothing is half-created.
--
-- ACCESS MODEL (defence in depth; no layer trusts the model):
--   1. AI Chat's existing role laynes_ro gets NOTHING here: run_sql can never
--      reach bank data, whatever SQL the model writes.
--   2. A separate role, laynes_bank_ro, may SELECT the eight v_bank_*_llm views
--      below and nothing else: no bank_* table, no bank_transaction_source_text,
--      no fingerprints, no bank_chat_access.
--   3. Every view is filtered to the accounts the REQUESTING USER is granted in
--      bank_chat_access (per account or per legal entity, active users only,
--      deny by default). The user id is read from the transaction-local setting
--      laynes.bank_chat_user_id, which the application sets from the
--      authenticated session -- never from model output. No setting, a
--      malformed setting, an unknown/inactive user or no grant => zero rows.
--   4. The application only ever sends fixed, parameterised SQL over this role
--      (bank_chat.py); the model chooses validated parameters, not SQL.
--
-- Additive: new table, new views, grants to laynes_bank_ro only. Nothing in
-- migrations <= 69 is altered. Rollback: DROP the views, the scope view and
-- bank_chat_access (docs, "Rollback").

BEGIN;

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'laynes_bank_ro') THEN
    RAISE EXCEPTION 'role laynes_bank_ro does not exist: create it first (docs/BANK_INTELLIGENCE_CHAT.md)';
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'laynes_bank_ro'
             AND (rolsuper OR rolcreaterole OR rolcreatedb OR rolbypassrls)) THEN
    RAISE EXCEPTION 'laynes_bank_ro must not be privileged';
  END IF;
END $$;

-- ---------------------------------------------------------------------------
-- Who may see which bank accounts in AI Chat. Owner-only. Exactly one of
-- bank_account_id / legal_entity per grant. Revoke by setting revoked_at.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS bank_chat_access (
    id               bigserial   PRIMARY KEY,
    user_id          bigint      NOT NULL REFERENCES app_users(id),
    bank_account_id  bigint      REFERENCES bank_accounts(id),
    legal_entity     text,
    granted_by       text        NOT NULL,
    granted_at       timestamptz NOT NULL DEFAULT now(),
    revoked_at       timestamptz,
    -- Entity grants cover only accounts that existed when granted, unless this
    -- is explicitly set: a newly imported account never becomes visible by
    -- accident.
    include_future_accounts boolean NOT NULL DEFAULT false,
    note             text,
    CONSTRAINT bank_chat_access_one_target
        CHECK ((bank_account_id IS NULL) <> (legal_entity IS NULL)),
    CONSTRAINT bank_chat_access_future_only_for_entity
        CHECK (NOT include_future_accounts OR legal_entity IS NOT NULL)
);
-- Idempotent for a database where an earlier draft of this file was applied.
ALTER TABLE bank_chat_access ADD COLUMN IF NOT EXISTS include_future_accounts boolean NOT NULL DEFAULT false;

-- Durable marker: set (with the job's answer) once a conversation used a bank
-- tool. Gates provider choice, admin view and export (backend/api.py).
-- Additive column + index on existing chat tables (small; owner laynes_user).
ALTER TABLE chat_conversations ADD COLUMN IF NOT EXISTS contains_bank_data boolean NOT NULL DEFAULT false;
CREATE INDEX IF NOT EXISTS chat_query_log_conversation_idx ON chat_query_log (conversation_id);

CREATE UNIQUE INDEX IF NOT EXISTS bank_chat_access_active_account_uniq
    ON bank_chat_access (user_id, bank_account_id)
    WHERE revoked_at IS NULL AND bank_account_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS bank_chat_access_active_entity_uniq
    ON bank_chat_access (user_id, legal_entity)
    WHERE revoked_at IS NULL AND legal_entity IS NOT NULL;
REVOKE ALL ON bank_chat_access FROM PUBLIC;
REVOKE ALL ON SEQUENCE bank_chat_access_id_seq FROM PUBLIC;
COMMENT ON TABLE bank_chat_access IS
  'Per-user AI Chat authorization for bank data (account or legal entity). '
  'Deny by default. Owner-only; never granted to any chat role.';

-- ---------------------------------------------------------------------------
-- Internal building blocks (owner-only, NOT granted).
-- ---------------------------------------------------------------------------
-- The accounts the current request's user may see.
CREATE OR REPLACE VIEW v_bank_chat_scope WITH (security_barrier) AS
WITH req AS (
    SELECT CASE WHEN current_setting('laynes.bank_chat_user_id', true) ~ '^[1-9][0-9]{0,17}$'
                THEN current_setting('laynes.bank_chat_user_id', true)::bigint END AS user_id
)
SELECT DISTINCT a.id AS bank_account_id
  FROM req
  JOIN app_users u ON u.id = req.user_id AND u.is_active
  JOIN bank_chat_access g ON g.user_id = u.id AND g.revoked_at IS NULL
  JOIN bank_accounts a ON a.active
                      AND (g.bank_account_id = a.id
                           OR (g.legal_entity = a.legal_entity
                               AND (g.include_future_accounts OR a.created_at <= g.granted_at)));

-- Every VERIFIED transaction, classified against ALL company accounts (so a
-- transfer to a company account the user cannot see is still internal).
CREATE OR REPLACE VIEW v_bank_txn_classified AS
WITH sfx AS (
    SELECT account_suffix, min(id) AS bank_account_id
      FROM bank_accounts GROUP BY account_suffix HAVING count(*) = 1
)
SELECT t.id, t.statement_id, t.bank_account_id, a.account_suffix, a.legal_entity,
       t.txn_date, t.direction, t.credit, t.debit, t.signed_amount, t.currency,
       t.transaction_type, t.category, t.check_number, t.posted_after_cutoff,
       t.description, t.counterparty_suffix,
       cp.bank_account_id AS counterparty_account_id,
       CASE
         WHEN t.category = 'TRANSFER' AND cp.bank_account_id IS NOT NULL
              AND EXISTS (SELECT 1 FROM bank_transactions o
                            JOIN bank_statements os ON os.id = o.statement_id
                                                   AND os.validation_status = 'VERIFIED'
                           WHERE o.bank_account_id = cp.bank_account_id
                             AND o.category = 'TRANSFER'
                             AND o.direction <> t.direction
                             AND o.txn_date = t.txn_date
                             AND abs(o.signed_amount) = abs(t.signed_amount)
                             AND o.counterparty_suffix = a.account_suffix)
           THEN 'INTERNAL_MATCHED'
         WHEN t.category = 'TRANSFER' AND cp.bank_account_id IS NOT NULL
           THEN 'INTERNAL_UNMATCHED'
       END AS transfer_scope,
       (cpa.legal_entity = a.legal_entity) AS counterparty_same_entity,
       s.statement_issued_date
  FROM bank_transactions t
  JOIN bank_statements s ON s.id = t.statement_id AND s.validation_status = 'VERIFIED'
  JOIN bank_accounts a ON a.id = t.bank_account_id
  LEFT JOIN sfx cp ON cp.account_suffix = t.counterparty_suffix
                  AND cp.bank_account_id <> t.bank_account_id
  LEFT JOIN bank_accounts cpa ON cpa.id = cp.bank_account_id;

-- ---------------------------------------------------------------------------
-- The eight views AI Chat may read (through laynes_bank_ro only).
-- ---------------------------------------------------------------------------
-- 1. Accounts (masked: last four only; never the fingerprint)
CREATE OR REPLACE VIEW v_bank_accounts_llm WITH (security_barrier) AS
SELECT a.id AS bank_account_id, 'xxxxx' || a.account_suffix AS account,
       a.account_suffix, a.product, a.legal_entity, a.dba_names, a.currency, a.active,
       min(s.statement_issued_date) FILTER (WHERE s.validation_status = 'VERIFIED')
           AS first_statement_issued,
       max(s.statement_issued_date) FILTER (WHERE s.validation_status = 'VERIFIED')
           AS last_statement_issued,
       count(s.id) FILTER (WHERE s.validation_status = 'VERIFIED') AS statement_count,
       count(s.id) FILTER (WHERE s.validation_status <> 'VERIFIED') AS unverified_statement_count
  FROM bank_accounts a
  JOIN v_bank_chat_scope sc ON sc.bank_account_id = a.id
  LEFT JOIN bank_statements s ON s.bank_account_id = a.id
 GROUP BY a.id;

-- 2. Statement balances (statement-date figures, never live balances)
CREATE OR REPLACE VIEW v_bank_statements_llm WITH (security_barrier) AS
SELECT s.id AS statement_id, 'S' || s.id AS statement_ref, s.bank_account_id,
       'xxxxx' || a.account_suffix AS account, a.account_suffix, a.legal_entity,
       s.statement_issued_date, s.period_start, s.period_end,
       to_char(s.statement_issued_date, 'YYYY-MM') AS statement_month,
       s.opening_balance, s.closing_balance, s.total_credits, s.total_debits,
       s.fees_total, s.transaction_count, s.currency,
       s.validation_status, s.reconciliation_status
  FROM bank_statements s
  JOIN bank_accounts a ON a.id = s.bank_account_id
  JOIN v_bank_chat_scope sc ON sc.bank_account_id = s.bank_account_id
 WHERE s.validation_status = 'VERIFIED';

-- 3. Transactions with safe descriptions. A counterparty account the user is
--    not authorized for is shown only as "another company account".
CREATE OR REPLACE VIEW v_bank_transactions_llm WITH (security_barrier) AS
SELECT c.id AS transaction_id, 'S' || c.statement_id AS statement_ref,
       c.statement_issued_date, c.bank_account_id,
       'xxxxx' || c.account_suffix AS account, c.account_suffix, c.legal_entity,
       c.txn_date, c.direction, c.credit, c.debit, c.signed_amount, c.currency,
       c.transaction_type, c.category, c.check_number, c.posted_after_cutoff,
       c.transfer_scope,
       CASE WHEN c.transfer_scope IS NOT NULL THEN c.counterparty_same_entity END
           AS counterparty_same_entity,
       CASE WHEN c.counterparty_account_id IN (SELECT bank_account_id FROM v_bank_chat_scope)
            THEN 'xxxxx' || c.counterparty_suffix END AS counterparty_account,
       -- Account references are never passed through in free text (the
       -- authorized counterparty is in counterparty_account); SSN-shaped
       -- groups are masked. Long digit runs were masked at import.
       regexp_replace(
           regexp_replace(c.description, '[xX*]{3,}[0-9]{4}', '(account)', 'g'),
           '[0-9]{3}-[0-9]{2}-[0-9]{4}', 'xxx-xx-xxxx', 'g') AS description
  FROM v_bank_txn_classified c
  JOIN v_bank_chat_scope sc ON sc.bank_account_id = c.bank_account_id;

-- 4. Monthly credits and debits per statement, internal transfers separated
CREATE OR REPLACE VIEW v_bank_monthly_activity_llm WITH (security_barrier) AS
SELECT s.statement_ref, s.bank_account_id, s.account, s.account_suffix, s.legal_entity,
       s.statement_month, s.statement_issued_date, s.period_start, s.period_end,
       s.opening_balance, s.closing_balance, s.total_credits, s.total_debits, s.currency,
       coalesce(sum(t.credit) FILTER (WHERE t.transfer_scope IS NOT NULL), 0) AS internal_transfers_in,
       coalesce(sum(t.debit)  FILTER (WHERE t.transfer_scope IS NOT NULL), 0) AS internal_transfers_out,
       coalesce(sum(t.debit)  FILTER (WHERE t.category = 'BANK_FEE'), 0)        AS bank_fees,
       count(t.transaction_id) AS transaction_count
  FROM v_bank_statements_llm s
  LEFT JOIN v_bank_transactions_llm t ON t.statement_ref = s.statement_ref
 GROUP BY s.statement_ref, s.bank_account_id, s.account, s.account_suffix, s.legal_entity,
          s.statement_month, s.statement_issued_date, s.period_start, s.period_end,
          s.opening_balance, s.closing_balance, s.total_credits, s.total_debits, s.currency;

-- 5. Daily bank activity per account (transaction dates)
CREATE OR REPLACE VIEW v_bank_daily_activity_llm WITH (security_barrier) AS
SELECT bank_account_id, account, account_suffix, legal_entity, txn_date, currency,
       coalesce(sum(credit), 0) AS credits, coalesce(sum(debit), 0) AS debits,
       coalesce(sum(credit) FILTER (WHERE transfer_scope IS NOT NULL), 0) AS internal_transfers_in,
       coalesce(sum(debit)  FILTER (WHERE transfer_scope IS NOT NULL), 0) AS internal_transfers_out,
       count(*) AS transaction_count
  FROM v_bank_transactions_llm
 GROUP BY bank_account_id, account, account_suffix, legal_entity, txn_date, currency;

-- 6. Bank fees (the bank's own fee codes only)
CREATE OR REPLACE VIEW v_bank_fees_llm WITH (security_barrier) AS
SELECT transaction_id, statement_ref, bank_account_id, account, account_suffix, legal_entity,
       txn_date, transaction_type, debit AS fee_amount, currency, description
  FROM v_bank_transactions_llm
 WHERE category = 'BANK_FEE' AND direction = 'DEBIT';

-- 7. Internal transfers (between company accounts)
CREATE OR REPLACE VIEW v_bank_internal_transfers_llm WITH (security_barrier) AS
SELECT transaction_id, statement_ref, bank_account_id, account, account_suffix, legal_entity,
       txn_date, direction, coalesce(credit, debit) AS amount, currency,
       transfer_scope, counterparty_account
  FROM v_bank_transactions_llm
 WHERE transfer_scope IS NOT NULL;

-- 8. Statement completeness and coverage per authorized account
CREATE OR REPLACE VIEW v_bank_statement_coverage_llm WITH (security_barrier) AS
WITH latest AS (
    SELECT date_trunc('month', max(statement_issued_date))::date AS last_month
      FROM v_bank_statements_llm
), acct AS (
    SELECT a.bank_account_id, a.account, a.account_suffix, a.legal_entity, a.product,
           date_trunc('month', a.first_statement_issued)::date AS first_month,
           a.statement_count, a.unverified_statement_count
      FROM v_bank_accounts_llm a
), months AS (
    SELECT acct.bank_account_id, gs::date AS month
      FROM acct, latest, generate_series(acct.first_month, latest.last_month, interval '1 month') gs
), have AS (
    SELECT DISTINCT bank_account_id, date_trunc('month', statement_issued_date)::date AS month
      FROM v_bank_statements_llm
), first_stmt AS (
    SELECT DISTINCT ON (bank_account_id) bank_account_id, opening_balance
      FROM v_bank_statements_llm ORDER BY bank_account_id, statement_issued_date
)
SELECT acct.bank_account_id, acct.account, acct.account_suffix, acct.legal_entity, acct.product,
       to_char(acct.first_month, 'YYYY-MM') AS first_statement_month,
       to_char((SELECT last_month FROM latest), 'YYYY-MM') AS latest_imported_month,
       acct.statement_count, acct.unverified_statement_count,
       (acct.statement_count = 0) AS no_verified_statements,
       coalesce(array_agg(to_char(m.month, 'YYYY-MM') ORDER BY m.month)
                FILTER (WHERE m.month IS NOT NULL AND h.month IS NULL), '{}') AS missing_months,
       (f.opening_balance <> 0) AS history_before_first_statement_not_imported
  FROM acct
  LEFT JOIN months m ON m.bank_account_id = acct.bank_account_id
  LEFT JOIN have h ON h.bank_account_id = m.bank_account_id AND h.month = m.month
  LEFT JOIN first_stmt f ON f.bank_account_id = acct.bank_account_id
 GROUP BY acct.bank_account_id, acct.account, acct.account_suffix, acct.legal_entity,
          acct.product, acct.first_month, acct.statement_count, acct.unverified_statement_count,
          f.opening_balance;

REVOKE ALL ON v_bank_chat_scope, v_bank_txn_classified, v_bank_accounts_llm,
              v_bank_statements_llm, v_bank_transactions_llm, v_bank_monthly_activity_llm,
              v_bank_daily_activity_llm, v_bank_fees_llm, v_bank_internal_transfers_llm,
              v_bank_statement_coverage_llm FROM PUBLIC;
GRANT SELECT ON v_bank_accounts_llm, v_bank_statements_llm, v_bank_transactions_llm,
                v_bank_monthly_activity_llm, v_bank_daily_activity_llm, v_bank_fees_llm,
                v_bank_internal_transfers_llm, v_bank_statement_coverage_llm
             TO laynes_bank_ro;

COMMIT;
