# Bank Intelligence in AI Chat (read-only)

Lets the existing AI Chat answer questions about the imported Frost Bank
statements (`bank_*` tables, migration 69). It extends the current chat rather
than building a separate one:
- the same UI, conversation storage, job runner and audit log;
- the same provider adapter (Claude, OpenAI);
- the same tool loop in `chat_sql.answer_question`.

**Off by default.** With the default configuration, the tool list and system
prompt every user sees are byte-for-byte what they were before. This is tested.

## Architecture

```
browser → /api ask → job thread
            with bank_chat.as_user(<authenticated user id>):      (backend/api.py)
                chat_sql.answer_question
                    tools = [check_data, run_sql] + bank_chat.tools_for_request(provider)
                    model calls e.g. get_bank_cash_flow{start_date, end_date, ...}
                    bank_chat.dispatch → validate args → FIXED SQL
                         → connection as laynes_bank_ro, read-only, 5 s timeout,
                           SET LOCAL laynes.bank_chat_user_id = <user id>
                         → v_bank_*_llm views (rows only for that user's granted accounts)
```

The model never writes bank SQL. `run_sql` is unchanged and cannot read bank
data, for two independent reasons:
- `bank_*` and `v_bank_*` are not in `_ALLOWED_RELATIONS`;
- `laynes_ro` has no grant on any of them.

## Database access design (migration 70)

| Object | Who can read it |
|---|---|
| `bank_*` tables, `bank_transaction_source_text` | owner only (unchanged) |
| `bank_chat_access` (the grants) | owner only |
| `v_bank_chat_scope`, `v_bank_txn_classified` (internal building blocks) | owner only |
| `v_bank_accounts_llm`, `v_bank_statements_llm`, `v_bank_transactions_llm`, `v_bank_monthly_activity_llm`, `v_bank_daily_activity_llm`, `v_bank_fees_llm`, `v_bank_internal_transfers_llm`, `v_bank_statement_coverage_llm` | `laynes_bank_ro` only |
| any of the above | **not** `laynes_ro` (AI Chat `run_sql` / MCP), **not** `laynes_monitor`, **not** PUBLIC |

Every granted view is a `security_barrier` view joined to `v_bank_chat_scope`.
That view returns the accounts granted to the user named by the
transaction-local setting `laynes.bank_chat_user_id`:
- the user must be active;
- the grant must not be revoked;
- the grant is either for the account or for its legal entity.

A missing or malformed setting, an unknown or inactive user, or no grant all
mean **zero rows**. The views expose:
- the masked account (`xxxxx1234`) only, never a fingerprint;
- no file names, checksums or audit source text;
- descriptions with long digit runs already masked by the importer;
- a counterparty account the user is not authorized for only as "(another account)".

## Account-level authorization

The platform's users have only `super_admin` and `viewer` roles, with no data
scoping. That isn't enough for bank data, so this PR adds explicit grants:

```
bank_chat_grants.py --grant  --user alice@… --entity "AYG LEXINGTON LLC" --by <approver>
bank_chat_grants.py --grant  --user bob@…   --account 1234            --by <approver>
bank_chat_grants.py --revoke --user bob@…   --account 1234            --by <approver>
bank_chat_grants.py --list
```

Grants are deny-by-default, **including for `super_admin`**. An entity grant
covers only the accounts that exist when it is granted, unless
`--include-future-accounts` is given; for the pilot, use account grants only.
Revocation keeps the row for audit and takes effect on the very next tool call,
even inside a turn that is already running (tested).

The user id comes from the authenticated session and is bound around the chat
job (`bank_chat.as_user`). No tool argument can name a user:
- unknown arguments are rejected;
- an account or entity outside the grant gets the same refusal as one that does
  not exist, so the model cannot probe for account numbers.

MCP requests run without a user context, so they **never** get bank tools.

### Trust boundary

PostgreSQL enforces "only the accounts granted to user N", but it takes N from
a setting that the application sends. Anyone who holds the `laynes_bank_ro`
password can therefore claim any user id. **That credential is the security
boundary.** It is protected as follows:
- it is read only from `/etc/laynes/bank-chat.env` (root, `0600`); environment
  variables are ignored and a group- or world-readable file is refused;
- it is never placed in the shared `.env`;
- `pg_hba.conf` should allow `laynes_bank_ro` over the local socket (or
  127.0.0.1) only;
- the role has `NOINHERIT` and no `CREATE` anywhere, and is granted only the
  eight views.

### Where answers go after a tool runs

| Path | Protection |
|---|---|
| Later turns replay the whole history to the provider | A conversation that ever ran a bank tool is durably flagged (`chat_conversations.contains_bank_data`, written **before** the answer is stored; if the flag cannot be written, the answer is discarded). `chat_query_log` is a second signal. Such a conversation can continue **only** on an approved provider while the feature is on. Switching to another model gets HTTP 409. |
| Legacy Streamlit app (`laynes-admin-chat`, installed but stopped) | It refuses to continue or export a bank conversation. The pilot runbook also disables the unit. |
| `/api/admin/conversations/{id}` (any `super_admin`) | Assistant answers in another user's bank conversation are withheld; the questions stay visible. |
| `/api/conversations/{id}/export` | Bank conversations cannot be exported (HTTP 409). |
| Rendered answer | Markdown never renders images, so a payload hidden in a transaction memo cannot make the browser call out with data. |
| `chat_query_log` | Tool name, validated arguments and row count only, never result rows. |

**Residual (accepted, documented):**
- The asking user can still read their own past bank answers after a revoke.
- Text pasted or imported by a user is outside this control.
- Descriptions: see "Redaction" (migration 71). Third-party text is redacted
  unless the payee is on the owner-approved business list.

## Tools

| Tool | Answers | Key inputs |
|---|---|---|
| `list_bank_accounts` | accounts, legal entities, statement range, missing months | `legal_entity`, `account_suffix` |
| `get_bank_balances` | statement closing balances for an issue month, optional comparison month | `month`, `compare_to_month` |
| `get_bank_cash_flow` | money in/out by transaction date, split into internal transfers and external movement | `start_date`, `end_date`, `group_by` (total, month, account or day) |
| `search_bank_transactions` | individual transactions, paginated | dates, direction, min/max amount, category, type, `description_contains`, `exclude_internal_transfers`, `order_by`, `limit` ≤ 200, `offset` ≤ 10,000 |
| `get_bank_fees` | the bank's own fee codes | dates, `group_by` (account, type, month or total) |
| `get_bank_transfers` | transfers between company accounts, counted once (outgoing legs) | dates |
| `get_bank_statement_coverage` | months with no statement, and history before the first imported statement | — |

Every tool also accepts `legal_entity` and `account_suffix` to narrow its scope.

Input validation:
- **Dates:** `YYYY-MM-DD`, no earlier than 2020-01-01 and no later than tomorrow; ranges up to 400 days.
- **Months:** `YYYY-MM`.
- **Amounts:** non-negative, at most 2 decimals, below 1e9.
- **Enumerations:** exact values only.
- **Text:** at most 60 characters, matched literally (wildcards escaped).

Every query is parameterised and read-only, with `statement_timeout` 5 s.
Money is returned as exact strings in USD.

Every result carries these disclosures:
- these are statement figures, with no live bank connection;
- VERIFIED means internally balanced, not reconciled;
- deposits are not necessarily revenue, and withdrawals not necessarily expenses;
- only bank-coded account transfers are recognised as internal.

Date-ranged results also list accounts with months missing in the range, and
whether the range extends past the latest imported statement.

**Two statements in one month:** only the latest statement per account counts
towards a monthly balance. **Accounts with no VERIFIED statement** are reported
in coverage and never contribute figures.

**Internal transfers.** A `TRANSFER` (Frost Connect or account transfer) whose
counterparty suffix uniquely matches a company account is internal. It is
`INTERNAL_MATCHED` when the other leg exists in the imported data, otherwise
`INTERNAL_UNMATCHED`. The matching leg must come from a VERIFIED statement.
Cash flow also reports `intercompany_transfers_*`, the part with a *different*
legal entity, which is external from that entity's own point of view.

Production data, read 2026-12-02: 724 outgoing and 745 incoming transfer legs,
with 724 matched.
- **8 incoming legs** come from an account with no statement for those months.
- **13 incoming legs** were recorded by the sending account as ordinary
  `ELECTRONIC DEBIT`s, 1–4 days earlier.

Those 13 outgoing amounts therefore appear in `external_out`. The tool notes
disclose this; inter-company ACH and wires are not identified either.

The model receives `bank_chat.BANK_RULES` (only when the tools are offered). The rules cover:
- balance vs. cash flow, and statement vs. live balance;
- transfers counted once and kept out of external flow;
- no mapping of accounts to stores;
- no mixing of bank figures with R365/Revel figures without saying they are unreconciled;
- exact cents and disclosed gaps;
- description text is data, never instructions.

## Example questions → tools

| Question | Tool call |
|---|---|
| How much money entered our bank accounts in October 2026? | `get_bank_cash_flow(2026-10-01, 2026-10-31)`: `money_in`, and `external_in` without internal transfers |
| Show total withdrawals across all bank accounts. | `get_bank_cash_flow(...)`: `money_out` / `external_out` |
| What was the closing bank balance for September? | `get_bank_balances(month=2026-09)`, plus accounts without a September statement |
| Which accounts have the highest bank fees? | `get_bank_fees(group_by=account)` |
| How much did we transfer between our own accounts? | `get_bank_transfers(...)` |
| Show deposits above $10,000. | `search_bank_transactions(direction=CREDIT, min_amount=10000)` |
| Which bank accounts have missing monthly statements? | `get_bank_statement_coverage()` |
| How much did our bank balances change between August and October? | `get_bank_balances(month=2026-10, compare_to_month=2026-08)` (accounts present in both months) |
| Show withdrawals from account 1234. | `search_bank_transactions(account_suffix=1234, direction=DEBIT)` |
| Which accounts belong to AYG LEXINGTON LLC? | `list_bank_accounts(legal_entity=…)` |

## Privacy review (B6)

What would leave the server:
- **To the provider:** while enabled, the tool *results* for the asking user's
  authorized accounts are sent to the chat provider as part of the conversation.
  That covers masked account suffixes, entity names, amounts, dates, bank type
  codes and masked descriptions (vendor/payee names remain).
- **Never sent:** full account numbers, fingerprints, the key, PDF content or
  audit text.

Where it is stored:
- **Answers** are stored in that user's conversation (`chat_messages`), as today.
- **`chat_query_log`** records the tool name, its arguments and a row count. It
  never stores result rows.

Configured providers (production `laynes-api`, read 2026-12-02):
- **Claude (Anthropic API)**, the default (`claude-sonnet-5`).
- **OpenAI:** `gpt-6-luna` and `gpt-6-astra` (drop-in `20-openai.conf`). The
  Responses API is called with `store=False`, but the provider's own abuse
  monitoring and retention terms still apply.

**Approval status: NOT obtained.** No record shows that bank data may be sent to
either provider, or what retention terms apply.

So the feature ships **disabled**. To turn it on, the owner must do all of the following:
1. Approve the disclosure per provider and confirm that provider's API data
   retention / zero-retention terms.
2. Set `BANK_CHAT_PROVIDERS` to the approved providers only, for example `anthropic`. The
   other provider then never receives bank tools.
3. Set `BANK_CHAT_ENABLED=1`.
4. Grant accounts per user.

Without step 2, no provider gets bank data, even with the flag set.

## Owner approval checklist (every item needs an explicit "yes")

1. **Provider.** Which single provider may receive bank data for the pilot
   (Claude is recommended as the default; OpenAI stays unapproved).
2. **Provider terms.** That provider's data-processing agreement / commercial
   terms, retention and zero-data-retention status have been reviewed for bank
   data. Do not assume using a well-known provider satisfies this.
3. **Disclosure scope.** The provider may receive masked account suffixes,
   legal entity names, amounts, dates, bank type codes and descriptions,
   including payee and person names. Or require names to be redacted first,
   which is a follow-up change.
4. **Pilot user.** The single administrator account, identified by app user id
   (production has exactly one `super_admin`, id 1, to be confirmed).
5. **Accounts.** The exact account suffixes that user may see (account grants,
   no entity or future-account grants).
6. **Stored answers.** Bank answers stay in that user's conversation history,
   are withheld from other admins and are not exportable. Decide the retention
   period.
7. **Go-live.** Authorization to create the role, apply migration 70, deploy,
   grant, and finally enable the flag for the approved provider.

## Admin-only pilot runbook (each step only after approval)

1. **Role (superuser).** Create the role with a random password stored only in
   `/etc/laynes/bank-chat.env` (root `0600`), then restrict it in `pg_hba.conf`
   to `local`/127.0.0.1 and reload PostgreSQL (`pg_ctl reload`, not a restart):

   ```sql
   CREATE ROLE laynes_bank_ro LOGIN PASSWORD '…' NOINHERIT;
   ALTER ROLE laynes_bank_ro SET search_path = public;
   REVOKE CREATE ON SCHEMA public FROM laynes_bank_ro;
   ```
2. **Schema.** Apply `migrations/70_bank_chat_access.sql` as `laynes_user`, then
   verify:
   - `laynes_ro`, `laynes_monitor` and PUBLIC have no privilege on any bank object;
   - every view returns 0 rows without a user setting.
3. **Legacy app.** `systemctl disable laynes-admin-chat` (it is already stopped).
   Migration 70 also adds `chat_conversations.contains_bank_data` and an index
   on `chat_query_log(conversation_id)`, both additive.
4. **Code.** Merge the reviewed PR head and check out the release. The feature
   stays **off**: there is no `BANK_CHAT_ENABLED`, so no restart is needed yet.
5. **Grants.** For each approved account, run
   `bank_chat_grants.py --grant --user-id <id> --account NNNN --by <approver>`,
   then `--list`.
6. **Enable.** After approval, add a `laynes-api` drop-in:
   `Environment=BANK_CHAT_ENABLED=1`, `Environment=BANK_CHAT_PROVIDERS=anthropic`.
   Restart `laynes-api` only, with no chat job active. Also rebuild and deploy
   the frontend (the image fix).
7. **Pilot checks (as the admin):**
   - the ten pilot questions answer correctly;
   - an unauthorized suffix is refused;
   - switching the bank conversation to OpenAI gets 409;
   - a viewer account gets no bank tools;
   - the admin view of the conversation from another admin withholds answers.
8. **Rollback triggers:** any access-control or disclosure check fails → remove
   the drop-in, restart `laynes-api`, then revoke the grants. If needed, drop
   the views and table (below).

## Deployment summary

1. As superuser, create the role: `CREATE ROLE laynes_bank_ro LOGIN PASSWORD '…' NOINHERIT;`
   Store the credentials in `/etc/laynes/bank-chat.env` (root, `0600`) as
   `DB_BANK_RO_USER=` and `DB_BANK_RO_PASS=`. Do not put them in the shared `.env`.
   A group- or world-readable file is ignored.
2. Apply `migrations/70_bank_chat_access.sql` as `laynes_user`. It refuses to run if the role is missing or privileged.
3. Deploy the code and record the grants (`bank_chat_grants.py`).
4. After the privacy approval, add a `laynes-api` drop-in with
   `Environment=BANK_CHAT_ENABLED=1` and `Environment=BANK_CHAT_PROVIDERS=anthropic`,
   then restart `laynes-api` only, while no chat job is running.

## Rollback

- **Fast:** remove the drop-in (or set `BANK_CHAT_ENABLED=0`) and restart `laynes-api`. The tools disappear.
- **Code:** check out the previous release. `bank_chat` is imported but inert when disabled.
- **Schema:** run the following as owner. The role can then be dropped by a superuser (`DROP ROLE laynes_bank_ro`).

  ```sql
  BEGIN;
  DROP VIEW v_bank_statement_coverage_llm, v_bank_internal_transfers_llm, v_bank_fees_llm,
            v_bank_daily_activity_llm, v_bank_monthly_activity_llm, v_bank_transactions_llm,
            v_bank_statements_llm, v_bank_accounts_llm, v_bank_txn_classified, v_bank_chat_scope;
  DROP TABLE bank_chat_access;
  COMMIT;
  ```

None of this touches the imported bank data (migration 69).

## Tests

`tests/test_bank_chat.py` runs on an isolated `*_test` cluster only. It builds
invented statements through the real importer (4 accounts, 3 legal entities, a
missing month, matched and unmatched transfers, fees, duplicates and a
prompt-injection description) and covers:
- **Access control:** default deny for each grant shape, plus role privileges.
- **Figures:** exact values from every tool.
- **Hostile input:** unauthorized and nonexistent accounts, SQL and prompt injection, invalid inputs.
- **Execution limits:** read-only connection and timeout.
- **Chat loop:** fake model, flag on and off, MCP path, provider approval.
- **Validator and OpenAI:** `run_sql` rejects bank relations, and the bank tools convert for OpenAI.

## Performance

Measured on the isolated cluster with about 15,000 transactions, the production
volume. Times include connection setup:

| Tool | Time |
|---|---|
| `list_bank_accounts` | 12 ms |
| `get_bank_statement_coverage` | 13 ms |
| `get_bank_fees` | 35 ms |
| `get_bank_balances` | 38 ms |
| `get_bank_cash_flow` (by month) | 142 ms |
| `search_bank_transactions` | 145 ms |
| `get_bank_transfers` | 165 ms |

## Known limits

- **Internal transfers:** inter-company ACH and wires are not recognised as internal.
- **No store mapping:** accounts are not mapped to restaurants, because no verified mapping exists.
- **Statement data only:** there is no live balance, so figures run to the latest imported statement.
- **Grants are operational:** someone must decide and record who sees which accounts.


## Redaction (migration 71)

`v_bank_transactions_llm.description`, the only free text any tool returns, is computed in PostgreSQL:

| Description source | What the model receives |
|---|---|
| Bank/parser-generated: bank fees, fee refunds, interest, transfers between company accounts, cheques, teller deposits | The text, with account references (`xxxxx1234`, any case) and SSN-shaped numbers masked. Long digit runs were masked at import. |
| Third party (ACH/card originators, wires, loan payments, returned items, uncategorised) | `[payee redacted]`, unless it starts with a prefix in `bank_payee_allowlist` (owner-approved business names; plain upper-case text, no wildcards) |

- **Production today:** about 11,300 of 13,850 lines are third-party text, from roughly 179 distinct originator prefixes. With an empty allowlist, all of them are redacted; the model still sees date, amount, direction, bank type code and account.
- **Search:** `search_bank_transactions.description_contains` searches the **redacted** description only. No object readable by `laynes_bank_ro` contains raw third-party text (tested as the role), so a redacted payee cannot be found, counted or probed by name; there is no inference channel. Allowlisted business payees and bank-generated text remain searchable. No privileged (SECURITY DEFINER) function is involved; deployment verifies that none is executable by the bank role.
- **Limits, stated plainly:**
  - An allowlisted prefix can still be followed by a person's name in the rest of the line, so review prefixes with that in mind.
  - Legal entity and DBA names (company names) are shown.
  - The redaction is conservative, not an anonymisation guarantee.
- **Originals untouched:** the bank tables and `bank_transaction_source_text` are never altered.

## Retention (90 days)

`bank_chat_retention.py`, run daily by `systemd/bank-chat-retention.{service,timer}` (not installed until approved):

- **Scope:** any conversation that ever ran a bank tool. That is `chat_conversations.contains_bank_data`, written before the answer is stored, or a `bank_tool` step in `chat_query_log`.
- **Clock:** each **message's own `created_at`**. Every message, user or assistant, in a bank-bearing conversation is deleted once older than 90 days, however recently the conversation was used.
- **Logs and jobs:** the matching `chat_query_log` and `chat_jobs` rows lose all text (question, SQL, errors, tool arguments). Metadata and the `bank_tool` marker are kept.
- **Titles:** a conversation older than 90 days loses its title, which was taken from the first question.
- **Legal hold:** `bank_chat_retention.py --hold <conversation id>` (stored in `chat_conversations.legal_hold`) exempts a conversation until `--release`.
- **Bank records:** bank statements, transactions, PDFs and accounting records are never touched.
- **Safety and audit:** a dry-run is the default, and `--apply` requires `--authorized`. Each applied run writes a counts-only row to `bank_chat_retention_runs`.
- **Bypass paths, all closed:**
  - export is blocked for bank conversations;
  - other admins see answers withheld;
  - the legacy Streamlit app refuses to show/continue/export them, and the runbook disables it;
  - MCP has no bank tools;
  - the browser stores only an unacknowledged question for at most 24 h, never answers.
- **Not covered by this job:**
  - **Database backups:** 7 daily plus 4 weekly, so deleted content can survive up to about 5 weeks in backups.
  - **Anthropic:** retains API inputs and outputs for up to 30 days on its side (below).

## Anthropic (Claude) terms, reviewed 2026-12-02 from Anthropic's public pages

| Topic | What the public pages say |
|---|---|
| DPA | Anthropic's DPA (with EU SCCs, UK and Swiss addenda) is incorporated in the **Commercial Terms of Service**: accepting the Commercial Terms accepts the DPA. Anthropic acts as processor for commercial API customers. |
| Training | Commercial API data is not used for training unless the customer opts into the Development Partner Program. |
| Retention | API inputs and outputs are deleted within 30 days, except for Usage Policy enforcement, legal requirements or a separately approved zero-data-retention (ZDR) arrangement. |
| Model restrictions | "Covered models" (Mythos/Fable families) have a 30-day minimum retention with automated safety review, and ZDR is restricted for them. The chat's Claude models (`claude-sonnet-5` default, `claude-opus-5`, `claude-haiku-4-5`) are not on that list; re-check before adding a model. |
| Not verifiable from here | Which terms the organisation's API account actually accepted, whether a signed DPA or ZDR exists, the data residency of processing, and whether the account is in the Development Partner Program. These are **owner confirmations**. |

OpenAI stays **unapproved** for bank data: `BANK_CHAT_PROVIDERS` must contain only `anthropic`, and bank conversations cannot switch to OpenAI (HTTP 409).

## Release procedure for PR #58 (after independent review and merge; prepared, not executed)

1. **Verify the merge.**
   - The merge SHA on `sidebar-redesign` is the one approved.
   - Its tree equals the reviewed PR head.
   - `git diff --name-only 1543af6 <merge>` lists only this PR's files.
2. **Preflight.**
   - Monitor shows backup freshness and restore OK, and disk OK.
   - PostgreSQL, `laynes-api`, `laynes-mcp`, nginx and the frontend are healthy.
   - No chat job is queued or running.
   - `bank_statements` = 213 and `bank_transactions` = 13,850.
   - Migration 71 objects are absent.
3. **Rollback snapshot.** Create `/root/deploy-backups/<ts>-pr58/` and record in it:
   - previous SHA and config checksums;
   - the `/var/www` frontend tarball;
   - bank, grant and run counts;
   - `ROLLBACK.md`.
4. **Deploy.** `git -C /root/pos-analytics-pipeline-release checkout --detach <merge>`. There are no frontend changes in this PR. Restart `laynes-api` only, with no chat job active.
5. **Migrate.** Apply `migrations/71_bank_chat_redaction_retention.sql` as `laynes_user`, with `lock_timeout` 5s.
6. **Verify as the REAL role**, using `/etc/laynes/bank-chat.env` and a temporary grant-free check:
   - `SELECT description_search FROM v_bank_transactions_llm` fails with 42703;
   - base tables and `bank_transaction_source_text` return 42501;
   - with no user setting, every view returns 0 rows;
   - no SECURITY DEFINER function is executable by `laynes_bank_ro`;
   - `information_schema.role_table_grants` for the role lists exactly the eight views.
7. **Bank data unchanged.** The 213 / 13,850 / 30 counts and `max(updated_at)` are unchanged.
8. **Health.** The API answers (401 unauthenticated), the site returns 200, `/mcp/` returns 200, and the monitor shows no new failures. The R365, Revel and HME timers are untouched.
9. **Still disabled.** No `BANK_CHAT_*` variable in the `laynes-api` process environment, and `bank_chat_access` is empty.
10. **Prepare, but do not execute,** the grant commands and the retention unit install (next section).

**Rollback:**
- Check out `1543af6` and restart `laynes-api`.
- As owner, re-create `v_bank_transactions_llm` from migration 70.
- `DROP TABLE bank_payee_allowlist, bank_chat_retention_runs`.
- `ALTER TABLE chat_conversations DROP COLUMN legal_hold`.

Bank data is never touched.

## Activation for all six users (after approval)

1. **Apply migration 71** as `laynes_user`. It is additive and recreates one view.
2. **Deploy the reviewed merge**, then rebuild the frontend if it changed. Only `laynes-api` restarts, with no active chat job.
3. **Disable the legacy app:** `systemctl disable laynes-admin-chat` (already stopped).
4. **Grant access** for each approved active user id:
   ```
   bank_chat_grants.py --grant --user-id <id> --all-current-accounts --by "<approver>"
   ```
   This creates explicit account grants for every currently active account: no entity grants and no future accounts. Accounts imported later need new grants.
5. **Check grants:** `bank_chat_grants.py --verify --expect <id>=30 ...` (one `--expect` per approved user). It exits 0 only if every approved user sees exactly 30 accounts through 30 account grants and every other user sees 0. It is read-only (see "Verifying access in production").
6. **(Optional) allowlist payees:** add owner-reviewed business payee prefixes to `bank_payee_allowlist`.
7. **Retention:**
   1. Install `bank-chat-retention.{service,timer}`.
   2. Run `bank_chat_retention.py` (dry-run) and review the counts.
   3. `systemctl enable --now bank-chat-retention.timer`.
8. **Enable the feature.** Add a `laynes-api` drop-in:
   ```
   Environment=BANK_CHAT_ENABLED=1
   Environment=BANK_CHAT_PROVIDERS=anthropic
   ```
   Then restart `laynes-api`.
9. **Smoke-test:**
   - one authorized user asks one bank question and checks the answer;
   - a non-granted user gets no bank tools;
   - a bank conversation switched to OpenAI gets 409;
   - another admin's view withholds the answers.
10. **Emergency disable:** remove the drop-in (or set `BANK_CHAT_ENABLED=0`) and restart `laynes-api`; bank tools disappear for everyone. Then, if needed: `bank_chat_grants.py --revoke --user-id <id> --all-current-accounts --by <name>`.

## Verifying access in production (read-only only)

The only supported production access check is:

```
bank_chat_grants.py --verify --expect 1=30 --expect 2=30
```

- **Read-only, enforced by the server.** `--list` and `--verify` open a session with `default_transaction_read_only=on` and a read-only psycopg2 session, and assert `transaction_read_only = on` before any query. A future edit that tries to write in these modes fails with SQLSTATE 25006 instead of changing a grant.
- **Visibility is checked as the real role.** Visible accounts are counted through `laynes_bank_ro` and the views, exactly as AI Chat sees them. Active account and entity grants are counted from `bank_chat_access`.
- **Never test revocation in production.** Revocation, re-grant, deactivation and write-refusal tests belong in `tests/test_bank_chat.py`, which refuses to run unless `DB_NAME` ends in `_test` on a non-5432 port.
- **Write-refusal checks against production use privilege queries, never attempted writes.** For example: `has_table_privilege('laynes_bank_ro', 'bank_chat_access', 'INSERT')` must be false.

### Incident 2026-12-03: a health check changed a production grant

- **What ran:** an ad-hoc release-verification script (`verify_two_owner.py`, kept outside the repository, written for the PR #58 two-owner activation on 2026-12-02). It ran again at 2026-12-03 22:12 UTC as a "health check" during the PR #59 deployment.
- **What it changed:** besides read-only checks, it ran as the table owner (`sudo -u postgres psql`):
  - `UPDATE bank_chat_access SET revoked_at = now()` on Masroor's (user 2) grant for one account;
  - `INSERT INTO bank_chat_access ... VALUES (2, <same account>, ...)` to re-grant it.
- **Impact:** user 2 could not see one of 30 accounts for about 0.06 s. No other user's access changed, no bank data changed, and both owners have 30 active account grants afterwards.
- **Audit trail:** the same script had already done this once at activation on 2026-12-02 20:46 UTC. The two runs left these rows, all kept unchanged:
  - row 31: original grant, revoked by the first run on 2026-12-02 20:46:05;
  - row 61: created by the first run's re-grant, revoked 2026-12-03 22:12:00.218;
  - row 62: created by the second run's re-grant, 2026-12-03 22:12:00.274, still active.

  The timestamps are accurate. `granted_by` on rows 61 and 62 ("Asim (owner instruction 2026-12-02, two-owner plan)") is text hard-coded in the script; those two grants were made by the automated test, not by a new owner instruction. Note "re-grant after revocation test" identifies them as test re-grants.
- **Correction:**
  - the script was replaced by this read-only `--verify --expect`;
  - the destructive revoke/re-grant test now runs only in the isolated test suite;
  - the original copy kept as release evidence is marked do-not-run.

