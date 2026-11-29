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
| `updated_date` moved **backwards** | Ella payments 11468686 and 11469645. On 11-29 15:00 UTC Revel returned `updated_date` 01:57/01:59 CT; by 16:52 UTC it returned 22:27 / 00:31 CT (amount unchanged) | The new value is before the watermark |
| Field changed without `updated_date` moving | `customer` on anonymous orders is re-pointed daily | Not compared (not financial); documented only |

The ±0.5% reconciliation tolerance hid the Ella gap, so no incident was raised.

## Flow (per store, after the regular sync)

```
lock (pg_try_advisory_lock(7341, est)) ── busy ──> SKIPPED_LOCKED
  │ mark RUNNING rows of other runs ABANDONED (they wrote nothing)
  │ retry dependents of earlier REPAIRING / PARTIAL rows (bounded)
  │ regular orders/payments sync failed this run ──> SKIPPED_PRIMARY_FAILED
  ▼
RUNNING ── fetch Orders + Payments by created_date (order_by=id), prove complete
  │          not provable / fetch error / linked-order lookup error ──> SOURCE_INCOMPLETE (nothing written)
  ▼
compare (fields reconciliation depends on) + resolve each differing payment's order
  │          > REVEL_COMPLETENESS_MAX_REPAIRS ──> BLOCKED_MASS_DIFFERENCE (nothing written)
  │          no differences ──> VERIFIED (or NEEDS_REVIEW, see below)
  ▼
ONE transaction: upsert differing orders/payments + queue feature dates + state REPAIRING
  ▼
items/modifiers/history for repaired orders; prove every repaired order with money has items
  │          failure ──> PARTIAL (pending ids durable; next run retries)
  ▼
re-read written rows, re-diff against source ──> VERIFIED, or NEEDS_REVIEW
```

**NEEDS_REVIEW**:
- local rows absent from the source window (reported, never deleted);
- payments whose order cannot be resolved (not written);
- payments moved to another order upstream (the canonical upsert never rewrites `order_id`);
- a residual difference after repair.

### Source completeness proof (`check_complete`)

`pipeline.fetch_all_pages` gained an optional, observer-only `meta_out`. The return value,
requests and stop rules are unchanged, and every existing caller leaves it unset.

The sweep accepts a fetch only if all of these hold:
- every page reported the same `total_count`;
- the record count equals it;
- no page came back empty before `total_count` was reached;
- every record has an id, with no duplicates.

If `total_count` moves while paging (a store trading), it re-fetches **once** under a new
archive key, then fails closed.

The production trial saw the count move twice while stores were trading. Shepherd moved
once, before the re-fetch existed, and failed closed; its rerun completed. Rosenberg moved on
a later run, re-fetched once and completed.

`fetch_all_pages` itself still returns a partial list when a page comes back empty early.
That is existing behaviour for the regular sync and is out of scope here; the sweep refuses
such a list.

Linked orders outside the window are fetched with `Order?establishment=E&id__in=…` in
single-page batches of 200. The sweep fails closed if the filter is not honoured. A live
probe on 2026-11-29 confirmed the filter works and combines with `establishment`.

## Business dates (existing rules, nothing invented)

| Date | Rule | Used for |
|---|---|---|
| order business date | Chicago date of the **order's** `created_date` (`v_orders_classified`, feature tables) | feature recompute; open-ticket check |
| payment business date | Chicago date of the **payment's** `created_date` (`v_payments_daily_v2`) | reconciliation |

- `feature_dates` are the order dates of repaired orders. They are queued in
  `feature_recompute_queue` (shadow_v2 only) and drained by the existing
  `reprocess_dirty_features_v2.py`. Feature tables read only `orders_v2` and `order_items_v2`,
  so a payment-only repair needs no recompute. Item dates are queued by the existing items sync.
- `reconciliation_dates` are `feature_dates`, plus every repaired payment's date, plus its
  linked order's date. They are recorded in the state row only. Reconciliation is a live view
  (`chat_sql.revel_store_breakdown`), so there is nothing to recompute.
- **Prepaid order:** the payment is days before; the order is dated 03:00 on the pickup day,
  possibly after the window. The order is fetched by id, and both dates are recorded.
- **Midnight crossing:** the order is on D and the payment on D+1. Both are recorded.
- **Refund against an older ticket:** the refund's day, plus the old ticket's day. If the old
  ticket changed, for example zeroed, it is repaired and its date is queued for recompute.
- **Unresolvable order:** the payment is not written and no order date is guessed.

**Limitation:** the monitor's Revel check re-evaluates only `lookback_days = 3` plus days with
an open incident. A repaired payment on an older day is served correctly by AI Chat, because
the verdict is computed live, but no monitor incident reflects it. `reconciliation_dates` is
the evidence a future monitor change could read. That change is proposed in PR #52 and not
done here.

## State table: migration 66

`revel_completeness_sweeps` holds one row per run and store, with:
- status and counts;
- repaired, pending, unresolved and local-only ids;
- `feature_dates` and `reconciliation_dates`;
- `details` (JSON) and `error`.

The migration is additive and has no grants. If it is not applied, the sweep does nothing and
reports `NOT_INSTALLED`.

Useful queries:

```sql
-- latest status per store
SELECT DISTINCT ON (establishment_id) establishment_id, status, started_at, orders_missing,
       orders_stale, payments_missing, payments_stale, repaired_order_ids, repaired_payment_ids, error
FROM revel_completeness_sweeps ORDER BY establishment_id, id DESC;
-- anything needing a person
SELECT * FROM revel_completeness_sweeps
WHERE status IN ('PARTIAL','RETRY_EXHAUSTED','NEEDS_REVIEW','BLOCKED_MASS_DIFFERENCE','SOURCE_INCOMPLETE')
ORDER BY id DESC;
```

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `REVEL_COMPLETENESS_SWEEP_DAYS` | `0` (off) | Trailing Chicago days plus today (to now minus 2 min) |
| `REVEL_COMPLETENESS_MAX_REPAIRS` | `2000` | More differences than this means nothing is written (BLOCKED) |
| `REVEL_COMPLETENESS_MAX_ATTEMPTS` | `3` | Dependent retries per PARTIAL sweep (one per scheduled run), then RETRY_EXHAUSTED |

## Measured cost (read-only production trial, 2026-11-29)

| Scope | API requests | Runtime | Peak RSS |
|---|---|---|---|
| 7 days + today, 12 stores (serial) | 71 (+ re-fetch when a trading store moves) | 368 s | Python 310 MB (process tree incl. Playwright driver 628 MB) |
| 30 days, Rosenberg (largest store) | 75 (incl. 1 re-fetch) | 437 s | Python 523 MB (tree 904 MB) |

- **Regular sync:** 16–22 min at a 1.0–1.3 GB peak (`journalctl`, last 8 runs).
- **Sweep inside the sync:** about +6 min and about +200 MB at the largest store; data is
  released between stores. The sync finishes around 09:25 CT.
- **Next jobs:** the HME retry is at 10:15 CT and the Revel self-heal at 11:30 CT, so nothing
  overlaps. Backup (02:30), loyalty (04:15), HME (05:30) and R365 (07:00) all run earlier.
- **30-day weekly verification for all 12 stores:** estimated 500–600 requests, 45–60 min, and
  about 520 MB for the largest store in a single pass. That is feasible only as a separate,
  memory-limited unit that reads in 7-day slices, at a quiet hour. **Not added** — it needs
  separate approval.

## Pilot (recommended, after review and approval)

1. Apply `migrations/66_revel_completeness_sweep.sql`, then deploy the code with the sweep
   still **off**. Confirm one normal sync.
2. Set `REVEL_COMPLETENESS_SWEEP_DAYS=7` and `REVEL_COMPLETENESS_MAX_REPAIRS=200` in the
   release `.env` for the pilot. The trial found 0–2 genuine differences per store per week,
   so 200 is a wide margin and a far tighter guard than 2000.
3. For a week, review the latest-status query each day. Expect VERIFIED, with occasional
   repairs that each match a Revel record. Investigate any NEEDS_REVIEW or PARTIAL.
4. Then raise the cap if wanted, and decide on the monitor integration (PR #52).

## Rollback

- **Disable:** set `REVEL_COMPLETENESS_SWEEP_DAYS=0` (or remove it). No restart is needed;
  the next scheduled run reads `.env`.
- **Code:** redeploy the previous release SHA. The sweep is the only new caller, and
  `fetch_all_pages(meta_out=None)` is unchanged.
- **Data:** a repair is an upsert of the current Revel record into the v2 tables, the same as
  the regular sync would do. There is no separate data rollback.
  - Any single repair can be traced through `repaired_order_ids` / `repaired_payment_ids` and
    the raw pages under `window_completeness*`.
  - It can be reverted from the raw archive of the earlier run if ever required.
- **Schema:** `DROP TABLE revel_completeness_sweeps;` only after the sweep is disabled.

## Known limitations

- A record Revel never returns for a `created_date` query cannot be found. The sweep proves
  completeness of what the API reports (`total_count`), not of Revel's database.
- Only reconciliation fields are compared. `customer` and other non-financial fields can drift
  (see above).
- Order items, modifiers and history are re-fetched only for repaired orders, and a change to
  an item without an order change is not detected. The existing items self-heal covers
  "money but no items".
- Retries of 429/5xx use the existing fixed 5 s × 3 policy with no Retry-After; a persistent
  error fails the store closed (SOURCE_INCOMPLETE) until the next day.
- No per-store lock exists in the regular sync. The sweep's advisory lock prevents two sweeps
  of one store; the regular sync is serialised by its single systemd oneshot unit.
- Older days changed by a repair are not re-checked by the monitor (lookback 3 days); see
  PR #52.
