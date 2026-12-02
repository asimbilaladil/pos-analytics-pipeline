-- 69_bank_statements.sql
-- BANK STATEMENT IMPORT, phase 1: validated Frost Bank statement data.
--
-- Written ONLY by bank_statement_import.py (see docs/BANK_STATEMENT_IMPORTER.md).
-- Nothing here is joined to Revel, HME or R365 data, and nothing is granted to
-- laynes_ro (AI Chat / MCP) or laynes_monitor: bank data stays owner-only until a
-- separate security review decides what, if anything, may be exposed.
--
-- STORAGE CONVENTIONS
--   * Money is NUMERIC(14,2), parsed with Decimal from the printed statement.
--     Never float. Item COUNTS printed by the bank are stored separately and
--     are never used as money.
--   * The full account number is NEVER stored. An account is identified by an
--     HMAC-SHA256 fingerprint of (bank, full number) under a key held outside
--     the database (fingerprint_key_id names the key version), plus the last
--     four digits for display.
--   * The printed line text is kept for audit in bank_transaction_source_text,
--     a separate table so that any future grant on bank_transactions cannot
--     expose it by accident. bank_transactions.description has long digit runs
--     masked.
--   * validation_status VERIFIED means the statement is internally consistent
--     (totals, daily-balance replay, period, identity). It does NOT mean the
--     account is reconciled: reconciliation_status stays NOT_RECONCILED and the
--     importer never changes it.
--
-- Additive only: new tables, no change to existing objects. Apply as the table
-- owner (laynes_user). Rollback: docs/BANK_STATEMENT_IMPORTER.md ("Rollback").

BEGIN;

CREATE TABLE IF NOT EXISTS bank_import_runs (
    id                     bigserial   PRIMARY KEY,
    started_at             timestamptz NOT NULL DEFAULT now(),
    completed_at           timestamptz,
    status                 text        NOT NULL DEFAULT 'RUNNING',
    parser_version         text        NOT NULL,
    source_root            text        NOT NULL,
    file_count             integer     NOT NULL DEFAULT 0,
    imported_count         integer     NOT NULL DEFAULT 0,
    duplicate_count        integer     NOT NULL DEFAULT 0,
    review_required_count  integer     NOT NULL DEFAULT 0,
    unknown_account_count  integer     NOT NULL DEFAULT 0,
    error_count            integer     NOT NULL DEFAULT 0,
    transaction_count      integer     NOT NULL DEFAULT 0,
    -- per file: relative path, sha256, outcome, issue/check CODES only
    file_results           jsonb       NOT NULL DEFAULT '[]'::jsonb,
    error_summary          jsonb,
    CONSTRAINT bank_import_runs_status_check
        CHECK (status IN ('RUNNING', 'COMPLETE', 'PARTIAL', 'FAILED', 'INTERRUPTED')),
    CONSTRAINT bank_import_runs_finished_has_time
        CHECK (status = 'RUNNING' OR completed_at IS NOT NULL)
);

CREATE TABLE IF NOT EXISTS bank_accounts (
    id                   bigserial   PRIMARY KEY,
    bank_name            text        NOT NULL,
    account_fingerprint  text        NOT NULL,
    fingerprint_key_id   text        NOT NULL,
    account_suffix       text        NOT NULL,
    product              text,
    legal_entity         text        NOT NULL,
    dba_names            text[]      NOT NULL DEFAULT '{}',
    currency             text        NOT NULL DEFAULT 'USD',
    active               boolean     NOT NULL DEFAULT true,
    registered_by_run_id bigint      REFERENCES bank_import_runs(id),
    created_at           timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT bank_accounts_fingerprint_uniq UNIQUE (bank_name, account_fingerprint),
    CONSTRAINT bank_accounts_fingerprint_shape CHECK (account_fingerprint ~ '^[0-9a-f]{64}$'),
    CONSTRAINT bank_accounts_suffix_shape CHECK (account_suffix ~ '^[0-9]{4}$'),
    CONSTRAINT bank_accounts_currency_shape CHECK (currency ~ '^[A-Z]{3}$')
);

CREATE TABLE IF NOT EXISTS bank_statements (
    id                     bigserial   PRIMARY KEY,
    bank_account_id        bigint      NOT NULL REFERENCES bank_accounts(id),
    import_run_id          bigint      NOT NULL REFERENCES bank_import_runs(id),
    statement_issued_date  date        NOT NULL,
    period_start           date,
    period_end             date,
    opening_balance        numeric(14,2),
    closing_balance        numeric(14,2),
    total_credits          numeric(14,2),
    total_debits           numeric(14,2),
    fees_total             numeric(14,2),     -- derived: sum of BANK_FEE debits
    credit_item_count      integer,           -- bank's printed counts (not money)
    debit_item_count       integer,
    transaction_count      integer     NOT NULL DEFAULT 0,
    post_cutoff_item_count integer     NOT NULL DEFAULT 0,
    page_count             integer,
    currency               text        NOT NULL DEFAULT 'USD',
    source_filename        text        NOT NULL,
    source_relpath         text        NOT NULL,
    file_sha256            text        NOT NULL,
    file_size_bytes        bigint      NOT NULL,
    parser_version         text        NOT NULL,
    validation_status      text        NOT NULL,
    validation_checks      jsonb       NOT NULL,
    validation_issues      jsonb       NOT NULL DEFAULT '[]'::jsonb,
    reconciliation_status  text        NOT NULL DEFAULT 'NOT_RECONCILED',
    imported_at            timestamptz NOT NULL DEFAULT now(),
    updated_at             timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT bank_statements_sha_uniq UNIQUE (file_sha256),
    CONSTRAINT bank_statements_account_issue_uniq UNIQUE (bank_account_id, statement_issued_date),
    CONSTRAINT bank_statements_id_account_uniq UNIQUE (id, bank_account_id),
    CONSTRAINT bank_statements_sha_shape CHECK (file_sha256 ~ '^[0-9a-f]{64}$'),
    CONSTRAINT bank_statements_status_check
        CHECK (validation_status IN ('VERIFIED', 'REVIEW_REQUIRED')),
    CONSTRAINT bank_statements_reconciliation_check
        CHECK (reconciliation_status IN ('NOT_RECONCILED', 'RECONCILED')),
    -- A VERIFIED statement is complete and balances by its own printed totals.
    CONSTRAINT bank_statements_verified_complete CHECK (
        validation_status <> 'VERIFIED' OR (
            period_start IS NOT NULL AND period_end IS NOT NULL
            AND period_start <= period_end
            AND statement_issued_date BETWEEN period_start AND period_end
            AND opening_balance IS NOT NULL AND closing_balance IS NOT NULL
            AND total_credits IS NOT NULL AND total_debits IS NOT NULL
            AND total_credits >= 0 AND total_debits >= 0
            AND opening_balance + total_credits - total_debits = closing_balance))
);
CREATE INDEX IF NOT EXISTS bank_statements_account_period_idx
    ON bank_statements (bank_account_id, period_end);

CREATE TABLE IF NOT EXISTS bank_transactions (
    id                   bigserial   PRIMARY KEY,
    statement_id         bigint      NOT NULL,
    bank_account_id      bigint      NOT NULL,
    line_seq             integer     NOT NULL,
    txn_date             date        NOT NULL,
    section              text        NOT NULL,
    direction            text        NOT NULL,
    credit               numeric(14,2),
    debit                numeric(14,2),
    signed_amount        numeric(14,2) NOT NULL,
    currency             text        NOT NULL DEFAULT 'USD',
    transaction_type     text        NOT NULL,
    description          text        NOT NULL,      -- long digit runs masked
    category             text,                      -- from the bank's own type code only
    check_number         text,
    counterparty_suffix  text,                      -- 'FROM/TO ACCOUNT xxxxx1234'
    posted_after_cutoff  boolean     NOT NULL DEFAULT false,
    source_page          integer     NOT NULL,
    -- the composite FK guarantees the transaction's account IS its statement's account
    CONSTRAINT bank_transactions_statement_fk FOREIGN KEY (statement_id, bank_account_id)
        REFERENCES bank_statements (id, bank_account_id),
    CONSTRAINT bank_transactions_seq_uniq UNIQUE (statement_id, line_seq),
    CONSTRAINT bank_transactions_direction_check CHECK (
        (direction = 'CREDIT' AND credit IS NOT NULL AND debit IS NULL
             AND credit >= 0 AND signed_amount = credit)
        OR (direction = 'DEBIT' AND debit IS NOT NULL AND credit IS NULL
             AND debit >= 0 AND signed_amount = -debit)),
    CONSTRAINT bank_transactions_section_check CHECK (
        section IN ('DEPOSITS/CREDITS', 'OTHER WITHDRAWALS/DEBITS', 'CHECKS PAID')),
    CONSTRAINT bank_transactions_category_check CHECK (category IS NULL OR category IN (
        'BANK_FEE', 'FEE_REFUND', 'INTEREST', 'TRANSFER', 'WIRE', 'LOAN_PAYMENT',
        'RETURNED_ITEM', 'TELLER_DEPOSIT', 'CHECK')),
    CONSTRAINT bank_transactions_suffix_shape CHECK (
        counterparty_suffix IS NULL OR counterparty_suffix ~ '^[0-9]{4}$')
);
CREATE INDEX IF NOT EXISTS bank_transactions_account_date_idx
    ON bank_transactions (bank_account_id, txn_date);

-- Audit-only original text. Owner-only; never to be granted without review.
CREATE TABLE IF NOT EXISTS bank_transaction_source_text (
    transaction_id  bigint PRIMARY KEY REFERENCES bank_transactions(id),
    source_text     text   NOT NULL
);

REVOKE ALL ON bank_import_runs, bank_accounts, bank_statements, bank_transactions,
              bank_transaction_source_text FROM PUBLIC;
REVOKE ALL ON SEQUENCE bank_import_runs_id_seq, bank_accounts_id_seq, bank_statements_id_seq,
              bank_transactions_id_seq FROM PUBLIC;

COMMENT ON TABLE bank_accounts IS
  'Bank accounts seen on imported statements. Never holds the full account number: '
  'account_fingerprint is an HMAC under an off-database key. Owner-only.';
COMMENT ON TABLE bank_statements IS
  'One row per statement PDF (unique by file checksum and by account+issue date). '
  'VERIFIED = internally consistent; it is NOT bank reconciliation. Owner-only.';
COMMENT ON TABLE bank_transactions IS
  'Transactions of VERIFIED statements only, exactly as printed. Same amount/date/'
  'description may legitimately repeat; identity is (statement_id, line_seq). Owner-only.';
COMMENT ON TABLE bank_transaction_source_text IS
  'Original printed line per transaction, for internal audit only. Never grant.';
COMMENT ON TABLE bank_import_runs IS
  'One row per --import run. file_results carries codes and checksums only, never '
  'account numbers, amounts or descriptions.';

COMMIT;
