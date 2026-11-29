# Proposal: separate Revel integration health from business exceptions

Status: **IMPLEMENTED for the dashboard** in PR `feature/monitoring-status-separation`
(`monitoring/axes.py`, `revel.completeness`, migration 67). Nothing here changes a verdict,
a severity, the ±0.5% tolerance, or what AI Chat and MCP are allowed to serve. The
`chat_sql` historical `stale_data` fix and the lookback extension remain separate,
unimplemented proposals.

## Problem

The dashboard derives a single state per source (`monitoring/summary.py`,
`overview()`):

- any open HIGH or CRITICAL incident makes the source **FAILED**;
- any open WARNING makes it **DEGRADED**.

For Revel, the open incidents at the start of the 2026-11-29 audit (12:43 UTC)
were as follows. The 15:00 sync later added two payment-timing days for 11-28.

| Count | Incident type | What it means |
|---:|---|---|
| 8 | `payment_timing` (WARNING) | prepaid orders, midnight crossings, refunds of old tickets |
| 1 | `open_unpaid_tickets` (WARNING) | one ticket still open in Revel |
| 2 | `no_data` (HIGH) | two stores with no trading on Thanksgiving |

The same day, a record-level audit compared 60,000+ Revel orders and payments
for 11-22 → 11-28 with PostgreSQL. It found the API and sync working, with one
late-visible record (recovered the same day with the existing backfill tools; the completeness sweep PR prevents a recurrence). Yet the Revel tile
read **FAILED**. A reader cannot tell "the integration is broken" from "the
integration is fine and the business has four days to explain".

## Proposed axes (each shown separately)

| Axis | Question | Evidence (already collected, or by the sweep PR) | Statuses |
|---|---|---|---|
| 1. API connectivity | Did the last run reach Revel and finish every store? | `sync_state.status`, run log verdict (auth / HTTP / zero-row gates) | **SYNC HEALTHY** / **SYNC FAILED** |
| 2. Sync completeness | Does PostgreSQL hold the same records Revel does? | latest `revel_completeness_sweeps` row per store (PR #51, migration 66) | **COMPLETE** / **REPAIRED** (late records fetched and verified) / **DATA MISSING** / **NOT VERIFIED** |
| 3. Freshness | Is the newest synced window recent enough? | `revel.freshness` (sync `window_end` age) | **FRESH** / **STALE** / **PENDING** (before the daily window) |
| 4. Financial reconciliation | Do orders and payments agree for the store-day? | `chat_sql.revel_store_breakdown` (unchanged) | **RECONCILED** / **PAYMENT TIMING REVIEW** / **OPEN TICKET** / **MISMATCH** |
| 5. Business exceptions | Is a no-data day explained? | `closures.store_days` plus closure evidence (PR #47) | **CONFIRMED CLOSED** / **NO DATA – UNCONFIRMED** |

The source tile's headline becomes the worst of axes 1–3 (**integration
health**). Axes 4–5 are a separate, always-visible counter: "**N
reconciliation exceptions need review**". Neither hides the other.

A healthy integration headline is **not** a financial statement. Axis 4 is the
only place reconciliation appears. Its statuses mean exactly what the existing
verdict says:

- **RECONCILED** is shown only for a store-day that passes the existing ±0.5% rule.
- **PAYMENT TIMING REVIEW** is a failing store-day. It is never shown as
  RECONCILED, green or "explained". That could change only through an
  accounting-approved rule (the PR #49 proposal), which is out of scope here.

### Axis 2 statuses from the sweep (PR #51)

| Latest sweep status for the store | Axis 2 |
|---|---|
| `VERIFIED`, nothing repaired | COMPLETE |
| `VERIFIED` after repairs (`repaired_*_ids` not empty) | REPAIRED |
| `PARTIAL`, `RETRY_EXHAUSTED`, `NEEDS_REVIEW` | DATA MISSING |
| `SOURCE_INCOMPLETE`, `BLOCKED_MASS_DIFFERENCE`, `SKIPPED_*`, `ABANDONED`, no row, or sweep disabled | NOT VERIFIED |

NOT VERIFIED is never shown as COMPLETE. The headline treats it as neutral, not
failed, because the regular sync may be perfectly healthy. The monitor role needs
a read-only `SELECT` grant on `revel_completeness_sweeps`, which requires its
own small migration and approval.

## Mapping of today's verdicts (severities unchanged)

| Current category | Axis | Proposed label | Severity (unchanged) | AI Chat / MCP (unchanged) |
|---|---|---|---|---|
| sync failed / auth / zero-row gate | 1 | SYNC FAILED | HIGH / CRITICAL | store-days not served |
| `revel.freshness` stale | 3 | STALE | HIGH | not served |
| sweep `PARTIAL` / `RETRY_EXHAUSTED` / `NEEDS_REVIEW` (new check, to be approved) | 2 | DATA MISSING | HIGH | the store-day's own reconciliation verdict still decides |
| sweep `VERIFIED` after repairs | 2 | REPAIRED | info (no incident) | served only if axis 4 passes; REPAIRED never implies reconciled |
| `missing_ingestion` (orders without items) | 2 | DATA MISSING | HIGH | not served |
| `payment_timing` | 4 | PAYMENT TIMING REVIEW | WARNING | not served (withheld) |
| `open_unpaid_tickets` | 4 | OPEN TICKET | WARNING | not served |
| `reconciliation_mismatch` | 4 | MISMATCH | HIGH | not served |
| `no_data` + confirmed closure + evidence | 5 | CONFIRMED CLOSED | ACCEPTED | nothing to serve |
| `no_data` unconfirmed | 5 | NO DATA – UNCONFIRMED | HIGH | not served |
| chat_sql `stale_data` on a historical day | see below | — | — | — |
| before the daily window | 3 | PENDING | — | — |

## Known misclassification to fix separately

`chat_sql` assigns `stale_data` when a store's **newest order** is older than
`FRESHNESS_MAX_LAG_HOURS`. It evaluates this for every historical day. A store
closed for a holiday therefore made all its recent days fail as `stale_data`
until it traded again: 25 incidents opened and auto-resolved on 11-27/28.

Freshness belongs to axis 3, measured from the sync window, not from the last
sale. The fix is a `chat_sql` verdict change and needs its own review, because
AI Chat uses the same verdict.

## Known coverage gap: retroactive changes to older days

`[revel] lookback_days = 3` re-checks only the last three closed days plus
days with an open incident. A refund or void dated today against an older
ticket zeroes that ticket, which changes the older day's reconciliation.
That day is never re-checked.

Evidence from 2026-11-29: refunds entered at Shepherd on 11-25 against
tickets from 11-04 to 11-23 now make Shepherd 11-09, 11-18 and 11-19 fail
the existing ±0.5% rule. No incident exists for them. AI Chat is still safe,
because it recomputes the verdict live and withholds those days, but the
dashboard never shows them.

Proposed fix, separate and to be approved: extend the Revel lookback to the
dates of any ticket refunded or voided in the lookback window. Do not widen
the whole window. This is detection only; the tolerance does not change.

## What does NOT change

- The ±0.5% tolerance and every existing verdict.
- What AI Chat and MCP may serve. A store-day that fails reconciliation stays withheld whatever the axis display says. No AI Chat, MCP, `chat_sql` or trust-gate code is part of this proposal.
- No payment mismatch is labelled financially reconciled without an accounting decision.
- Incident creation, severities and notifications.

## Implementation sketch (after approval)

1. `summary.overview()`: add `axes` per source. This is additive: existing keys and `state` are kept, so old clients are unaffected.
2. Frontend: show the headline from axes 1–3 and an exceptions counter from 4–5.
3. Axis 2 reads the latest `revel_completeness_sweeps` row per store. That table is persisted by PR #51 and needs a monitor `SELECT` grant. Without a row (sweep off), axis 2 shows NOT VERIFIED, never COMPLETE.
4. Tests:
   - a payment-timing-only state shows integration **SYNC HEALTHY** with 8 exceptions;
   - a sync failure shows **SYNC FAILED** whatever the reconciliation state;
   - `no_data` with no closure stays HIGH;
   - axis 2 without sweep evidence is NOT VERIFIED;
   - a PAYMENT TIMING REVIEW store-day is never rendered as RECONCILED, whatever the other axes say;
   - AI Chat and MCP responses for a failing store-day are byte-identical before and after.

## Decisions needed

1. Approve the five axes and the labels.
2. Should the tile headline exclude axes 4–5 (recommended), or show the worse of the two groups?
3. Approve fixing the `chat_sql` historical `stale_data` rule as a separate PR.
4. Approve a read-only monitor grant on `revel_completeness_sweeps` once PR #51 is deployed.
