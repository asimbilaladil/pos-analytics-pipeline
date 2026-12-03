# R365 financial synchronisation: permanent fix

## Root cause (confirmed 2026-11-25, read-only)

1. **The scheduled ingest was never installed.**
   - `systemd/r365-financial-ingest.{service,timer}` have been in the repo since PR #16
     (2026-10-16), but the rollout was stopped before the timer step and never resumed.
   - `/etc/systemd/system` has no financial units, and the journal has no entries.
   - All 33 `r365_financial_ingest_run` rows are `backfill`/`manual`, all from 2026-10-16. None
     is `scheduled`.
2. **The unit could not have run as written.**
   - It appends its output to `/var/lib/laynes/r365-financial/logs/…`, and that directory
     doesn't exist.
   - systemd opens `StandardOutput=append:` files before starting the process, so the first run
     would have failed with 209/STDOUT before any code ran.
   - **Correction (2026-11-25, found during the production install):** PR #42's
     `StateDirectory=…/logs` does **not** fix this. On systemd 259 the output file is opened
     *before* `StateDirectory=` directories are created, and before any `ExecStartPre=` (which
     has its own output to open). Transient units on a scratch path: the production layout
     (`state/` present, `logs/` absent) and a fully empty layout both exit **209**; with
     `logs/` pre-created, exit 0. The timer was disabled again before its first elapse.
   - **Fix:** an installation prerequisite,
     `systemd/r365-financial-ingest.tmpfiles.conf` → `/etc/tmpfiles.d/laynes-r365-financial.conf`.
     It creates `state/` and `logs/` (0700 root, never aged out) at install, through
     `systemd-tmpfiles --create`, and on every boot. Regression test:
     `tests/test_r365_financial_unit_startup.py` (static + isolated tmpfiles; live
     clean-directory start with `R365_UNIT_LIVE_TEST=1` as root).
3. **Nothing reported it.**
   - The monitor's financial check hardcoded `timer_installed: False` and only asked "loaded
     after close?".
   - P10, loaded once on 10-16 after its 10-07 close, passed that check while the source kept
     adding and re-approving lines for weeks.
4. **AI Chat was told data refreshed daily.**
   - The financial gate described the refresh schedule as `daily 07:00 America/Chicago`.
   - It had only a single global age warning; nothing per period showed that a closed period's
     figures were stale.

**What was not the cause:**
- **Period selection is correct.** It uses the AYG fiscal calendar (`ayg_business_periods`), not
  calendar months, and covers the last 42 days daily plus every elapsed period of the current
  and previous FY on Mondays.
- **Credentials and connectivity work.** `/etc/laynes/r365.env` is used by the read-only
  comparisons; 52 GET requests took 7.9 s.
- **Overlap prevention exists** (flock).
- **Failures were already transactional:** each period is one DB transaction, and schema or
  reconciliation errors roll back.

## Synchronisation (existing pipeline, now installable and safe)

| When | What | Mechanism |
|---|---|---|
| Daily 07:00 America/Chicago (12:00 UTC in CDT, 13:00 in CST), ±2 min | Chart of accounts; the current period; every period whose end is within the last 42 days | `r365-financial-ingest.timer`, `scheduled_periods()` |
| Mondays, same time | Every elapsed period of the current and previous FY (weekly revalidation, after the source's Monday 05:30 repair) | `scheduled_periods()` (`REPAIR_WEEKDAY`) |
| Period close | Automatic: the just-closed period stays in the daily set for 42 days (> the source's 35-day correction window), then is revalidated weekly | the same |
| Missed run | `Persistent=true` catches up after downtime; the monitor raises `scheduled_run_missed` after 36 h | timer + monitor |
| Overlap | A second run exits 75 without touching anything | flock on `/var/lib/laynes/r365-financial/state/ingest.lock` |
| Retries | Bounded HTTP retries per request (`MAX_ATTEMPTS`); a failed target is recorded FAILED and the others continue | orchestrator |
| Load | ~15 GET requests on a normal day, ~150 on Mondays; `Nice=10`, idle I/O, `MemoryMax=600M` | unit |

The schedule doesn't overlap HME (11:32 and 16:17 UTC) or Revel (15:00 UTC).

## Financial integrity (unchanged checks plus one new guard)

Before a period is written, the existing checks still apply:
- schema validation;
- the source's echoed filters;
- no truncated or paginated summary;
- summary totals reconciled with GL line detail per bucket;
- mapping checks for unmapped locations and unaccounted stores;
- duplicate line IDs refused.

Each period is replaced in **one transaction**, and every run row is kept. Additions, updates
and deletions are counted in the run row.

**New: deletion safety (`r365_financial_load.deletion_decision`).**
- Rows the source no longer reports are deleted **only when the source reports the period
  COMPLETE**.
- On a PARTIAL response the write is upsert-only, and the deferred deletions are recorded in
  the run's `reconciliation.deletion_policy`.
- Even on a COMPLETE response, a refresh **fails the target** and rolls back the whole period
  when, for any table's rows in the period, it would:
  - **empty the scope**: every existing row gone and nothing returned (any size, even 1 row);
  - delete a **near-total** share: more than 80% of a scope of 2+ rows, even if replacements
    were returned (a wholesale re-key is suspicious);
  - delete more than `max(5, 25%)` of the scope.
- An empty scope (no rows yet) has nothing to delete and loads normally.
- That stops a truncated but self-consistent response from wiping a period, including a small
  one (the earlier `max(50, 25%)` let a table of 50 rows or fewer be emptied).
- The known P11 changes pass unchanged: 449 of 4,279 transaction lines (10.5%), 1 of 5
  candidate rows, 1 of 413 account_period rows.
- **Intentional mass deletion** (for example the source really removed a whole period):
  re-run that one period with `r365_financial_ingest.py --period FY P --allow-mass-delete`,
  after checking the dry run. The flag requires `--period`, never applies to the scheduled
  run, and is **ignored on a PARTIAL source** (deletions stay deferred). Every other check
  (schema, reconciliation, mapping, duplicates) still applies, and the run records
  `deletion_policy.mass_delete_override=true`.
- The limits are set by `R365_FIN_DELETION_MAX_FRACTION` (0.25), `R365_FIN_DELETION_MIN_ROWS`
  (5) and `R365_FIN_DELETION_NEAR_TOTAL` (0.8).
- Lines moved to another period are not duplicated: the transaction key is the source line ID,
  and the other period's upsert moves the row.

**Re-issued transactions (fix of 2026-12-03, FY2026 P12).**
- **What R365 does:** when a journal entry is edited or re-saved, R365 gives its lines **new
  line IDs**. The source server already replaces a transaction's lines by transaction ID.
- **The defect:** while a period was open (a PARTIAL source), this loader deferred *every*
  deletion, so each re-issue left the old lines behind. P12 piled up 752 → 5,271 superseded
  lines over seven daily refreshes (approved COGS journal entries, re-saved daily by R365 for
  a rolling window). The P12 line-level drill-down counted them repeatedly, and on the first
  COMPLETE pull after close the accumulated removal (6,045 of 18,632) exceeded the bound, so
  run 92 failed with RECONCILIATION (fail-closed; nothing written).
- **Upstream contract** (repo `r365-weekly-report` at `12102ea`, read 2026-12-03):
  - **What R365 sends:** each transaction comes with its `details` array embedded, so a
    transaction is never split across R365 pages.
  - **What the source keeps:** `transformTransaction` keeps every line of an expense-type
    account. A line with no GL account is dropped only on an Unapproved transaction (a
    draft).
  - **One commit per location:** `ingestRange` writes each (location, range) chunk in **one**
    database transaction. `upsertLines` inserts the new lines and deletes the transaction's
    other lines (by `transactionId`) in the same commit, so the source table never holds a
    half-replaced transaction.
  - **Every write is bracketed by a run:** all writes of GL lines (DAILY, REPAIR, BACKFILL,
    and the self-healing REPAIR, `origin=HEAL`) go through `trackRun`. It inserts a
    `RUNNING` run row before the first write and finishes it afterwards. The summary's
    `sync` block reports the newest run (`lastRunAt`, `lastRunStatus`, `lastRunMode`)
    and `lastSuccessfulSyncAt`. The only writer outside a run is the manual
    `node financial.js recompute-periods` (re-derives fiscal labels after a calendar edit).
  - **No snapshot across pages:** `/financial/expenses` filters
    `account_type IN (expense types)` and orders by
    `(accounting_date, location, line id)`, a unique total order. It paginates with
    `LIMIT/OFFSET`, and `total` comes from a separate `COUNT(*)`. Each request is its own
    statement, so a source write committed *between* our page requests can shift offsets
    and skip lines, including some lines of one transaction. The total-steady,
    count-equals-total and no-duplicate checks do not catch every such shift. The
    summary-vs-detail reconciliation covers only approved, non-zero amounts.
- **Three safeguards make each transaction in a response its complete current line set:**
  1. **Stable read (`check_source_quiescent`; `r365_financial_ingest`, period and history
     targets).** The source's `sync` block is read in the target's first summary request,
     and again after the last detail page. Any difference in `lastRunAt`, `lastRunStatus`,
     `lastRunMode` or `lastSuccessfulSyncAt`, a run `RUNNING`, or a missing sync block
     fails the target with **`SOURCE_SYNCING`**, and nothing is written. Equal blocks with
     no run in progress mean no source write started, ran or finished during the read. By
     the contract above, every page then saw the same committed state, and each
     transaction's lines in the response are its complete current set. The source
     finishes its 06:00 Chicago run in seconds; our pull is at 07:00.
  2. **Whole re-issue only (`split_superseded`).** A transaction counts as **re-issued**
     only when it is in the response and **none** of its incoming line IDs is already
     stored for it. On production P12, every one of 261 re-issued transactions replaced
     all of its line IDs. Only then are its stored lines **superseded** and removed, on any
     refresh, open or closed. A transaction whose response lines **overlap** its stored
     lines but miss some (a subset, or kept IDs plus new IDs) is never treated as
     superseded. Its missing lines stay under the ordinary policy below, because a partial
     read and a genuine line removal cannot be told apart. Even a partially read
     *whole* re-issue removes only lines that are no longer current: every stored line of
     that transaction is an old version.
  3. **Ordinary policy for everything else.** This covers transactions absent from the
     response and the missing lines of overlapping transactions: deferred on PARTIAL; on
     COMPLETE, bounded (`max(5, 25%)`, never empty, never near-total), with
     `--allow-mass-delete` the only override. The bound is computed on the scope without
     the superseded lines.
- **Identity:** the source transaction ID and line IDs only, never amounts, dates, accounts
  or locations. Statuses come from the source line.
- **Period scope:** the scope is the period, so a transaction re-dated into the next period
  never removes the earlier period's lines. That earlier period treats them as missing.
- **Audit evidence is mandatory on every deletion path:**
  - `write_period` and `write_history` take a **required** keyword-only `evidence`
    writer; omitting it is a `TypeError`. `_replace` takes a **required** `capture` list
    and refuses any deletion without it.
  - Every row deleted from **any** table (transaction lines, period expense, candidate
    expense, account-period) is snapshotted in full first, as exact JSON
    `{"table", "row"}`. It is written by the orchestrator's writer to
    `/var/lib/laynes/r365-financial/raw/<target>/run-<id>-<UTC>-deleted-lines.json.gz`
    (root 0600) before the run row is finished.
  - No writer, a writer returning no path, or a write error fails the target, and the
    period rolls back.
  - Scheduled, manual `--period` and `--backfill` runs all use `ingest_period` /
    `ingest_history`, which always pass the writer. `write_accounts` never deletes.
  - The run records `transaction_reissue` (`superseded_lines_removed`,
    `superseded_transactions`, `missing_transaction_lines_removed`,
    `deleted_rows_archived`, `deleted_lines_evidence`).
- **Effect on figures:** verified categories come from the source summary, and local
  categories from approved lines of their mapped accounts. A superseded line of an unmapped
  account (the P12 case: 4500/5000/5500/7025/8000 accounts) changes **no** category total;
  it only removes over-counting from the line-level drill-down.

## One shared freshness rule: `r365_financial_freshness.period_refresh_state()`

| State | Meaning | What AI Chat and MCP are told |
|---|---|---|
| FINAL | closed, with a COMPLETE, reconciled load on or after the 42-day correction window's last day | nothing extra |
| PROVISIONAL | the current period refreshed within 30 h, or a closed period inside its window refreshed within 30 h | "label the figures provisional; they can still change" |
| STALE | loaded before close; the window refresh is overdue; never re-pulled after the window; or the current period's last load is older than 30 h | "NOT current; give the last load date; never present as final" |
| UNVERIFIED | never loaded; reconciliation failed **or unknown**; the latest refresh failed (open **or** closed period); or a closed period's source is incomplete **or of unknown status** | "do not present as verified" |

**Fail closed.** Nothing is FINAL or PROVISIONAL without `reconciliation_ok = true`, and a
closed period is never FINAL or PROVISIONAL without a confirmed COMPLETE source. A failed
latest refresh is checked before anything else, so a current period that loaded fine earlier
shows the failure, not PROVISIONAL. A PARTIAL source is expected for the **current** period
and is not a defect; for a **closed** period it is UNVERIFIED.

**AI Chat and MCP:**
- `chat_sql._r365_fin_block` adds `refresh_state`, `refresh_state_reason` and `loaded_at` to
  each period in scope.
- `_r365_fin_gate` adds a warning per non-FINAL period. It never blocks, so the trust gate is
  unchanged.
- `r365_fin_result_note` puts the label next to the result rows.
- MCP gets the same through the shared gate. It needs a redeploy of `/opt/laynes-mcp/app`.

## Monitoring (`monitoring/checks/r365.py: financial`)

| Result | Detects |
|---|---|
| `scheduled_ingest` | timer missing or disabled (`scheduled_ingest_missing`), inactive, no successful scheduled run in 36 h (`scheduled_run_missed`), failed targets in 36 h (`scheduled_run_failed`) |
| `period_coverage` | the shared rule, per period: `missing_ingestion`, `stale_after_close`, `refresh_overdue`, `not_refreshed_after_repair_window`, `current_period_stale`, `refresh_failed`, `source_incomplete`, `source_status_unknown`, `reconciliation_failed`, `reconciliation_unknown` (HIGH), `source_changed_final_period` (a scheduled refresh changed rows of a FINAL period). PROVISIONAL and FINAL are OK, so an incident resolves once the sync catches up. |
| `period_source_sync` | the **source server's** own freshness flag, kept separate from our latest local load. Evidence carries `source_freshness` and `last_load` separately. |

**Dashboard freshness ("Last sync" for R365 financial, fixed 2026-12-03).**
- A scheduled run is one **batch**: accounts plus every targeted period, sharing `batch_id`.
  Freshness is judged per batch, never per target row.
- **The old behaviour:** the newest successful *target* was shown as the last sync. On
  2026-12-03 the P12 target failed while the accounts, P11 and P13 targets succeeded, so the
  failed run appeared as a success at 13:01:24.
- `source_status.last_success_at` (the dashboard's "Last sync") is now the **last successful
  refresh**: the newest batch with no FAILED or RUNNING target.
- `source_status.detail` keeps the separate facts:
  - `last_attempted_refresh`: `started_at`, `completed_at`, `outcome` (one of
    `COMPLETE_VERIFIED`, `SUCCEEDED_INCOMPLETE`, `FAILED`, `RUNNING`) and `failed_targets`,
    e.g. `["FY2026-P12 RECONCILIATION"]`;
  - `last_successful_refresh_at`;
  - `last_complete_verified_refresh_at`: no failed target, every period target reconciled,
    and COMPLETE, or PARTIAL only because that period was still open when the batch ran;
  - `current_period`: the shared refresh state, the last load, and `source_reported` (the
    source's own `data_status`, `last_sync_at` and `sync_stale`).
- `scheduled_run_missed` ("no successful scheduled run in 36 h") now uses the batch rule, so
  a batch with a failed target no longer counts as a success. The
  `scheduled_run_failed` rule (any failed target in 36 h) is unchanged.

Expected incidents on today's data once deployed:
- `scheduled_ingest_missing` (HIGH), until the timer is installed;
- P10 `not_refreshed_after_repair_window`;
- P11 `stale_after_close`;
- P12 `missing_ingestion` (the current period has never been loaded).

All of these are genuine.

## Deploy (each step needs approval)

1. Merge the PR into `sidebar-redesign`.
2. **Code:**
   - move the release checkout to the merge commit, after recording the current SHA for
     rollback;
   - restart `laynes-api` with 0 chat jobs, for the chat labels;
   - redeploy the MCP app (`/opt/laynes-mcp/app`, git-archive) with 0 ask jobs;
   - the monitor picks the change up on its next run.
3. **Install the prerequisite, then the units:**
   ```bash
   # PREREQUISITE (before the unit can ever start): the log directory systemd opens before exec
   install -m 644 $REL/systemd/r365-financial-ingest.tmpfiles.conf /etc/tmpfiles.d/laynes-r365-financial.conf
   systemd-tmpfiles --create /etc/tmpfiles.d/laynes-r365-financial.conf
   stat -c '%n %a %U:%G' /var/lib/laynes/r365-financial/state /var/lib/laynes/r365-financial/logs   # 700 root:root
   install -m 644 $REL/systemd/r365-financial-ingest.service $REL/systemd/r365-financial-ingest.timer /etc/systemd/system/
   systemctl daemon-reload
   systemd-analyze calendar --iterations=2 '*-*-* 07:00:00 America/Chicago'   # 12:00/13:00 UTC
   ```
   Every later release that touches these units re-installs all three files. The tmpfiles file
   is the only thing that creates `logs/`; don't remove it while the unit is installed.
4. **First run (manual, observed),** in a window clear of HME and Revel:
   - `systemctl start r365-financial-ingest.service`;
   - expect P11 and P12 refreshed (P10 too on a Monday);
   - read `r365_financial_ingest_run` and `/var/lib/laynes/r365-financial/logs/financial-ingest.service.log`.
   - **This is the production refresh of the current data.** It is covered by the backup and
     rollback in the 2026-11-25 recovery plan; take that backup first.
5. `systemctl enable --now r365-financial-ingest.timer`.
   - `Persistent=true`: if the timer's stamp
     (`/var/lib/systemd/timers/stamp-r365-financial-ingest.timer`) is older than the most recent
     07:00 Chicago elapse, enabling starts one **catch-up run immediately**. Enable before the
     next elapse after the stamp, or treat the catch-up as the observed first run.

**Rollback:**
- `systemctl disable --now r365-financial-ingest.timer`, remove the two unit files, then
  `daemon-reload`;
- remove `/etc/tmpfiles.d/laynes-r365-financial.conf` only together with the units. Leave
  `/var/lib/laynes/r365-financial/{state,logs}` in place; they hold the lock and the log
  history;
- restore the recorded release SHA;
- data: the scoped P10/P11 rollback from the backup.

## How to confirm next month runs by itself (no manual step)

The next period is FY2026 P13, starting 2026-12-03. P12 closes 2026-12-02.

| By | Expect (read-only queries / dashboard) |
|---|---|
| Every day | `scheduled_ingest` OK; a `trigger='scheduled'` run row for each targeted period |
| 2026-12-03, after 13:00 UTC | a scheduled COMPLETE or PARTIAL run for **FY2026 P13** with no manual action; P13 `refresh_state` PROVISIONAL |
| 2026-12-03 .. 2027-01-13 | P12 re-pulled **daily** after its close (`refresh_state` PROVISIONAL, its monitor result OK) |
| 2027-01-13 (P12 end + 42) | the last daily pull makes P12 **FINAL**; nothing stays STALE |
| Any day | `SELECT max(started_at) FROM r365_financial_ingest_run WHERE trigger = 'scheduled'` is less than 36 h old; otherwise `scheduled_run_missed` (HIGH) is already open |

A missing scheduled run, a STALE period, or a failed target shows up as a monitor incident
within one data-tier run (15 min). Nobody has to remember to look.
