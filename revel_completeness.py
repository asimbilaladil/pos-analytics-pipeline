"""
revel_completeness.py
=====================
Bounded created_date completeness sweep for Revel Orders and Payments.

Why: the daily sync is driven by updated_date windows (sync_updated.py, 48h
overlap). That finds every record Revel *changes*, but not one that becomes
visible in the API later WITHOUT its updated_date moving. Production evidence
(2026-11-29 audit): Ella payment 11433668 (created/updated 2026-11-22 13:43 CT)
was absent from the Payment responses of the 11-23, 11-24 and 11-25 runs, whose
updated_date windows all covered it, and its order 19498515 was returned three
times as open with its full total due. Later Revel showed the payment and the
order closed, with neither updated_date changed, so no future updated_date
window could ever fetch them. The ±0.5% reconciliation tolerance hid the gap.
(Recovered in production 2026-11-29 with the existing one-store/one-day
backfill tools; a full 7-day x 12-store re-comparison then matched exactly.)

Fields compared are only the ones reconciliation depends on. Revel also
re-points anonymous orders' `customer` to a new generic customer record
every day without moving updated_date (seen in raw archives 11-23..11-29);
comparing `customer` would "repair" hundreds of orders per run, so it is
deliberately not compared.

What it does (per establishment, after the regular sync):
  1. Fetch Orders and Payments by created_date for the trailing
     REVEL_COMPLETENESS_SWEEP_DAYS Chicago business days (+ today so far),
     deterministic pagination (order_by=id), raw responses archived as usual
     (window_key="completeness").
  2. Compare with orders_v2 / payments_v2 by id and the fields reconciliation
     depends on (diff_orders / diff_payments).
  3. Upsert ONLY the missing or differing source records with the canonical
     row builders and upserts, enqueue their business dates for feature
     recompute, and fetch items/modifiers/history for the repaired orders.
It never deletes, never edits a source record, and never touches a watermark.
A local row absent from the source window is REPORTED, never deleted.
Disabled unless REVEL_COMPLETENESS_SWEEP_DAYS > 0.
"""
import logging
import os
from datetime import date, datetime, time, timedelta, timezone

import dirty_date_queue
import pipeline as P

log = logging.getLogger(__name__)

SWEEP_DAYS = int(os.getenv("REVEL_COMPLETENESS_SWEEP_DAYS", "0"))
SWEEP_MAX_REPAIRS = int(os.getenv("REVEL_COMPLETENESS_MAX_REPAIRS", "2000"))
SAFETY_DELAY = timedelta(minutes=2)

_LOCAL_ORDERS_SQL = """
SELECT id, created_date, updated_date, closed, deleted, final_total, remaining_due
FROM {table} WHERE establishment_id = %s AND created_date >= %s AND created_date < %s
"""
_LOCAL_PAYMENTS_SQL = """
SELECT id, order_id, created_date, updated_date, payment_date, amount, tip, refunded, deleted
FROM {table} WHERE establishment_id = %s AND created_date >= %s AND created_date < %s
"""
_TABLES = {"shadow_v2": ("orders_v2", "payments_v2"), "production": ("orders", "payments")}


def sweep_window(now: datetime, days: int) -> tuple:
    """[local midnight `days` days ago, now - safety delay) as UTC datetimes."""
    local_today = now.astimezone(P._REVEL_TZ).date()
    start_local = datetime.combine(local_today - timedelta(days=days), time(0), tzinfo=P._REVEL_TZ)
    return start_local.astimezone(timezone.utc), now - SAFETY_DELAY


def _money(v):
    return None if v is None else round(float(v), 2)


def _ts(v):
    """Revel string or DB datetime -> UTC datetime truncated to the second."""
    if v is None:
        return None
    dt = P.parse_dt(v) if isinstance(v, str) else v.astimezone(timezone.utc)
    return dt.replace(microsecond=0) if dt else None


def diff_orders(source: list, local: dict) -> list:
    """[(source_record, [reasons])] for orders missing locally or differing in a
    field reconciliation depends on."""
    out = []
    for o in source:
        if not o.get("id") or P.parse_dt(o.get("created_date")) is None:
            continue
        lo = local.get(o["id"])
        if lo is None:
            out.append((o, ["missing"]))
            continue
        why = []
        if bool(o.get("closed")) != bool(lo["closed"]):
            why.append("closed")
        if bool(o.get("deleted")) != bool(lo["deleted"]):
            why.append("deleted")
        if _money(o.get("final_total")) != _money(lo["final_total"]):
            why.append("final_total")
        if o.get("remaining_due") is not None and _money(o["remaining_due"]) != _money(lo["remaining_due"]):
            why.append("remaining_due")
        if _ts(o.get("updated_date")) != _ts(lo["updated_date"]):
            why.append("updated_date")
        if why:
            out.append((o, why))
    return out


def diff_payments(source: list, local: dict) -> list:
    """Same for payments. refunded/deleted are monotonic locally (upsert ORs them),
    so only a source True over a local False counts -- otherwise a record the
    upsert can never change would be 'repaired' on every run."""
    out = []
    for p in source:
        if not p.get("id"):
            continue
        lo = local.get(p["id"])
        if lo is None:
            out.append((p, ["missing"]))
            continue
        why = []
        if _money(p.get("amount")) != _money(lo["amount"]):
            why.append("amount")
        if _money(p.get("tip")) != _money(lo["tip"]):
            why.append("tip")
        if bool(p.get("refunded")) and not lo["refunded"]:
            why.append("refunded")
        if bool(p.get("deleted")) and not lo["deleted"]:
            why.append("deleted")
        if _ts(p.get("payment_date")) != _ts(lo["payment_date"]):
            why.append("payment_date")
        if _ts(p.get("updated_date")) != _ts(lo["updated_date"]):
            why.append("updated_date")
        if why:
            out.append((p, why))
    return out


def _local(conn, sql, est_id, start, end):
    with conn.cursor() as cur:
        cur.execute(sql, (est_id, start, end))
        cols = [c[0] for c in cur.description]
        return {r[0]: dict(zip(cols, r)) for r in cur.fetchall()}


def completeness_sweep(context, conn, est_id: int, run_id: str, modifier_cache: dict,
                       target: str = "shadow_v2", days: int = None, now: datetime = None,
                       fetch=None, sync_items=None, sync_history=None) -> dict:
    """Returns a stats dict. Raises on a fetch failure (the caller isolates it);
    a partial source list is never compared, so nothing is ever 'repaired' from it."""
    days = SWEEP_DAYS if days is None else days
    if days <= 0:
        return {"enabled": False}
    import sync_updated as S
    fetch = fetch or P.fetch_all_pages
    sync_items = sync_items or S.sync_order_items_and_modifiers
    sync_history = sync_history or S.sync_order_history
    orders_t, payments_t = _TABLES[target]
    start, end = sweep_window(now or datetime.now(timezone.utc), days)
    lo_s, hi_s = S.format_revel_dt(start), S.format_revel_dt(end)
    common = dict(run_id=run_id, establishment_id=est_id, date_window=(lo_s, hi_s),
                  archive_date=date.today(), window_key="completeness")
    params = {"establishment": est_id, "created_date__gte": lo_s, "created_date__lt": hi_s,
              "order_by": "id"}
    src_orders = fetch(context, endpoint=f"{P.BASE_URL}/resources/Order/", params=params,
                       label="orders (completeness)", resource="orders", **common)
    src_pays = fetch(context, endpoint=f"{P.BASE_URL}/resources/Payment/", params=params,
                     label="payments (completeness)", resource="payments", **common)

    loc_orders = _local(conn, _LOCAL_ORDERS_SQL.format(table=orders_t), est_id, start, end)
    loc_pays = _local(conn, _LOCAL_PAYMENTS_SQL.format(table=payments_t), est_id, start, end)
    d_orders = diff_orders(src_orders, loc_orders)
    d_pays = diff_payments(src_pays, loc_pays)
    src_ids = {o["id"] for o in src_orders}
    local_only = sorted(i for i in loc_orders if i not in src_ids)
    stats = {
        "enabled": True, "window": [lo_s, hi_s],
        "source_orders": len(src_orders), "local_orders": len(loc_orders),
        "source_payments": len(src_pays), "local_payments": len(loc_pays),
        "orders_missing": sum(1 for _, w in d_orders if w == ["missing"]),
        "orders_stale": sum(1 for _, w in d_orders if w != ["missing"]),
        "payments_missing": sum(1 for _, w in d_pays if w == ["missing"]),
        "payments_stale": sum(1 for _, w in d_pays if w != ["missing"]),
        "local_orders_not_in_source": len(local_only),
        "repaired_order_ids": [o["id"] for o, _ in d_orders][:50],
        "repaired_payment_ids": [p["id"] for p, _ in d_pays][:50],
        "applied": False,
    }
    if local_only:
        log.warning("  [completeness] est=%s %d local order(s) not in the source window "
                    "(reported, never deleted): %s", est_id, len(local_only), local_only[:20])
    n = len(d_orders) + len(d_pays)
    if n == 0:
        return stats
    if n > SWEEP_MAX_REPAIRS:
        # A mass difference means something else is wrong (filter, mapping, outage):
        # report it loudly and change nothing.
        log.error("  [completeness] est=%s %d differences exceed REVEL_COMPLETENESS_MAX_REPAIRS=%d; "
                  "NOT applying", est_id, n, SWEEP_MAX_REPAIRS)
        stats["error"] = "too_many_differences"
        return stats

    today = date.today()
    for o, why in d_orders:
        log.info("  [completeness] est=%s order %s %s", est_id, o["id"], ",".join(why))
    for p, why in d_pays:
        log.info("  [completeness] est=%s payment %s (order %s) %s", est_id, p["id"],
                 P.extract_id(p.get("order")), ",".join(why))
    with conn.cursor() as cur:
        if d_orders:
            P.upsert_orders(cur, [P.build_order_row(o, est_id, today) for o, _ in d_orders],
                            target=target)
        if d_pays:
            P.upsert_payments(cur, [S.build_payment_row(p, today) for p, _ in d_pays], target=target)
        if target == "shadow_v2":
            dates = {dirty_date_queue.business_date(P.parse_dt(o["created_date"])) for o, _ in d_orders}
            dates |= {dirty_date_queue.business_date(P.parse_dt(p["created_date"]))
                      for p, _ in d_pays if p.get("created_date")}
            dirty_date_queue.enqueue_dirty_dates(cur, est_id, {d for d in dates if d},
                                                 source_run_id=run_id)
    conn.commit()
    stats["applied"] = True
    repaired_orders = [o["id"] for o, _ in d_orders]
    if repaired_orders:
        items, mods = sync_items(context, conn, est_id, run_id, repaired_orders, modifier_cache,
                                 target=target, window_prefix="completeness")
        hist = sync_history(context, conn, est_id, run_id, repaired_orders, target=target,
                            window_prefix="completeness")
        stats["dependents"] = {"order_items": items, "modifier_items": mods, "order_history": hist}
    return stats
