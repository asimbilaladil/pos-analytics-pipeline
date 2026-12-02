-- 71_bank_chat_redaction_retention.sql
-- Bank Intelligence for all users: (1) payee/person-name redaction before any
-- AI provider sees a description, (2) 90-day retention for bank conversations.
--
-- Apply as the table owner (laynes_user) after migration 70. Additive: a new
-- allowlist table, a new retention-audit table, one column on
-- chat_conversations, and v_bank_transactions_llm re-created with EXACTLY the
-- same columns as migration 70 (description now redacted).
-- Imported bank data (migration 69) is not touched.
--
-- SECURITY: no object readable by laynes_bank_ro carries unredacted
-- third-party text. Text search runs against the REDACTED description only
-- (bank_chat.search_bank_transactions), so a redacted payee cannot be found or
-- probed by name; an owner-approved business prefix is visible and searchable.

BEGIN;

-- An earlier draft of this file appended a raw `description_search` column to
-- v_bank_transactions_llm. CREATE OR REPLACE cannot drop a column, so refuse
-- loudly if that draft was ever applied (it never reached production).
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM information_schema.columns
              WHERE table_name = 'v_bank_transactions_llm' AND column_name = 'description_search') THEN
    RAISE EXCEPTION 'v_bank_transactions_llm has a raw description_search column from a draft of '
                    'migration 71: drop the v_bank_*_llm views, re-apply migration 70, then this file';
  END IF;
END $$;

-- ---------------------------------------------------------------------------
-- 1. Redaction
-- ---------------------------------------------------------------------------
-- A third-party description (ACH/card originator, wire memo, ...) can name a
-- person, so it is REDACTED unless it starts with an owner-approved business
-- prefix. Bank/parser-generated text (fees, interest, transfers between
-- company accounts, cheques, teller deposits) carries no third-party names and
-- is kept. Prefixes are plain upper-case text (no wildcards). Owner-only.
CREATE TABLE IF NOT EXISTS bank_payee_allowlist (
    id           bigserial   PRIMARY KEY,
    prefix       text        NOT NULL UNIQUE,
    approved_by  text        NOT NULL,
    approved_at  timestamptz NOT NULL DEFAULT now(),
    note         text,
    CONSTRAINT bank_payee_allowlist_prefix_shape
        CHECK (prefix ~ '^[A-Z0-9][A-Z0-9 .,&''/-]{3,59}$')
);
REVOKE ALL ON bank_payee_allowlist FROM PUBLIC;
REVOKE ALL ON SEQUENCE bank_payee_allowlist_id_seq FROM PUBLIC;
COMMENT ON TABLE bank_payee_allowlist IS
  'Owner-approved business payee prefixes whose descriptions may be shown to AI Chat. '
  'Everything else from a third party is redacted. Owner-only.';

-- Same column list and order as migration 70 (CREATE OR REPLACE requirement);
-- description is now the REDACTED text. No raw text column exists here.
CREATE OR REPLACE VIEW v_bank_transactions_llm WITH (security_barrier) AS
WITH masked AS (
    SELECT c.*,
           regexp_replace(
               regexp_replace(c.description, '[xX*]{3,}[0-9]{4}', '(account)', 'g'),
               '[0-9]{3}-[0-9]{2}-[0-9]{4}', 'xxx-xx-xxxx', 'g') AS desc_masked
      FROM v_bank_txn_classified c
)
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
       CASE
         WHEN coalesce(c.description, '') = '' THEN ''
         WHEN c.category IN ('BANK_FEE', 'FEE_REFUND', 'INTEREST', 'TRANSFER', 'CHECK',
                             'TELLER_DEPOSIT') THEN c.desc_masked
         WHEN EXISTS (SELECT 1 FROM bank_payee_allowlist p
                       WHERE upper(c.description) LIKE p.prefix || '%') THEN c.desc_masked
         ELSE '[payee redacted]'
       END AS description
  FROM masked c
  JOIN v_bank_chat_scope sc ON sc.bank_account_id = c.bank_account_id;

-- ---------------------------------------------------------------------------
-- 2. Retention (bank_chat_retention.py, daily)
-- ---------------------------------------------------------------------------
ALTER TABLE chat_conversations ADD COLUMN IF NOT EXISTS legal_hold boolean NOT NULL DEFAULT false;
COMMENT ON COLUMN chat_conversations.legal_hold IS
  'When true, bank-conversation retention never expires this conversation''s content.';

CREATE TABLE IF NOT EXISTS bank_chat_retention_runs (
    id                     bigserial   PRIMARY KEY,
    run_at                 timestamptz NOT NULL DEFAULT now(),
    mode                   text        NOT NULL CHECK (mode IN ('dry-run', 'apply')),
    retention_days         integer     NOT NULL CHECK (retention_days >= 1),
    cutoff                 timestamptz NOT NULL,
    bank_conversations     integer     NOT NULL,
    held_conversations     integer     NOT NULL,
    messages_expired       integer     NOT NULL,
    query_log_scrubbed     integer     NOT NULL,
    jobs_scrubbed          integer     NOT NULL,
    titles_scrubbed        integer     NOT NULL
);
REVOKE ALL ON bank_chat_retention_runs FROM PUBLIC;
REVOKE ALL ON SEQUENCE bank_chat_retention_runs_id_seq FROM PUBLIC;
COMMENT ON TABLE bank_chat_retention_runs IS
  'One row per retention run: counts only, never content.';

COMMIT;
