# Revel completeness sweep (PR #51)

Status: **implemented, off by default, not deployed.** Enabling it is a separate
approved step (see *Pilot*).

## Root cause it closes

The daily Revel sync (`run.sh` → `pipeline.py` → `sync_updated.run_establishment_updated`,
target `shadow_v2`) selects Orders and Payments by **`updated_date`** window. The
watermark is `sync_state` `orders_v2` / `payments_v2`, with a 48 h overlap. That window can
only find a record whose `updated_date` falls inside it. It misses three observed cases:

| Case | Evidence | Why the window cannot see it |
|---|---|---|
| Record exposed late, `updated_date` unchanged | Ella payment 11433668 and order 19498515 (11-22). Absent or open in the 11-23, 11-24 and 11-25 runs; later present or closed with the same `updated_date` | Its `updated_date` stays at 11-22, which is long before the watermark |
| `updated_date` moved **backwards** | Ella payments 11468686 and 11469645. On 11-29 15:00 UTC Revel returned `updated_date`/`payment_date` 01:57/01:59 CT; from 16:52 UTC it returned 22:27 / 00:31 CT. Amount unchanged; still so at 17:28 UTC | The new value is before the watermark |
| Field changed without `updated_date` moving | `customer` on anonymous orders is re-pointed daily | Not compared (not financial); documented only |

The ±0.5% reconciliation tolerance hid the Ella gap, so no incident was raised.

## Flow (per store, after the regular sync)

```
regular sync of this store failed (orders, payments, items or history) ──> SKIPPED_PRIMARY_FAILED
lock (pg_try_advisory_lock(7341, est)) ── busy ──> SKIPPED_LOCKED
  │ mark RUNNING rows of other runs ABANDONED (they wrote nothing)
  ▼
RUNNING ── fetch Orders + Payments by created_date (order_by=id), prove complete
  │          not provable / fetch error / linked-order lookup error ──> SOURCE_INCOMPLETE (nothing written)
  ▼
compare (fields reconciliation depends on) + resolve each differing payment's order
  │          > REVEL_COMPLETENESS_MAX_REPAIRS ──> BLOCKED_MASS_DIFFERENCE (nothing written)
  │          no differences ──> VERIFIED (or NEEDS_REVIEW, see below)
  ▼
ONE transaction: upsert differing orders/payments + queue feature dates + REPAIRING + event
  ▼
items/modifiers/history for repaired orders ── failure ──> PARTIAL
  ▼
verify_repairs against this run's complete source ──> VERIFIED / PARTIAL / NEEDS_REVIEW
  ▼
retry earlier REPAIRING/PARTIAL rows of this store (bounded):
  dependents ─> fresh read-only re-fetch of exactly the repaired records ─> verify_repairs
```

## When a repair counts as verified (`verify_repairs`)

A repair is **VERIFIED** only if every check below passes. A successful API call or upsert is
never enough on its own.

| Check | Failure goes to |
|---|---|
| Every repaired order and payment is returned by Revel (authoritative source) | NEEDS_REVIEW |
| Every repaired order and payment is present locally | PARTIAL |
| Same establishment, locally and in Revel | NEEDS_REVIEW |
| Same Chicago business date (order or payment `created_date`) | NEEDS_REVIEW |
| No difference on the compared fields (closed, deleted, totals, remaining due, amount, tip, refunded/deleted, payment date, updated date) | PARTIAL |
| Each repaired payment's order is the same in Revel and locally, and present locally | NEEDS_REVIEW |
| No payment whose order could not be resolved | NEEDS_REVIEW |
| Each repaired order with money has items | PARTIAL |
| Every item, modifier and history row the dependent fetch returned is stored | PARTIAL |
| (Retry only) the re-fetch is provably complete | PARTIAL |

Notes on the item, modifier and history checks:
- Modifiers are legitimately absent on about half of paid orders, so their check is "fetched equals
  stored", not "present".
- Over 30 days, 1 in 109,801 paid orders had no history rows in Revel. Such orders are listed in the
  evidence and do not block verification.

**Source for verification:**
- **In the run that repairs:** this run's provably complete fetch.
- **On a retry:** a fresh, bounded, read-only re-fetch of exactly the repaired records —
  `Order?establishment=E&id__in=…` and `Payment?establishment=E&order__in=…`.
  - Each request is a single page and fails closed unless `total_count` equals the rows returned
    and every row belongs to the requested ids.
  - The Payment endpoint refuses `id` filtering; `order__in` was probed live and is checked row by
    row.
  - Re-fetch pages are archived under `window_completeness_verify_<sweep>_a<attempt>_*`.
- **Order of steps:** retries run **after** this run's sweep, so an in-window record whose source
  changed has already been re-repaired before it is re-verified. A change outside the window is
  caught by the re-fetch and keeps the row PARTIAL until exhausted.

**Evidence kept:**
- `details.verification`: the source used, attempt number, counts of orders, payments, items,
  modifiers and history.
- `details.events`: an append-only history of every step (repair, dependents, verify,
  retry_started, retry), with reasons. A later attempt never erases an earlier one.
- `error` holds the latest reason.

## Crash and retry guarantees

| Point of failure | Result |
|---|---|
| Before the repair transaction commits (fetch, compare, any upsert) | Nothing persisted; row stays RUNNING, and the next run marks it ABANDONED and re-diffs |
| Just after commit / during dependents / during verification | Repairs durable; row REPAIRING or PARTIAL with `pending_dependent_order_ids`; the next run retries and re-verifies |
| Retry attempt | Counted durably **before** any work, so a crash mid-retry still uses it; at most `REVEL_COMPLETENESS_MAX_ATTEMPTS`, then RETRY_EXHAUSTED for an operator |
| Same run invoked twice / later runs | Rows of the current run are never retried; a verified row is never retried again; upserts are idempotent |
| Two sweeps of one store at once | The second gets SKIPPED_LOCKED (advisory lock) and fetches nothing |

The sweep never moves a watermark, never edits a source record, and never deletes anything.

## Business dates (existing rules, nothing invented)

| Date | Rule | Used for |
|---|---|---|
| order business date | Chicago date of the **order's** `created_date` (`v_orders_classified`, feature tables) | feature recompute; open-ticket check |
| payment business date | Chicago date of the **payment's** `created_date` (`v_payments_daily_v2`) | reconciliation |

- `feature_dates` are the order dates of repaired orders. They are queued in
  `feature_recompute_queue` (shadow_v2 only). Feature tables read only `orders_v2` and
  `order_items_v2`.
- `reconciliation_dates` are `feature_dates`, plus the dates of repaired payments, plus their
  linked orders' dates. They are recorded only, because reconciliation is a live view.
- **Prepaid order:** the order is fetched by id even when it falls after the window.
- **Refund against an older ticket:** the old ticket is compared too, and repaired and queued if
  it changed.
- **Unresolved order:** the payment is not written, and no order date is guessed.

## Run report

- **Per store:** `report["completeness"]["summary"]` gives the status, missing and stale counts,
  records repaired, awaiting verification, source incomplete, unresolved payments, needs review,
  and retry outcomes.
- **Per run:** `pipeline.py` logs one `COMPLETENESS SWEEP:` line, as a WARNING when any store is not
  VERIFIED or any retry did not verify.
- **Primary contract unchanged:** this never feeds the primary run's failure list. A store can be a
  sync SUCCESS while its completeness is PARTIAL.
- **Notifications:** none are sent.

## State table: migration 66

`revel_completeness_sweeps` is additive, has no grants, and can be applied repeatedly
(`IF NOT EXISTS`; tested twice in a row). If it is missing, the sweep does nothing and reports
`NOT_INSTALLED`.

```sql
-- latest status per store
SELECT DISTINCT ON (establishment_id) establishment_id, status, started_at, orders_missing, orders_stale,
       payments_missing, payments_stale, repaired_order_ids, repaired_payment_ids, error
FROM revel_completeness_sweeps ORDER BY establishment_id, id DESC;
-- anything needing a person
SELECT id, establishment_id, status, attempts, error, details->'events'
FROM revel_completeness_sweeps
WHERE status IN ('PARTIAL','RETRY_EXHAUSTED','NEEDS_REVIEW','BLOCKED_MASS_DIFFERENCE','SOURCE_INCOMPLETE','REPAIRING')
ORDER BY id DESC;
```

## Configuration

| Variable | Default | Proposed pilot |
|---|---|---|
| `REVEL_COMPLETENESS_SWEEP_DAYS` | `0` (off) | `7` (7 Chicago days plus today, to now minus 2 min) |
| `REVEL_COMPLETENESS_MAX_REPAIRS` | `2000` | `200` (larger means BLOCKED, nothing written) |
| `REVEL_COMPLETENESS_MAX_ATTEMPTS` | `3` | `3` |

## Measured cost (read-only production trials, 2026-11-29)

| Scope | API requests | Runtime | Peak RSS |
|---|---|---|---|
| 7 days + today, 12 stores (17:22 UTC, final code) | 74 | 354 s | Python 296 MB (process tree incl. Playwright driver 656 MB) |
| 7 days + today, 12 stores (16:52 UTC, earlier code) | 71 + 9 (Shepherd rerun) | 368 s | Python 310 MB |
| 30 days, Rosenberg (largest store) | 75 (incl. 1 re-fetch) | 437 s | Python 523 MB |
| Retry re-verification (per repaired sweep) | 2 (one Order, one Payment page per 200 ids) | seconds | negligible |

Headroom:
- **Regular sync:** 16–22 min at a 1.0–1.3 GB peak (last 8 runs). The sweep adds about 6 min and
  about 180 MB at the largest store; data is released between stores.
- **Host:** about 2.2 GB available on the 4 GB VPS, so roughly 1.5 GB peak leaves headroom.
- **Schedule:** the sync finishes around 09:25 CT. The next jobs are the HME retry at 10:15 and the
  Revel self-heal at 11:30. Backup (02:30), loyalty (04:15), HME (05:30) and R365 (07:00) run
  earlier, so nothing overlaps.
- **30-day weekly verification:** feasible only as a separate, memory-limited unit in 7-day slices.
  Not added.

## Pilot (after review and approval)

1. Apply `migrations/66_revel_completeness_sweep.sql`, then deploy the code with the sweep
   **off**. Confirm one normal sync, with no `COMPLETENESS SWEEP` line.
2. Add the three pilot values above to the release `.env`. The next 09:00 CT run picks them up;
   no restart is needed.
3. **First week, each morning after the sync (about 09:30 CT):**
   1. `grep "COMPLETENESS SWEEP" /var/log/laynes/run_$(date +%F).log`: 12 stores checked.
   2. Run the latest-status query: expect VERIFIED for every store.
   3. Run the needs-a-person query, and for each row:
      - **PARTIAL:** read `details.events`. It must become VERIFIED within 3 runs.
      - **NEEDS_REVIEW:** inspect the reasons against Revel by hand.
      - **SOURCE_INCOMPLETE:** acceptable once a store; repeated means investigate.
      - **BLOCKED:** stop the pilot (`DAYS=0`) and investigate.
   4. For every repair, spot-check one repaired id against Revel and the raw pages
      (`/var/lib/laynes/raw_revel/*/…/window_completeness*`).
   5. Confirm the run's runtime and memory (`journalctl -u revel-daily-sync | grep Consumed`):
      below 30 min and 1.6 GB.
   6. Confirm reconciliation verdicts did not change unexpectedly: compare the monitor's open
      Revel incidents before and after each repair date.
4. After a clean week, decide whether to keep 200 or raise the cap, and whether to add the monitor
   grant (PR #52).

## Rollback

- **Disable without deleting anything:** set `REVEL_COMPLETENESS_SWEEP_DAYS=0` (or remove it). The
  next run reads `.env` and the sweep returns `{"enabled": false}` before any query. The state
  table and raw archives stay as audit history.
- **Code:** redeploy the previous release SHA. `fetch_all_pages(meta_out=None)` and the primary
  sync are byte-identical to the deployed release.
- **Data:** a repair is an upsert of the current Revel record into the v2 tables, the same as the
  regular sync. Each one is traceable through `repaired_*_ids`, `details.events` and the raw pages.
- **Schema:** `DROP TABLE revel_completeness_sweeps;` only if ever required, after disabling. This
  is not needed for rollback.

## Known limitations

- A record the API never returns cannot be found. Completeness is proven against what the API
  reports (`total_count`), not against Revel's database.
- Only reconciliation fields are compared. `customer` and other non-financial fields can drift.
- A source change to a record **outside** the window after a partial repair cannot be re-repaired
  by the sweep. The retry keeps it PARTIAL and then RETRY_EXHAUSTED for an operator; it is never
  VERIFIED.
- The regular sync's `fetch_all_pages` still returns a partial list on an early empty page. This
  is existing behaviour and out of scope; the sweep refuses such a list.
- 429/5xx use the existing fixed 5 s × 3 retries with no Retry-After handling. A persistent error
  fails the store closed until the next day.
- The monitor re-checks only 3 days (PR #52), and the state table is not yet visible to the
  monitor role (a grant is proposed in PR #52).
