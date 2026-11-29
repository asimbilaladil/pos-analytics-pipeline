# Proposal: an accounting rule for cross-day Revel payment timing

Status: **PROPOSAL. Needs accounting approval before any code.** Nothing here
changes behaviour. The ±0.5% reconciliation tolerance is not changed, and no
payment date, ticket or source record is modified.

## Problem

`chat_sql.revel_store_breakdown` (the verdict AI Chat, MCP and the monitor
share) compares a store-day's REAL order totals with the payments **dated** that
Chicago business day. When the gap exceeds ±0.5% but the payments **linked to
that day's orders** agree with the orders within tolerance, the store-day is
classed `payment_timing`. The store-day stays failed, so AI Chat withholds its
figures, and the monitor keeps a WARNING incident open. The incident cannot
resolve, because the timing never changes after the fact.

On 2026-11-29, 7 of the 11 open Revel incidents were `payment_timing` and 2 were
open tickets. Every one was itemised to the cent from local data; none was data
loss. The recurring patterns were:

| Pattern | Mechanism | Seen at |
|---|---|---|
| **P1 Prepaid future order** | Order placed and paid days before pickup. Revel dates the order 03:00 on the pickup day (`pickup_time` set). The payment sits on the earlier day. | Missouri City 11-22, 11-25, 11-27; Cypress 11-27 |
| **P2 Midnight crossing** | Ticket opened before 24:00, tendered a few seconds or minutes after. Order is on D, payment on D+1. | Pasadena 11-27, Missouri City 11-27, Shepherd 11-25 / 11-26 (mirror pair) |
| **P3 Refund or void against an earlier ticket** | Refund dated today against a ticket from a previous day, or a payment on a ticket later zeroed by a discount and refunded the next day. | Katy 11-23; Shepherd 11-25 (many refunds against 11-04…11-22 tickets by one user in one evening) |
| **P4 Sub-dollar tender adjustments** | ±$0.01–0.04 adjustments against prior tickets. | most stores |
| **P5 Open / unpaid ticket** | Ticket still open with money due at day end. | Nederland 11-27, Cypress 11-27 |

## Proposed rule (for approval)

Keep the cash-dated comparison and the ±0.5% tolerance exactly as they are.
Add an **itemised timing schedule** per store-day and a new pass state:

`RECONCILED_WITH_TIMING` applies only if **all** of the following hold:

1. **Linked match.** Payments linked to D's orders equal D's REAL order totals
   within ±0.5%. This is today's `payment_timing` precondition, unchanged.
2. **Full itemisation.** The cash-dated residual (orders(D) minus payments dated
   D) is fully explained, to the cent, by items in the approved classes below.
   Each item is listed with its order id, order business date, payment timestamp
   and amount.
3. **Approved classes only.** The accounting owner decides which classes count:
   - P1 prepaid future order: the payment is dated before the order's business date and the order has a `pickup_time`.
   - P2 midnight crossing: the order is created within *N* minutes before midnight and the payment within *N* minutes after (proposed *N* = 30).
   - P4 adjustments: \|amount\| ≤ $0.05 each, with a daily total ≤ $1.00.
4. **Excluded classes.** These never auto-pass and keep their own category:
   - **P3 refunds against earlier tickets** become `refund_review` (WARNING) when the day has more than *R* such refunds, or more than *S* dollars of them, or any by a single user above *U*. They need a manager decision. Proposed *R* = 3.
   - **P5 open tickets** stay `open_unpaid_tickets` (WARNING) until the ticket is closed in Revel.
5. **Evidence.** The schedule is stored with the verdict, shown on the dashboard
   and offered to AI Chat. AI Chat may then release the store-day's figures with
   a caveat that names the timing items.

A store-day that meets 1 but leaves any unexplained residual stays `payment_timing`
or `reconciliation_mismatch`, exactly as today.

## Decisions needed (accounting owner)

1. Accept P1, P2 and P4 as timing (not error) for **operational** reporting?
2. Values for *N*, the P4 caps, and the P3 review thresholds *R*/*S*/*U*.
3. Should AI Chat release figures for `RECONCILED_WITH_TIMING` days, or show
   the dashboard state only?
4. Confirm this is reporting-only: no journal, ledger or source change follows.

## Test scenarios (synthetic figures; implement as regression tests)

| # | Orders(D) | Paid dated D | Linked | Items | Expected |
|---|---|---|---|---|---|
| T1 | 1000.00 | 1000.00 | 1000.00 | none | PASS (unchanged) |
| T2 | 1000.00 | 950.00 | 1000.00 | P1 50.00 paid D-3, pickup on D | RECONCILED_WITH_TIMING |
| T3 | 1000.00 | 980.00 | 1000.00 | P2 20.00, order 23:58, paid 00:01 on D+1 | RECONCILED_WITH_TIMING |
| T4 | 1000.00 | 1020.00 | 1000.00 | P2 mirror: D-1 ticket paid 00:02 on D | RECONCILED_WITH_TIMING |
| T5 | 1000.00 | 979.97 | 1000.00 | P2 20.00 + P4 0.03 | RECONCILED_WITH_TIMING |
| T6 | 1000.00 | 1040.00 | 1000.00 | P3: 12 refunds against earlier tickets, one user | `refund_review` WARNING; not passed |
| T7 | 1000.00 | 990.00 | 1000.00 | P2 6.00 only, 4.00 unexplained | `payment_timing` (unchanged) |
| T8 | 1000.00 | 990.00 | 990.00 | P5 one open ticket 10.00 | `open_unpaid_tickets` (unchanged) |
| T9 | 1000.00 | 900.00 | 930.00 | linked gap 7% | `reconciliation_mismatch` HIGH (unchanged) |
| T10 | 1000.00 | 980.00 | 1000.00 | P2 but paid 45 min after midnight (> *N*) | `payment_timing` (unchanged) |
| T11 | 1000.00 | 1004.00 | 1000.00 | within ±0.5% already | PASS (rule not consulted) |
| T12 | 1000.00 | 950.00 | 1000.00 | P1 with no `pickup_time` | `payment_timing` (unchanged; not provably prepaid) |

Invariants for every test:
- the ±0.5% constant is unchanged;
- no write to orders or payments;
- the verdict is identical for AI Chat, MCP and the monitor;
- an unapproved class never passes.

## Out of scope

- Changing payment dates, voiding or settling tickets, or posting journals.
- R365 or accounting-system adjustments.
- The separate freshness finding: `stale_data` (newest order age) is evaluated
  for every historical day of a store, so a store closed for a holiday made all
  its recent days fail. That is a chat_sql verdict change with its own review.
