# Data-quality monitoring (Phase 1)

Phase 1 is for **detection and notification only**. The monitor does not:

- repair data or write business tables;
- retry or re-run ingestion jobs;
- start, stop or restart services;
- call a language model.

It reads production state, keeps its own incident history, and tells you:

- which data is failing, and where (source, store, business date);
- why (expected vs actual, category, evidence);
- whether the problem is still active.

## Architecture

```
systemd timers (proposed, not installed)
  laynes-monitor-health   every 5 min ─┐
  laynes-monitor-data     every 15 min ├─> python -m monitoring ...
  laynes-monitor-summary  07:00 Chicago┘        │
                                                 ├─ checks/*  (read-only)
                                                 │    PostgreSQL: read-only, bounded session
                                                 │    systemctl show, HTTP GET, TLS, disk, /proc
                                                 │    MCP usage log (private copy)
                                                 ├─ engine: results -> incidents (dedup)
                                                 ├─ store: /var/lib/laynes/monitor/monitor.db (SQLite)
                                                 └─ notify: outbox -> log (dry-run) | telegram | email
laynes-api  /api/admin/monitoring/*  (super_admin) -> reads monitor.db only
frontend    Admin menu -> "Data monitoring"
```

The monitor runs on its own, not through AI Chat or MCP:

- It is a separate process with separate units.
- Its state lives in its own SQLite file, so a PostgreSQL outage is still
  recorded and reported.
- The dashboard reads only that file; opening the page costs the business
  database nothing.

The monitor reuses one piece of AI Chat code: `chat_sql.revel_store_breakdown`,
imported read-only from the release checkout. That keeps the monitor and AI Chat
from disagreeing about whether a Revel store-day reconciles.

That function normally opens its own connection (`chat_sql._ro_conn`, the
analytics role, with no connect or lock timeout). In the monitor's process only,
`checks/revel.py: monitor_connection` points `_ro_conn` at
`monitoring.pg.connect` for the duration of each call:

- the same SQL and verdict code runs on a monitor session (role
  `laynes_monitor`);
- the session is read-only on the server and verified before the first query;
- it is bounded by connect_timeout 10 s, lock_timeout 2 s, an
  idle-in-transaction timeout of 60 s, and statement_timeout (chat_sql lowers it
  to its own 15 s);
- it is opened and closed per call.

`chat_sql` is not modified, and the ±0.5% tolerance is untouched.

`laynes-api` imports the check registry only for metadata (names, tiers and
sources, to compute dashboard states). It never calls `engine.run_tier` or a
check, so the swap cannot happen in AI Chat's process. A test asserts this. The cost is 1 call per lookback day (3) per hour, about
7 s each, plus one small open-ticket query per failing store.

## Data sources and checks

| Source | Signal (authoritative) | Check | When a day is judged (Chicago) |
|---|---|---|---|
| Revel POS | `sync_state` (orders_v2 / payments_v2 per store) | `revel.freshness`: last success > 26h, or status not success | every 15 min |
| Revel POS | `chat_sql.revel_store_breakdown(D)`: orders vs payments, ±0.5% | `revel.reconciliation` per store and network, last 3 days | D+1 09:45 (after the 09:00 sync); hourly |
| Revel POS | `v_monitor_revel_financial_activity` + `v_monitor_revel_change_tracking` (migration 68: a trigger-maintained change journal per store and business-date pair; no ids, amounts, tenders or users; no grant on any table) + `sync_state` | `revel.reconciliation` **historical rechecks** (see below): older store-days whose journal evidence changed since they were last evaluated (late or changed payment, refund, void, ticket or line item, midnight crossing), re-judged by the same `chat_sql` verdict; `historical_recheck` selection / rechecks / backlog / expired = WARNING | hourly with the reconciliation run; deferred until D+1 09:45 |
| Revel POS | `v_monitor_revel_completeness` (migration 67: status/counts view over the PR #51 `revel_completeness_sweeps`; the monitor has no grant on the table, and the view exposes no raw `error`, `details` JSON or id arrays, only an allowlisted `reason_code` derived from the status, explained with static text) | `revel.completeness`: latest sweep per store; PARTIAL / SOURCE_INCOMPLETE = WARNING, NEEDS_REVIEW / BLOCKED / RETRY_EXHAUSTED = HIGH; VERIFIED (or REPAIRED and verified) = OK; no / stale (> 26 h) / in-progress / skipped sweep = NOT VERIFIED (PENDING, no incident) | every 15 min |
| HME | `hme_ingest_run` (network runs), `v_hme_store_day_trust_llm`, `hme_store_ingest_result` | `hme.days`: day reconciliation plus the 11 VERIFIED stores, last 7 days | settling after D+1 06:30; final after D+1 10:45 (post-retry) |
| R365 ops | `v_r365_completeness_llm`, `r365_store_daily`, `r365_ingest_run`, `systemctl show r365-daily-ingest.timer` | `r365.weekly`: week and per-store 7-day coverage, last 3 weeks (graded weeks only; a due week held only as PROVISIONAL fails as incomplete). **`daily_sync`** (migration 72, see `docs/R365_DAILY_SYNC.md`; judged only once the daily timer is installed): timer disabled/inactive, no daily run in 30 h, latest daily run FAILED, newest loaded day more than 2 days behind yesterday, all WARNING. It carries no business date, so it never moves "latest verified". The source detail reports `latest_verified_week_end` and `latest_provisional_date` separately; the dashboard shows "provisional through" beside "latest verified" | Thu 21:30 for the week ending Wed; daily 06:30 provisional |
| R365 financial | `ayg_business_periods`, `r365_financial_ingest_run`, `systemctl show r365-financial-ingest.timer` | `r365.financial` (see `docs/R365_FINANCIAL_SYNC.md`): **`scheduled_ingest`**: timer missing, disabled or inactive; no successful scheduled run in 36 h (judged per batch: a run with any failed target is not a success); failed targets. Dashboard "Last sync" = last successful batch; the last attempt, last complete+verified refresh and current-period state are reported separately in the source detail. **`period_coverage`**: our copy, per period, via the shared `r365_financial_freshness` rule (FINAL / PROVISIONAL / STALE / UNVERIFIED, which is exactly what AI Chat and MCP are told): never loaded, loaded before close, refresh overdue inside the 42-day correction window, not re-pulled after it, current period stale, refresh failed, source incomplete, not reconciled, source changed a FINAL period. **`period_source_sync`**: the source server's own sync flag, kept apart from our last local load | refresh at most 30 h old; 42-day correction window; schedule gap 36 h; 6-hourly |
| AI Chat | `chat_jobs`, `chat_query_log` (status / error columns only) | `chat.stuck_jobs`, `chat.errors` (failed jobs, provider and SQL errors, trust-gate refusals) | 5 / 15 min |
| MCP | `/healthz`, `usage_log` outcomes | `mcp.health`, `mcp.tool_errors` (errors, auth-failure bursts) | 5 / 15 min |
| Infrastructure | `systemctl show`, public HTTPS, TLS, disk, memory | `services.*`, `infra.*` | 5 / 15 min; TLS 12-hourly |
| Backups | newest dump file (mtime, size, pg_dump header); optional offsite and restore-test status files | `infra.backups`: **freshness only**, never "recoverable" without a recorded restore test | hourly |
| Monitor | `monitor_runs` (SUCCESS only), the monitor timers, the outbox | `monitor.heartbeat` (in both tiers), `monitor.notification_delivery` per channel, per-check crash and per-unit failure incidents | 5 / 15 min |

### Source settling vs accepted exclusions vs genuine failures

| State | Meaning | Incident? | Alert? |
|---|---|---|---|
| `PENDING` | Inside the source's readiness window (Revel before 09:45; HME Trend lag before the 10:15 retry; open fiscal period) | no; an existing one is left as is | no |
| `ACCEPTED` | Configured exclusion (store not open yet, accepted HME date, holiday closure) | resolves any open one | no |
| `FAIL` / WARNING | Real, but not corruption: payment timing, open tickets, chat trust-gate refusals, R365 period not refreshed | yes | dashboard and daily summary only |
| `FAIL` / HIGH, CRITICAL | Genuine failure: unexplained mismatch, missing or stale data, persistent HME mismatch after the retry, service down | yes | immediately |

How HME settles through the day:

1. **Morning run, settling checks only:** a Trend/Outliers mismatch is
   `PENDING`. No alert.
2. **Retry reconciles it:** the result is `OK`. No incident is ever opened.
3. **Still failing after the retry:** it becomes HIGH and alerts once.
4. **Non-settling check failing in the morning** (goal D, row sums): it is a
   WARNING until the retry window, then it is escalated to HIGH.

How a failed HME day is reported (migration 73, see `docs/HME_RECOVERY.md`):

- **No loaded network run for the day:** ONE day-level incident. Its
  category names the failure class: `extract_refused` (with the failed
  validation rule), `login_rejected` (automatic retries stopped),
  `ingestion_failed` (with the extractor's own refusal line, e.g. `MANDATORY
  REPORT FAILED: outliers-client: ...`, or `rc=124 (timed out ...)`) or
  `missing_ingestion`. Its evidence lists every affected
  store and the retry history (`evidence.recovery`). The stores report
  `PENDING` "covered by the day-level incident": no store incident is opened,
  and none already open is closed.
- **Day loaded, one store untrusted:** a store incident for that store only.
  `goal_unverified` reads "HME goal counts do not match Performance Analysis",
  with the counts and the rule. Its figures are stored as PARTIAL and are never
  served by AI Chat or MCP.
- **Automatic recovery** (10:15 retry, 12:45 gap sweep) is shown in
  `evidence.recovery`: attempts, last attempt, and whether it was escalated (the
  title then ends "automatic recovery exhausted"). Incidents resolve only when
  the store-day is VERIFIED, or when the network day reconciles.

### Store closures versus missing data

A store that did not trade produces no Revel orders and no HME cars, exactly
like a store whose data failed to arrive. The monitor therefore never infers a
closure: a no-data store-day stays `FAIL` / HIGH until the business confirms it.

Thanksgiving 2026 (11-26) evidence pattern for a genuine closure, all three
independent: Revel had no orders after the overnight tail (before about 03:00);
no labour shift **started** that day (only carry-over hours from shifts that
began the night before); and the date-filtered HME report returned no rows for
the store, while the other stores returned theirs with the date filter verified.

Once a manager confirms, record it per store and date in `/etc/laynes/monitor.toml`.
The key is the Revel establishment id; all three fields are required (a bare
string is rejected by validation and ignored by the checks):

```toml
[closures.store_days."2026-11-26".26]
reason = "Thanksgiving: closed"
confirmed_by = "<role / name of the manager who confirmed>"
confirmed_at = "2026-11-29T09:00"        # YYYY-MM-DD or YYYY-MM-DDTHH:MM
```

A record is an input, never a verdict. The store-day is `ACCEPTED` only when
the sources also show a genuine absence (`monitoring/checks/closures.py`):

| Gate | HME store-day | Revel store-day |
|---|---|---|
| Verdict that may be excused | `NO_DATA` (status FAILED), or no result at all in a network run that covered the day | `no_data` only |
| Never excused | `NO_ACCESS`, `INGEST_ERROR`, `PARTIAL`, `RECONCILIATION_MISMATCH`, any non-`NO_DATA` result in ANY run for the store-day, no network run at all | `payment_timing`, `open_unpaid_tickets`, mismatch, stale data |
| Revel synced past the date (a REAL order on a later business date) | required | required |
| No REAL Revel order stamped at/after `closures.trading_cutoff_local` (04:00; `pickup_time`, else `created_date`) | required | required |
| No stored HME row for the store-day (trust view, any status) | required | required |

Orders before the cutoff are the previous night's tail (Pasadena 11-26: one order
at 00:36) and are shown as evidence, not as trading. A VERIFIED HME store-day
always reports its figures (`OK`, never `ACCEPTED`); if a closure is on file and
Revel shows trading, it becomes WARNING `closure_contradicted` so the record is
corrected. If the evidence query fails, nothing is accepted. The checks never
write anything and never create zero-value HME rows. Use
`revel.accepted_closed_dates` only when every store was closed.

### HME store-scoped repairs and aged-out incidents

A network run whose reconciliation failed is reconciled by a store-scoped
backfill (`hme_backfill.py --only-store`) only when the repair is **proven** for
every failed check (`_repaired_stores` in `monitoring/checks/hme.py`):

1. Every failed check is a per-store check (`trend_total_cars_matches_pa_total_orders_per_store`,
   `goal_d_matches_pa_threshold`) that lists its stores, and its `observed`
   count equals the number listed. A network-total or row-sum check, or any
   unknown check, keeps the day FAILED.
2. Each listed HME store number has exactly one active VERIFIED mapping.
3. The failed network run itself recorded that store as failed (not SUCCESS/OK).
4. A store-scoped run for the **same business date** whose scope contains the
   **same HME store number** started **after** the failed network run finished,
   and is `succeeded`, `reconciliation_ok`, `freshness_ok`, `tenant_scope_ok`,
   with every check passing, including each originally failed check without
   naming the store.
5. That run's own result for the store is SUCCESS/OK for the same establishment.
6. The figures now stored in `hme_store_daily` were written by that run and
   satisfy the failed condition (Trend cars = PA orders).
7. No later result for the store-day, from any run, is anything but SUCCESS/OK.
8. The store-day is VERIFIED in `v_hme_store_day_trust_llm`.

The day then reports `OK` "reconciled after store-scoped repair", with
`repaired_hme_stores = {store: run_id}` in its evidence. Otherwise the reason it
was not accepted is in `scoped_repair_not_accepted`. Original failed runs and
their audit rows are never changed; a failed dry-run audit row neither helps nor
blocks.

Step 6 needs the monitor role to read four columns of `hme_store_daily`:

```sql
GRANT SELECT (hme_store_number, business_date, run_id, total_orders, total_cars)
  ON hme_store_daily TO <monitor role>;
```

Without the grant, no repair can be proven (the day stays FAILED with
"stored HME figures not readable by the monitor") and every other verdict is
unaffected.

### Revel historical reconciliation rechecks

The regular pass judges the last `revel.lookback_days` (3) closed days, plus every
day with an open Revel incident (up to `recheck_open_max_days`, 35). A payment,
refund, void, ticket or line-item change that reaches our database **later** can
change an **older** day (2026-11-25: refunds at one store against tickets from
11-04..11-22 made three older days fail with no incident).

**Change journal (migration 68).** Neither Revel's timestamps nor our `ingested_at`
can find these changes. A record can arrive late with old Revel timestamps.
`ingested_at` is "last time any sync wrote the row": the upserts set
`ingested_at = NOW()` in an unconditional `ON CONFLICT DO UPDATE`, so thousands of
unchanged rows get it every day.

Statement-level triggers on `orders_v2`, `payments_v2` and `order_items_v2` keep
`revel_financial_change_marks`: one row per store, activity type, order business
date and payment business date, with first/last change time and a change count.
- An INSERT or DELETE always marks.
- An UPDATE marks only if a column the verdict reads changed:
  - orders: totals, created date, deleted, closed, unpaid, remaining due;
  - payments: order, created date, amount, tip, gratuity, deleted, refunded, type;
  - items: order, deleted, voided.
- A re-dated record marks both of its days.
- An unchanged refresh marks nothing.

Every writer is covered (sync, completeness repairs, backfills), because the
database records the change, not the writer. A failing mark never fails the writer:
it is recorded in `revel_financial_change_mark_errors` (SQLSTATE only).

The monitor reads two views and nothing else:
- `v_monitor_revel_financial_activity`: no ids, amounts or users;
- `v_monitor_revel_change_tracking`: triggers enabled, mark failures.

**Durable selection.** Each hourly reconciliation run:

1. Reads the journal **before** the regular pass, for dates between today −
   `historical_max_age_days` (35) − `historical_expired_tail_days` (7) and today.
   This is a few thousand rows a year, read with index scans in about 1 ms.
2. Records, for every store-day the regular pass evaluates, the **signature** of
   its journal rows as read in step 1. It goes in `revel_historical_evidence`, the
   monitor's own SQLite store, written in the same transaction as the results.
3. A store-day is **pending** when its current signature differs from the stored
   one. The change count only grows, so any later change, even one committed with an
   older timestamp, makes it pending. Pending work never "falls out of a window":
   there is no time window.
4. Stores whose `orders_v2` or `payments_v2` sync is failing or stale are **not**
   judged. They are recorded in `skipped_sync` and stay pending.
5. Dates are taken **oldest evidence first** (FIFO, so nothing starves), at most
   `historical_max_dates_per_run` (4, about 6 s each). The rest is the backlog.
6. Each selected date gets one `chat_sql.revel_store_breakdown` call. Results go
   **only** to the stores the journal names, with the same categories, severities
   and ±0.5% tolerance, and no network roll-up. Evidence gains `historical_recheck`
   (activity type, both business dates, count, time) and `accounting_review_required`.
7. A pending store-day that passes the age limit is recorded as **EXPIRED** and
   raised. It is never dropped silently.

Nothing is accepted, netted across days or resolved by this pass. A failing day
opens a **new** incident. Days with an open incident stay on the regular re-check.
An incident resolves only when its own store-day passes.

Network results under `revel:historical_recheck::` (all WARNING):

| qualifier | FAIL when | Clears when |
|---|---|---|
| `selection` | The journal is unreadable (fail closed: nothing older judged), or tracking is incomplete (a trigger missing/disabled, or a mark failure in 7 days; known evidence is still processed) | Readable and complete; mark failures older than 7 days |
| `rechecks` | A selected date failed (date and error class only). It stays pending and is retried next run. | A run completes every selected date |
| `backlog` | Pending evidence older than `historical_backlog_warn_hours` (24). A younger backlog is PENDING (no incident). | The backlog drains |
| `expired` | A changed store-day aged past `historical_max_age_days` before it could be checked (kept 7 days) | `historical_expired_tail_days` after the last expiry |

`source_status["revel_historical"]` holds:
- the range, limits and tracking state;
- each re-checked date with store, state, category, incident (`new` / `existing` /
  `none`), review flag, trigger types and dates;
- backlog dates, failed dates, `skipped_sync` and expired store-days.

Until D+1 09:45 (`ready_after_local`) the pass is deferred: no journal read and no
result. Set `revel.historical_recheck_enabled = false` to return exactly to the old
behaviour.

Known limits:
- Rows changed **before** migration 68 are covered only by its 7-day seed.
- Item changes other than order, deleted or voided (for example price) are not
  marked; they do not change the verdict's item counts.
- Re-running migration 21/25/28 (`v_orders_classified`, which uses `o.*`) is
  unaffected, because no column is added to `orders_v2`.

Open HME incidents older than `hme.lookback_days` are re-checked by the same
verdict code, up to `hme.recheck_open_max_days` (35), so they can resolve on
evidence instead of staying OPEN forever.

## Monitor execution status

Each tier run is a `monitor_runs` row. Its `status` follows the CLI exit code,
and the dashboard shows the same value:

| status | exit | Meaning |
|---|---|---|
| `SUCCESS` | 0 | Every due check ran, and every delivery attempted in this run succeeded. |
| `DEGRADED` | 1 | The pass completed with at least one fault: a check crashed, a SQL check was skipped (PostgreSQL unavailable), or a delivery failed or is retrying. |
| `FAILED` | 2 | The pass itself aborted (store error, bad config). |
| `RUNNING` | — | In progress; if it never finishes, the run hung or was killed. |

Rules:

- `ok = 1` only for `SUCCESS`. `last_run(ok_only=True)` and the heartbeat count
  `SUCCESS` runs only.
- Data-quality failures are incidents, not monitor faults. A pass that finds 20
  failing stores is still `SUCCESS`.
- A check that is not yet due (`min_interval_minutes`) is not counted as a fault.
- Crash-notify (`OnFailure=`) opens one `monitor:unit_failed:<unit>` incident
  per unit. It is deduplicated like any other incident and resolved by that
  tier's next `SUCCESS`.

## Watching the monitor itself

`monitor.heartbeat` runs in both the health tier and the data tier. Each tier
checks the others, and both check the daily summary. It reads only the SQLite
store and `systemctl show`, so it keeps working while PostgreSQL is down.

| Situation | Result |
|---|---|
| Inside the install grace (60 min, or the tier's own limit if larger, from the store's first run) | `PENDING`, no alert |
| Tier never ran after the grace | HIGH `never_ran` |
| No `SUCCESS` within the limit (health 15 min, data 45 min, summary 25 h) | HIGH `monitor_stale`, citing the latest run's status and error |
| A run started more than the limit ago and never finished | HIGH `stalled` |
| Timer missing, disabled or inactive (even if the last run was recent) | HIGH `timer_missing` / `timer_disabled` / `timer_inactive` |
| Tier listed in `monitor.disabled_tiers` | `ACCEPTED` (deliberate; shown, never alerted) |
| Recent `SUCCESS` and the timer is enabled and active | `OK` |

A `DEGRADED` or `FAILED` run never clears a heartbeat incident; only a `SUCCESS`
run does.

## Operational states (dashboard and API)

Every known source is always listed. Having no evidence is never reported as
healthy.

| State | Meaning |
|---|---|
| `HEALTHY` | Fresh successful checks and nothing failing |
| `PENDING` | Only in-window results (the source is not due yet) |
| `DEGRADED` | WARNING incidents, or the latest attempt of a check crashed or was skipped (its incidents frozen) |
| `FAILED` | An open HIGH or CRITICAL incident |
| `UNKNOWN` | The monitor has never completed a check of this source |
| `STALE` | A check's last success is older than 3 of its intervals (data checks: 45 min; Revel reconciliation: 3 h; R365 financial: 18 h) |

Each source row has three states:

- `data_state`: the health of the source data;
- `monitoring_state`: whether the monitor's checks of it are running;
- `state`: the combined value. FAILED wins; otherwise UNKNOWN or STALE override
  any data verdict.

Each source row also reports `last_successful_check_at`,
`oldest_successful_check_at` and `last_attempted_check_at`. `checks[]` gives the
same per check. `monitor` gives the per-tier state, the last success, the last
attempt with its status and error, and the outbox counts.

## Incidents

Monitor-owned SQLite tables:

| Table | What it holds |
|---|---|
| `incidents` | id `INC-YYYYMMDD-XXXXXX`; `dedup_key`; source, check, store_id/name, business_date, qualifier; severity CRITICAL / HIGH / WARNING; status OPEN / ACKNOWLEDGED / RESOLVED; title, category, expected, actual, difference; evidence (JSON); actions (manual steps); first_detected_at, last_checked_at, last_changed_at, check_count; ack and resolution fields |
| `incident_events` | Timeline: OPENED, UPDATED, ESCALATED, DEESCALATED, ACKNOWLEDGED, RESOLVED |
| `latest_results` | Latest state of every evaluated key, including OK, PENDING and ACCEPTED (the per-store grid) |
| `source_status` | Latest successful sync per source |
| `monitor_runs` | Each tier run: status RUNNING / SUCCESS / DEGRADED / FAILED (the heartbeat reads SUCCESS only) |
| `check_runs` | Per-check last attempt, last success, last error, duration |
| `notifications` | The outbox: QUEUED, RETRYING, SENT, DRY_RUN or FAILED, with attempts, next_attempt_at, last_attempt_at, the delivery lease and the last error |

Schema version: `PRAGMA user_version = 2`. The monitor migrates a v1 store in
place; a v1 run marked "ok" but with an error becomes `DEGRADED`, never
`SUCCESS`. The dashboard refuses a store whose version it does not know.

### Deduplication

`dedup_key` = `source:check:store:business_date[:qualifier]`. It is built from
what the problem is, never from what was measured. A partial unique index allows
one active incident per key.

| Re-check result | Effect |
|---|---|
| Unchanged | Only `last_checked_at` and `check_count` change. No alert. |
| Material change, same severity | UPDATED. No alert. |
| Severity rose | ESCALATED. Alerted. |
| OK | RESOLVED. A resolution notice is sent only if the incident had been alerted. |
| Same key fails again after resolution | A new incident; the history is kept. |

Rules that keep the monitor from hiding or inventing problems:

- A key that a check did not evaluate in a run is never touched.
- A crashed check opens a `monitor:check_error` incident and freezes, rather
  than resolves, the incidents it owns.
- If PostgreSQL is down, SQL checks are skipped, not failed. `infra.postgres`
  reports CRITICAL.

A business date that ages out of a check's lookback (for example HME, 7 days)
is no longer re-checked. Its open incident stays open, with an old
`last_checked_at`, because nothing proved the data was fixed. Acknowledge it
with a note once you have decided what to do with that day. To keep checking
those days, widen the lookback.

Notifications are grouped by kind, source, check, date and title. For example,
nine HME stores failing on one day send one message that lists all nine.

## Notifications

- **Default:** channel `log`, with `dry_run = true`. Messages go to the journal
  and the outbox, nothing leaves the host, and channel code is never called.
- **Telegram and e-mail adapters:** credentials come from environment variables
  named in the config. Transport errors are scrubbed of the token or password.
- **Push threshold:** HIGH and above go out immediately. WARNING appears in the
  07:00 daily summary and on the dashboard.
- **Delivery lifecycle:**

  | From | Event | To |
  |---|---|---|
  | `QUEUED` | send succeeds | `SENT` |
  | `QUEUED` | dry-run, or the log channel | `DRY_RUN` (`send()` is never called) |
  | `QUEUED` / `RETRYING` | send fails, attempts remain | `RETRYING`, `next_attempt_at` = now + backoff |
  | `RETRYING` | send fails, attempts exhausted | `FAILED` (permanent) |
  | any | unknown channel | `FAILED` at once (a config error is not transient) |

  - Backoff is 60 s × 2ⁿ⁻¹, capped at 1 h: 1, 2, 4 and 8 min between the 5
    attempts. A row is never attempted before its `next_attempt_at`.
  - The state is durable in SQLite. A restart continues where it stopped.
  - Delivery is leased. A process claims due rows with one atomic UPDATE (5 min
    lease) and may record an outcome only while it holds the lease. Concurrent
    tiers, the summary and crash-notify therefore never send the same row twice.
    A sender that dies mid-send loses the lease and the row becomes due again: at
    least once, never silently dropped.
  - Telegram counts as sent only on HTTP 200 with `ok: true`. E-mail counts as
    sent only if SMTP accepted every recipient. Anything else is a failure.
  - Any failed or retrying attempt makes the run `DEGRADED` (exit 1).
  - `monitor:notification_delivery:<channel>` reports a permanent failure
    (HIGH), retries in progress (WARNING), or messages queued for over 30 min
    with no attempt (HIGH).
    - It clears only when a later message on that channel is actually `SENT`.
    - It alerts through the other channels when one exists, never through the
      failing one.
- **Detecting failures from outside:** the monitor cannot reliably report its own
  total failure. The design leaves that to an external dead-man check, for
  example n8n, that polls the read-only status API (`docs/MONITORING_API.md`). It
  alerts when the API is unreachable, `monitor.state` is not `HEALTHY`, or a
  tier's `last_success_at` is too old. Until then, systemd `OnFailure=` is the
  local path.
- **Message format:**

```
Laynes Intelligence — HIGH

Store: LCF Missouri City
Source: Revel POS
Date: 2026-11-22
Issue: Sales reconciliation mismatch (unexplained)
Difference: +5.42%
Status: OPEN
Incident: INC-20261125-1A2B3C

Recommended action: Compare orders vs payments for the store-day ...
```

Messages are built only from monitor-generated fields. They never contain
credentials, customer data, chat questions or answers, or raw rows.

## Dashboard

The dashboard is reached from the admin menu: **Data monitoring**. From top to
bottom (layout and rules: `docs/MONITORING_DASHBOARD.md`):

> **Revel dimensions (PR #52).** The Revel column of Store health shows three separate
> things:
> - **technical sync health:** SYNC HEALTHY / DEGRADED / FAILED / UNKNOWN, from
>   connectivity and freshness only;
> - **the latest completeness sweep:** VERIFIED, REPAIRED — VERIFIED, PARTIAL, NEEDS
>   REVIEW, RETRY EXHAUSTED, SOURCE INCOMPLETE or NOT VERIFIED;
> - **open issues:** a severity-coloured count of open financial and business
>   incidents.
>
> A **Revel overview** strip above the table counts:
> - sync-healthy stores;
> - verified stores (with the sweep time);
> - open financial exceptions;
> - open business exceptions.
>
> Clicking a Revel cell opens its details:
> - sync timestamps;
> - sweep window, run id, last verification, repaired and pending counts;
> - the reconciliation status;
> - each open incident, which links to its detail.
>
> A healthy integration is never shown as financially reconciled, and no incident is
> hidden or resolved by this view. The legacy source/cell `state` in the API is unchanged.

- **Summary.**
  - Overall state, with **business-data** health and **monitoring** health shown
    separately. The overall state is the worse of the two, so stale or missing
    checks are never shown as HEALTHY.
  - Unresolved incident and issue counts, split into new and acknowledged.
  - Affected locations.
  - Last successful monitor run.
  - Revel, HME and R365 freshness.
- **Data sources: loaded vs verified.** For each source:
  - last sync;
  - expected by now: the date due under the readiness schedule, with its results or
    "not evaluated yet";
  - latest evaluated date or period, which is not proof of ingestion;
  - latest date or period with a full verdict, with its counts;
  - latest fully verified date or period;
  - the monitor's last check;
  - whether a scheduled retry is pending.
- **Store health.** Each store's Revel, HME and R365 state:
  - HEALTHY, PENDING, DEGRADED, FAILED, UNKNOWN or STALE;
  - **N/A** only where the source's own store mapping excludes the store; a mapped
    store with no evidence, or any store while the mapping is not yet known, is
    UNKNOWN or STALE;
  - an unresolved incident on any date takes precedence;
  - clicking a store filters the incidents.
- **Incidents.**
  - Grouped by source; related incidents shown as one expandable issue. Example:
    the HME network reconciliation failure for a day plus its store-days.
  - Filters: status, source, severity, store, business date, and search.
    - Counts show matching records only.
    - A network-level parent shown for context is labelled "context" and
      counted separately.
  - Priority sort puts unresolved CRITICAL and HIGH first.
  - Notification outbox, including dry-run messages.
- **Detail.**
  - A plain-English summary, location and business date.
  - Expected vs actual, and the difference.
  - Likely cause, only for categories derived from recorded evidence.
  - Recommended investigation steps, first detected and last checked times, and
    a timeline.
  - Technical evidence, collapsed by default.
  - Acknowledge, with a note.

Grouping is presentation only: every incident keeps its own ID, status and
history, and acknowledging never changes a verdict or resolves anything.

Access is enforced on the server:

- every `/api/admin/monitoring/*` route requires a session (401 otherwise) and
  role `super_admin` (403 otherwise);
- the page is part of the authenticated app, behind the existing login.

Storage access:

- The store is `/var/lib/laynes/monitor/monitor.db`: mode 0640 in a 0750
  directory, owner root. The -wal and -shm files take the database file's mode,
  and the units set `UMask=0027`.
- Dashboard GETs open it with SQLite `mode=ro`: no schema creation, migration or
  PRAGMA writes. A test checks that the file is byte-identical after the GETs.
- Acknowledge opens it read-write but cannot create or migrate anything, and runs
  only `Store.acknowledge`.
- A missing, locked, corrupt or wrong-version store returns 503, never an empty
  all-clear.
- The page says explicitly when "no unresolved incidents" is not an all-clear
  because the monitor itself is not `HEALTHY`.
- API reference: `docs/MONITORING_API.md`.

## Running it

```
python -m monitoring run --tier health|data    # one pass; exit 0 SUCCESS / 1 DEGRADED / 2 FAILED
python -m monitoring summary                   # daily readiness summary (same exit codes)
python -m monitoring status [--json]
python -m monitoring ack INC-... --by you@example.com --note "..."
```

Deployment, rollback and the notification go-live plan are in
`deploy/monitoring/README.md`.
