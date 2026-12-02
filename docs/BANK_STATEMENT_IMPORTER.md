# Bank statement importer (phase 1: Frost Bank)

Reads Frost Bank PDF statements, validates them, and stores the validated
statements and transactions in dedicated `bank_*` tables. Phase 1 is import and
validation **only**. Nothing here touches R365, Revel or HME data. AI Chat and MCP
cannot read the tables (no grants), and nothing is marked as bank-reconciled.

| File | Role |
|---|---|
| `bank_statement_parser.py` | PDF → words → statement, transactions, validation. No database. |
| `bank_statement_import.py` | CLI: `--scan`, `--dry-run`, `--import`, `--report`. |
| `migrations/69_bank_statements.sql` | The `bank_*` tables. Additive and owner-only. |
| `tests/test_bank_statement_parser.py` | Parser and validation tests on synthetic PDFs. No database. |
| `tests/test_bank_statement_import_db.py` | Import workflow tests. Isolated `*_test` database only. |
| `tests/test_bank_statement_corpus.py` | Read-only check of the supplied PDFs. Prints counts only. |
| `tests/bank_fixture_pdf.py` | Synthetic Frost-layout PDF generator. All data in it is invented. |

## How a PDF is read

`pdftotext -tsv` from poppler (`/usr/bin/pdftotext`, local) returns every word with its page and bounding box.
- It runs without a shell, with a 60 s timeout, on a file opened read-only.
- No OCR or external service is ever called.

Frost statements use a monospaced font, so word x-positions give exact columns. Columns are located from each section's own `DATE …` header row, never by fixed offsets.

**Nothing is taken from the file or folder name.** The supplied folders are not consistent: `09/`–`11/` hold the previous month's statements, while `03/`–`07/` hold the same month's, and `03/` also has a `THG/` subfolder. The issue date, period, account and entity all come from the PDF text. The month in the filename and the `Reconciled/` folder are ignored.

### Recognised layout

Any line the parser does not positively recognise makes the statement `REVIEW_REQUIRED`.

| Element | Text |
|---|---|
| Letterhead | `P.O. Box 1315 Houston, Texas … Member FDIC` |
| Issue date | `STATEMENT ISSUED` followed by `MM-DD-YYYY`. Some 2026-03 statements print a short numeric insert marker (for example `1`) on the same line. That marker is ignored; anything else on the line means REVIEW. |
| Page markers | `Page n of N` on every page. Trailing pages with no text at all (image-only sheets) are allowed. |
| Account line | `<PRODUCT> : ACCOUNT NO. nn nnnnnnn [(CONTINUED)]` |
| Entity | The page-1 address block: legal entity, then `DBA …` lines. A mail sort code printed left of the block (for example `001`) is ignored. |
| Summary box | `BALANCE LAST STATEMENT \| NO. \| AMOUNT \| NO. \| AMOUNT \| BALANCE THIS STATEMENT` |

Recognised sections:

| Section | Columns |
|---|---|
| `DEPOSITS/CREDITS` | `DATE AMOUNT TRANSACTION DESCRIPTION`, or the 2-column teller layout `DATE TRANSACTION AMOUNT \| …` |
| `OTHER WITHDRAWALS/DEBITS` | `DATE AMOUNT TRANSACTION DESCRIPTION` |
| `CHECKS PAID` | 3 columns of `DATE CHECK AMOUNT`, with the `*` / `#` flags. An electronically presented item may have no serial number. |
| `DAILY BALANCE` | 3 columns of `DATE BALANCE`; `-` / `OD` marks a negative balance. A new account's first statement prints its opening day twice (the zero opening balance, then that day's close). That shape is accepted only with a zero opening; the period then starts on the opening day. |

A section that runs onto the next page reprints only its column header; the parser continues the open section.

Other rules:
- **Transaction types** must be one of the bank's own codes seen in that direction (`ELECTRONIC DEBIT`, `FROST CONNECT TRANSFER`, …). An unknown code means REVIEW.
- **Category** is assigned only from the bank's code: `BANK_FEE`, `FEE_REFUND`, `INTEREST`, `TRANSFER`, `WIRE`, `LOAN_PAYMENT`, `RETURNED_ITEM`, `TELLER_DEPOSIT` or `CHECK`, and otherwise NULL. Free text is never used, so "MERCHANT BNKCD FEE" is not a bank fee.
- **Counterparty:** `FROM/TO ACCOUNT xxxxx1234` gives the counterparty's last four digits. This lets internal transfers be paired across accounts.

## Validation

`VERIFIED` requires every check below. Any failure keeps the statement `REVIEW_REQUIRED`. The parser never adds, removes or adjusts a transaction to make a statement balance.

| Check | Rule |
|---|---|
| `summary_balances` | opening + credits − debits = closing, using the printed totals. |
| `credits_match_summary` / `debits_match_summary` | The extracted transaction amounts sum exactly to the printed totals. The printed item **counts** (`NO.`) exclude some bank-generated items, so they are stored but never compared with money. |
| `period_valid` | The start is the day after the opening daily-balance date (the previous statement date), whose balance must equal the opening balance; a new account's first statement starts on its opening day. The end is the issue date. The span is 20–40 days (1–40 for an account-opening statement), and every transaction and daily balance falls inside the period. |
| `daily_balances_replay` | Starting from the opening balance, applying each day's transactions must reproduce every printed daily balance and the closing balance. This catches a missed or extra line even when the errors cancel out in the totals. |
| `account_identity_consistent` | One account number on every page, one product, and a legal entity present. At import time the entity, DBA and product must also match the registered account. |
| `all_rows_recognized` | No unknown section, column header, type code, unreadable row or dated amount outside a section. |
| `file_checksum_recorded` | SHA-256 of the PDF bytes. |
| `amounts_are_decimal` | `decimal.Decimal` throughout, never float. |

**Month-end rule.** When a month ends on a weekend, Frost issues the statement on the last business day but dates its own month-end fee and interest postings on the calendar month-end. Those postings are inside the statement's totals and closing balance (seen in October 2026, issued Friday 10-30, items dated 10-31).

Such an item is accepted only if all of these hold:
- it is `BANK_FEE` or `INTEREST`;
- it falls in the same month as the issue date;
- it is at most 3 days after the issue date.

It is applied on the final daily-balance date for the replay, `period_end` becomes that date, and the transaction is flagged `posted_after_cutoff`. Any other item dated after the issue date means REVIEW.

`VERIFIED` means the statement is internally consistent. It is **not** bank reconciliation: `reconciliation_status` is always `NOT_RECONCILED`, and the importer never changes it.

## Duplicates and idempotency

- **Same bytes** (by SHA-256, also within one batch): `DUPLICATE_FILE`, skipped.
- **Same account and issue date, different bytes:** `DUPLICATE_PERIOD`, not imported.
- **Overlapping period on the same account:** REVIEW.
- **Re-runs:** a repeat import of the same folder changes nothing. A file stored earlier as `REVIEW_REQUIRED` is upgraded in place when it later verifies (for example after a parser fix), and is never duplicated.
- **Transactions:** the same amount, date and description may legitimately repeat, so a transaction's identity is `(statement_id, line_seq)`.

## CLI

```
venv/bin/python bank_statement_import.py --scan [--account 1234] [--statement PATH|SHA] [--json]
venv/bin/python bank_statement_import.py --dry-run [--register-accounts] ...
venv/bin/python bank_statement_import.py --import  [--register-accounts] [--production-authorized] ...
venv/bin/python bank_statement_import.py --report  [--account 1234] [--json]
```

| Mode | What it does |
|---|---|
| `--scan` | Parses and validates. No database and no key. |
| `--dry-run` | Reads the database in a read-only transaction and prints what `--import` would do. |
| `--import` | See the list below. |
| `--report` | Read-only summary of what the database holds, including month-to-month continuity breaks. |

`--import` behaviour:
- Each statement is committed in its own transaction, together with its account row, transactions and audit text. A failure rolls back that file only, and the run ends `PARTIAL`.
- An interrupted run stays `RUNNING`. The next run marks it `INTERRUPTED` and imports only what is missing.
- A PostgreSQL advisory lock prevents two imports from running at once.
- A **new account is never created without `--register-accounts`**; its statements are reported as `UNKNOWN_ACCOUNT`.
- An account is only registered from a VERIFIED statement.
- The tool **refuses a non-test database** unless `--production-authorized` is passed. That flag is the explicit, per-run production authorisation.

The database connection comes from `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER` and `DB_PASS` in the environment. The tool never reads a `.env` file.

## Security

- **Account numbers:** the full number is never stored, logged or printed. An account is identified by an HMAC-SHA256 of (bank, number) under a key kept outside the database, plus the last four digits. `fingerprint_key_id` records which key was used.
- **The key file:** `BANK_IMPORT_KEY_FILE` (default `/etc/laynes/bank-import.key`). It must be a regular file, mode `0600`, with at least 32 bytes. Without it, `--dry-run` and `--import` refuse to run. **Losing or rotating the key breaks matching to existing accounts.** Back it up with the other `/etc/laynes` secrets.
- **Descriptions:** digit runs of 6 or more are masked to the last four, for example `TO-xxxxxx2233`. The original printed line is kept only in `bank_transaction_source_text`, for audit.
- **Logs and errors:** CLI output, `bank_import_runs.file_results` and error records carry codes, checksums, masked accounts and counts. They never carry descriptions, amounts or exception messages; errors are recorded as the exception class or SQLSTATE only.
- **Database access:** all five tables are owner-only. `REVOKE ALL … FROM PUBLIC`, and nothing is granted to `laynes_ro` (AI Chat / MCP) or `laynes_monitor`. Any future exposure needs its own security review.
- **Source PDFs:** opened read-only and never moved, renamed or modified. Nothing is moved into `Reconciled/`. Keep the source folder `0700`.

## Production rollout (NOT done in the PR — each step needs explicit approval)

1. Create the key: `install -m 0600 -o root /dev/null /etc/laynes/bank-import.key`, fill it with `openssl rand -hex 48 >`, then back it up.
2. Apply `migrations/69_bank_statements.sql` as `laynes_user`. It is additive: new tables only.
3. Run `--dry-run --register-accounts` and review the planned outcome per file.
4. Run `--import --register-accounts --production-authorized`, then `--report`.

No systemd unit or timer is part of phase 1.

### Rollback

The tables are new and nothing else references them, so rollback is a plain drop:

```sql
BEGIN;
DROP TABLE bank_transaction_source_text, bank_transactions, bank_statements,
           bank_accounts, bank_import_runs;
COMMIT;
```

The source PDFs are the system of record, so a later re-import rebuilds the tables with identical results.

## Tests

```
venv/bin/python tests/test_bank_statement_parser.py      # no DB
venv/bin/python tests/test_bank_statement_corpus.py      # read-only, real PDFs, counts only
DB_HOST=<socket> DB_PORT=55434 DB_NAME=monitor_test DB_USER=owner_t DB_PASS=... \
  RO_ROLE=ro_t MONITOR_ROLE=monitor_t venv/bin/python tests/test_bank_statement_import_db.py
```

The database test refuses anything other than a `*_test` database on a non-5432 port.

## Known limits (phase 1)

- Only the Frost layout described above is supported. Another bank, a scanned (image-only) statement or an unknown Frost section is `REVIEW_REQUIRED`. There is no OCR.
- `fees_total` is derived from the bank's fee type codes. The statement prints no fee total to compare against.
- Bank-statement-to-GL reconciliation, AI Chat access and categorisation beyond the bank's own codes are out of scope.
