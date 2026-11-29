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

What it does, per establishment, after the regular sync, only when
REVEL_COMPLETENESS_SWEEP_DAYS > 0:

  1. Takes a per-store PostgreSQL advisory lock (no two sweeps of one store
     overlap), marks crashed earlier sweeps, and retries the dependents of
     earlier PARTIAL repairs (bounded by REVEL_COMPLETENESS_MAX_ATTEMPTS).
  2. Fetches Orders and Payments by created_date for the trailing N Chicago
     days plus today (to now - safety delay), order_by=id, raw pages archived
     (window_key="completeness"). The source is used only when it is PROVABLY
     complete: every page agreed on total_count, the record count equals it,
     no page came back empty early, and there are no duplicate ids.
  3. Compares with orders_v2/payments_v2 on the fields reconciliation depends
     on (diff_orders / diff_payments). For every differing payment it resolves
     the linked order -- from the window, else by id from Revel (a prepaid
     order dated after the window, a refunded ticket dated before it) -- and
     compares that order too. A payment whose order cannot be resolved is not
     written and the sweep ends NEEDS_REVIEW.
  4. In ONE transaction: upserts only the differing records (canonical row
     builders and upserts), queues feature recompute for the business dates
     of the repaired ORDERS (features are built from orders_v2/order_items_v2
     only), and moves its state row to REPAIRING with the repaired order ids
     as pending dependents. A crash before that commit changes nothing.
  5. Fetches items/modifiers/history for the repaired orders, checks that
     every repaired order with money has items, re-reads the repaired rows
     and re-diffs them against the source. Only then VERIFIED. A failure
     leaves PARTIAL with the pending ids durable, and the next run retries.

Business dates (unchanged rules, nothing invented):
  order date       = Chicago date of the ORDER's created_date
                     (v_orders_classified.business_date, feature tables)
  payment date     = Chicago date of the PAYMENT's created_date
                     (v_payments_daily_v2.business_date)
  feature_dates        = order dates of repaired orders (queued for recompute)
  reconciliation_dates = feature_dates + payment dates + linked-order dates of
                         repaired payments (recorded; reconciliation is a live
                         view, nothing to recompute)

It never deletes, never edits a source record, never touches a watermark.
Local rows absent from the source are reported (NEEDS_REVIEW), never deleted.
Fields compared are only the ones reconciliation depends on. Revel also
re-points anonymous orders' `customer` to a new generic customer record every
day without moving updated_date (raw archives 11-23..11-29), so `customer` is
deliberately not compared.

State: table revel_completeness_sweeps (migrations/66_revel_completeness_sweep.sql).
If the table is missing the sweep does nothing and reports NOT_INSTALLED.
"""
import json
import logging
import os
from datetime import date, datetime, time, timedelta, timezone

import dirty_date_queue
import pipeline as P
import raw_archive

log = logging.getLogger(__name__)

SWEEP_DAYS = int(os.getenv("REVEL_COMPLETENESS_SWEEP_DAYS", "0"))
SWEEP_MAX_REPAIRS = int(os.getenv("REVEL_COMPLETENESS_MAX_REPAIRS", "2000"))
SWEEP_MAX_ATTEMPTS = int(os.getenv("REVEL_COMPLETENESS_MAX_ATTEMPTS", "3"))
SAFETY_DELAY = timedelta(minutes=2)
LINKED_ORDER_BATCH = 200            # ids per Order?id__in= request (one page, limit 1000)
LOCK_KEY = 7341                     # pg_advisory_lock(LOCK_KEY, establishment_id)
STATE_TABLE = "revel_completeness_sweeps"

# ── statuses ────────────────────────────────────────────────────────────────
RUNNING = "RUNNING"                        # started; no data written yet
VERIFIED = "VERIFIED"                      # source == local on compared fields, dependents present
REPAIRING = "REPAIRING"                    # repairs committed; dependents not yet confirmed
PARTIAL = "PARTIAL"                        # repairs committed; dependents failed (retried next run)
NEEDS_REVIEW = "NEEDS_REVIEW"              # local-only rows, unresolved payments, residual mismatch
SOURCE_INCOMPLETE = "SOURCE_INCOMPLETE"    # fetch failed / not provably complete; nothing written
BLOCKED = "BLOCKED_MASS_DIFFERENCE"        # > MAX_REPAIRS differences; nothing written
SKIPPED_LOCKED = "SKIPPED_LOCKED"
SKIPPED_PRIMARY_FAILED = "SKIPPED_PRIMARY_FAILED"
ABANDONED = "ABANDONED"                    # a RUNNING row whose process died (nothing was written)
RETRY_EXHAUSTED = "RETRY_EXHAUSTED"        # dependents still failing after MAX_ATTEMPTS; operator
RETRYABLE = (REPAIRING, PARTIAL)

_TABLES = {"shadow_v2": ("orders_v2", "payments_v2", "order_items_v2"),
           "production": ("orders", "payments", "order_items")}

_LOCAL_ORDERS_SQL = """
SELECT id, created_date, updated_date, closed, deleted, final_total, remaining_due
FROM {table} WHERE establishment_id = %s AND created_date >= %s AND created_date < %s
"""
_LOCAL_PAYMENTS_SQL = """
SELECT id, order_id, created_date, updated_date, payment_date, amount, tip, refunded, deleted
FROM {table} WHERE establishment_id = %s AND created_date >= %s AND created_date < %s
"""
_LOCAL_ORDERS_BY_ID_SQL = """
SELECT id, created_date, updated_date, closed, deleted, final_total, remaining_due
FROM {table} WHERE id = ANY(%s)
"""
_LOCAL_PAYMENTS_BY_ID_SQL = """
SELECT id, order_id, created_date, updated_date, payment_date, amount, tip, refunded, deleted
FROM {table} WHERE id = ANY(%s)
"""
_ORDERS_WITHOUT_ITEMS_SQL = """
SELECT o.id FROM {orders} o
WHERE o.id = ANY(%s) AND o.deleted IS NOT TRUE AND COALESCE(o.final_total, 0) <> 0
  AND NOT EXISTS (SELECT 1 FROM {items} i WHERE i.order_id = o.id)
ORDER BY o.id
"""


class SourceIncomplete(RuntimeError):
    """The source list cannot be proven complete; nothing may be written from it."""


class SourceMoving(SourceIncomplete):
    """total_count changed while paging: the store is trading. Re-fetched once."""


class DependentsIncomplete(RuntimeError):
    """A repaired order still lacks its dependent rows."""


# ── pure helpers ────────────────────────────────────────────────────────────
def sweep_window(now: datetime, days: int) -> tuple:
    """[local midnight `days` days ago, now - safety delay) as UTC datetimes."""
    local_today = now.astimezone(P._REVEL_TZ).date()
    start_local = datetime.combine(local_today - timedelta(days=days), time(0), tzinfo=P._REVEL_TZ)
    return start_local.astimezone(timezone.utc), now - SAFETY_DELAY


def business_date(value):
    """Chicago business date of a Revel string or a DB datetime (same rule as
    dirty_date_queue.business_date / v_orders_classified / v_payments_daily_v2)."""
    dt = P.parse_dt(value) if isinstance(value, str) else value
    return dirty_date_queue.business_date(dt) if dt else None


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


def check_complete(records: list, meta: dict, what: str) -> dict:
    """Raise SourceIncomplete unless pagination provably returned the whole set."""
    if not meta or "total_counts" not in meta:
        raise SourceIncomplete(f"{what}: pagination metadata unavailable")
    totals = meta["total_counts"]
    if not totals:
        raise SourceIncomplete(f"{what}: no page was read")
    if meta.get("stopped_on_empty_page"):
        raise SourceIncomplete(f"{what}: empty page before total_count was reached "
                               f"({len(records)}/{totals[-1]})")
    if len(set(totals)) != 1:
        raise SourceMoving(f"{what}: total_count changed during pagination {sorted(set(totals))}")
    if len(records) != totals[0]:
        raise SourceIncomplete(f"{what}: fetched {len(records)} != total_count {totals[0]}")
    ids = [r.get("id") for r in records]
    if any(i is None for i in ids):
        raise SourceIncomplete(f"{what}: record without id")
    if len(set(ids)) != len(ids):
        raise SourceIncomplete(f"{what}: {len(ids) - len(set(ids))} duplicate id(s)")
    return {"total_count": totals[0], "pages": meta.get("pages", 0)}


def classify_dates(order_rows: list, pay_rows: list, orders_by_id: dict) -> tuple:
    """(feature_dates, reconciliation_dates) for the records about to be written.
    order_rows / pay_rows are Revel records; orders_by_id resolves each payment's
    linked order (Revel record or local row) for its order business date."""
    feature = {business_date(o["created_date"]) for o in order_rows}
    recon = set(feature)
    for p in pay_rows:
        recon.add(business_date(p.get("created_date")))
        lo = orders_by_id.get(P.extract_id(p.get("order")))
        if lo is not None:
            recon.add(business_date(lo["created_date"]))
    feature.discard(None)
    recon.discard(None)
    return feature, recon


# ── Revel reads ─────────────────────────────────────────────────────────────
def fetch_complete(fetch, context, resource_path: str, params: dict, label: str,
                   resource: str, common: dict) -> tuple:
    """Fetch the whole window and prove it complete. If total_count moved while
    paging (production trial 2026-11-29: Shepherd 5218 -> 5219 at 10:52 CT, live
    trading), fetch ONCE more under a fresh archive key; a second move, or any
    other incompleteness, raises and nothing is written."""
    for attempt in (1, 2):
        meta = {}
        kw = dict(common)
        if attempt == 2:
            kw["window_key"] = f"{common.get('window_key') or 'completeness'}_refetch"
        records = fetch(context, endpoint=f"{P.BASE_URL}/resources/{resource_path}/", params=params,
                        label=label, resource=resource, meta_out=meta, **kw)
        try:
            return records, check_complete(records, meta, label)
        except SourceMoving:
            if attempt == 2:
                raise
            log.warning("  [completeness] %s: source changed while paging; re-fetching once", label)


def fetch_orders_by_id(context, est_id: int, order_ids: list, run_id: str,
                       archive_date: date = None) -> dict:
    """{id: Revel order} for the given ids of THIS establishment. One GET per
    LINKED_ORDER_BATCH ids (always a single page). Fails closed if the filter is
    not honoured (more rows than ids requested, or an id we did not ask for)."""
    out = {}
    for n, i in enumerate(range(0, len(order_ids), LINKED_ORDER_BATCH)):
        batch = order_ids[i:i + LINKED_ORDER_BATCH]
        params = {"establishment": est_id, "id__in": ",".join(map(str, batch)),
                  "order_by": "id", "limit": 1000, "offset": 0, "format": "json"}
        attempt = [0]

        def _get():
            attempt[0] += 1
            r = context.request.get(f"{P.BASE_URL}/resources/Order/", params=params)
            body = r.text()
            if P._is_auth_failure(r.status, body):
                raise P.RevelAuthError(f"auth failure: HTTP {r.status} (linked orders)")
            if r.status != 200:
                raise RuntimeError(f"HTTP {r.status} (linked orders): {body[:200]}")
            raw_archive.archive_response(
                "orders", run_id, body, endpoint=f"{P.BASE_URL}/resources/Order/",
                query_params=params, page=1, offset=0, attempt=attempt[0],
                window_key=f"completeness_linked_{n:03d}",
                archive_date=archive_date or datetime.now(timezone.utc).date(),
                fetch_time=datetime.now(timezone.utc), establishment_id=est_id,
                pipeline_version=P.SCRIPT_VERSION)
            return json.loads(body)

        data = P.with_retries(_get, attempts=3, delay=5, label="linked orders",
                              non_retryable=(P.RevelAuthError,))
        objs = data.get("objects", [])
        total = data.get("meta", {}).get("total_count")
        got = [o.get("id") for o in objs]
        if total != len(objs) or len(objs) > len(batch) or not set(got) <= set(batch) \
                or len(set(got)) != len(got):
            raise SourceIncomplete(f"linked orders: id__in not honoured (asked {len(batch)}, "
                                   f"total_count {total}, got {len(objs)})")
        for o in objs:
            out[o["id"]] = o
    return out


# ── local reads ─────────────────────────────────────────────────────────────
def _rows(conn, sql, params):
    with conn.cursor() as cur:
        cur.execute(sql, params)
        cols = [c[0] for c in cur.description]
        return {r[0]: dict(zip(cols, r)) for r in cur.fetchall()}


def _state_table_exists(conn) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass(%s) IS NOT NULL", (STATE_TABLE,))
        ok = cur.fetchone()[0]
    conn.commit()
    return bool(ok)


# ── durable state ───────────────────────────────────────────────────────────
def _state_insert(conn, run_id, est_id, target, start, end, status=RUNNING, error=None) -> int:
    with conn.cursor() as cur:
        cur.execute(f"""
            INSERT INTO {STATE_TABLE} (run_id, establishment_id, target, window_start, window_end,
                                       status, error, finished_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, CASE WHEN %s THEN now() END) RETURNING id""",
                    (run_id, est_id, target, start, end, status, error, status != RUNNING))
        sid = cur.fetchone()[0]
    conn.commit()
    return sid


_STATE_COLS = {"status", "error", "attempts", "source_orders", "source_payments", "local_orders",
               "local_payments", "orders_missing", "orders_stale", "payments_missing",
               "payments_stale", "linked_orders_fetched", "local_orders_not_in_source",
               "local_payments_not_in_source", "repaired_order_ids", "repaired_payment_ids",
               "pending_dependent_order_ids", "unresolved_payment_ids", "local_only_order_ids",
               "local_only_payment_ids", "feature_dates", "reconciliation_dates", "details"}
_FINAL = {VERIFIED, NEEDS_REVIEW, SOURCE_INCOMPLETE, BLOCKED, SKIPPED_LOCKED,
          SKIPPED_PRIMARY_FAILED, ABANDONED, RETRY_EXHAUSTED, PARTIAL}


def _state_update(cur, sid: int, **fields):
    bad = set(fields) - _STATE_COLS
    if bad:
        raise ValueError(f"unknown state columns {bad}")
    sets, vals = [], []
    for k, v in fields.items():
        if k == "details":
            v = json.dumps(v, default=str)
        sets.append(f"{k} = %s")
        vals.append(sorted(v) if isinstance(v, (set, frozenset)) else v)
    if fields.get("status") in _FINAL:
        sets.append("finished_at = now()")
    cur.execute(f"UPDATE {STATE_TABLE} SET {', '.join(sets)}, updated_at = now() WHERE id = %s",
                vals + [sid])


def _finish(conn, sid, **fields):
    with conn.cursor() as cur:
        _state_update(cur, sid, **fields)
    conn.commit()


def _abandon_stale(conn, est_id, target, run_id) -> int:
    """A RUNNING row from another run means that process died before its
    data transaction committed (REPAIRING is written in the SAME transaction
    as the upserts), so it changed nothing."""
    with conn.cursor() as cur:
        cur.execute(f"""UPDATE {STATE_TABLE} SET status = %s, finished_at = now(), updated_at = now(),
                               error = 'process ended before writing; no data changed'
                        WHERE establishment_id = %s AND target = %s AND status = %s AND run_id <> %s""",
                    (ABANDONED, est_id, target, RUNNING, run_id))
        n = cur.rowcount
    conn.commit()
    return n


def _try_lock(conn, est_id) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(%s, %s)", (LOCK_KEY, est_id))
        ok = cur.fetchone()[0]
    conn.commit()
    return bool(ok)


def _unlock(conn, est_id):
    try:
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(%s, %s)", (LOCK_KEY, est_id))
        conn.commit()
    except Exception as exc:          # a broken connection releases the lock anyway
        log.warning("  [completeness] est=%s advisory unlock failed: %s", est_id, exc)


# ── dependents ──────────────────────────────────────────────────────────────
def _dependents(context, conn, est_id, run_id, order_ids, modifier_cache, target,
                sync_items, sync_history, prefix) -> dict:
    """Items (+ nested modifiers) and history for order_ids, then proof that every
    repaired order with money has items. Raises on any failure."""
    items, mods = sync_items(context, conn, est_id, run_id, order_ids, modifier_cache,
                             target=target, window_prefix=prefix)
    hist = sync_history(context, conn, est_id, run_id, order_ids, target=target,
                        window_prefix=prefix)
    orders_t, _, items_t = _TABLES[target]
    with conn.cursor() as cur:
        cur.execute(_ORDERS_WITHOUT_ITEMS_SQL.format(orders=orders_t, items=items_t), (list(order_ids),))
        missing = [r[0] for r in cur.fetchall()]
    conn.commit()
    if missing:
        raise DependentsIncomplete(f"{len(missing)} repaired order(s) still without items: {missing[:20]}")
    return {"order_items": items, "modifier_items": mods, "order_history": hist}


def retry_pending(context, conn, est_id, run_id, modifier_cache, target, sync_items,
                  sync_history) -> list:
    """Re-run dependents for earlier REPAIRING/PARTIAL sweeps of this store.
    Each row gets at most SWEEP_MAX_ATTEMPTS tries in total (one per scheduled
    run), then RETRY_EXHAUSTED for an operator. Idempotent: the dependents are
    upserts of the same orders."""
    with conn.cursor() as cur:
        cur.execute(f"""SELECT id, pending_dependent_order_ids, attempts FROM {STATE_TABLE}
                        WHERE establishment_id = %s AND target = %s AND status = ANY(%s)
                          AND run_id <> %s ORDER BY id""", (est_id, target, list(RETRYABLE), run_id))
        rows = cur.fetchall()
    conn.commit()
    out = []
    for sid, pending, attempts in rows:
        if attempts >= SWEEP_MAX_ATTEMPTS:
            _finish(conn, sid, status=RETRY_EXHAUSTED,
                    error=f"dependents still incomplete after {attempts} attempt(s)")
            out.append({"id": sid, "status": RETRY_EXHAUSTED})
            continue
        _finish(conn, sid, attempts=attempts + 1, status=PARTIAL)
        try:
            deps = _dependents(context, conn, est_id, run_id, list(pending), modifier_cache, target,
                               sync_items, sync_history, prefix=f"completeness_retry_{sid}")
        except Exception as exc:
            conn.rollback()
            log.error("  [completeness] est=%s retry of sweep %s failed: %s", est_id, sid, exc)
            _finish(conn, sid, status=PARTIAL, error=f"retry {attempts + 1}: {exc}"[:2000])
            out.append({"id": sid, "status": PARTIAL, "error": str(exc)})
            continue
        _finish(conn, sid, status=VERIFIED, pending_dependent_order_ids=[], error=None,
                details={"retried_by": run_id, "dependents": deps})
        out.append({"id": sid, "status": VERIFIED})
    return out


# ── the sweep ───────────────────────────────────────────────────────────────
def completeness_sweep(context, conn, est_id: int, run_id: str, modifier_cache: dict,
                       target: str = "shadow_v2", days: int = None, now: datetime = None,
                       primary_ok: bool = True, fetch=None, fetch_by_id=None,
                       sync_items=None, sync_history=None) -> dict:
    """Returns a stats dict whose "status" is the persisted sweep status.
    Never raises for a source problem (it is recorded); unexpected errors
    propagate to the caller, which isolates them."""
    days = SWEEP_DAYS if days is None else days
    if days <= 0:
        return {"enabled": False}
    if target not in _TABLES:
        raise ValueError(f"unknown target {target!r}")
    import sync_updated as S
    fetch = fetch or P.fetch_all_pages
    fetch_by_id = fetch_by_id or fetch_orders_by_id
    sync_items = sync_items or S.sync_order_items_and_modifiers
    sync_history = sync_history or S.sync_order_history
    orders_t, payments_t, _ = _TABLES[target]
    start, end = sweep_window(now or datetime.now(timezone.utc), days)
    lo_s, hi_s = S.format_revel_dt(start), S.format_revel_dt(end)
    stats = {"enabled": True, "window": [lo_s, hi_s], "status": None}

    if not _state_table_exists(conn):
        log.error("  [completeness] est=%s state table %s missing (migration 66 not applied); "
                  "sweep NOT run", est_id, STATE_TABLE)
        stats["status"] = "NOT_INSTALLED"
        return stats
    if not _try_lock(conn, est_id):
        _state_insert(conn, run_id, est_id, target, start, end, SKIPPED_LOCKED,
                      "another sweep of this store holds the lock")
        stats["status"] = SKIPPED_LOCKED
        return stats
    try:
        stats["abandoned"] = _abandon_stale(conn, est_id, target, run_id)
        stats["retries"] = retry_pending(context, conn, est_id, run_id, modifier_cache, target,
                                         sync_items, sync_history)
        if not primary_ok:
            _state_insert(conn, run_id, est_id, target, start, end, SKIPPED_PRIMARY_FAILED,
                          "the regular sync of this store failed in this run")
            stats["status"] = SKIPPED_PRIMARY_FAILED
            return stats
        sid = _state_insert(conn, run_id, est_id, target, start, end)
        stats["sweep_id"] = sid
        stats["status"] = _sweep(context, conn, sid, est_id, run_id, modifier_cache, target,
                                 start, end, lo_s, hi_s, stats, fetch, fetch_by_id,
                                 sync_items, sync_history)
        return stats
    finally:
        _unlock(conn, est_id)


def _sweep(context, conn, sid, est_id, run_id, modifier_cache, target, start, end, lo_s, hi_s,
           stats, fetch, fetch_by_id, sync_items, sync_history) -> str:
    orders_t, payments_t, _ = _TABLES[target]
    common = dict(run_id=run_id, establishment_id=est_id, date_window=(lo_s, hi_s),
                  archive_date=date.today(), window_key="completeness")
    params = {"establishment": est_id, "created_date__gte": lo_s, "created_date__lt": hi_s,
              "order_by": "id"}

    # 1. source, provably complete -- or nothing at all
    try:
        src_orders, om = fetch_complete(fetch, context, "Order", params, "orders (completeness)",
                                        "orders", common)
        src_pays, pm = fetch_complete(fetch, context, "Payment", params, "payments (completeness)",
                                      "payments", common)
    except Exception as exc:
        conn.rollback()
        log.error("  [completeness] est=%s source not usable, nothing written: %s", est_id, exc)
        _finish(conn, sid, status=SOURCE_INCOMPLETE, error=str(exc)[:2000])
        stats["error"] = str(exc)
        return SOURCE_INCOMPLETE

    # 2. compare
    loc_orders = _rows(conn, _LOCAL_ORDERS_SQL.format(table=orders_t), (est_id, start, end))
    loc_pays = _rows(conn, _LOCAL_PAYMENTS_SQL.format(table=payments_t), (est_id, start, end))
    conn.commit()
    d_orders = diff_orders(src_orders, loc_orders)
    d_pays = diff_payments(src_pays, loc_pays)

    # 3. resolve every differing payment's order (window first, then Revel by id)
    src_by_id = {o["id"]: o for o in src_orders}
    linked_ids = sorted({oid for p, _ in d_pays
                         if (oid := P.extract_id(p.get("order"))) and oid not in src_by_id})
    linked = {}
    if linked_ids:
        try:
            linked = fetch_by_id(context, est_id, linked_ids, run_id, date.today())
        except Exception as exc:
            conn.rollback()
            log.error("  [completeness] est=%s linked orders not resolvable, nothing written: %s",
                      est_id, exc)
            _finish(conn, sid, status=SOURCE_INCOMPLETE, error=f"linked orders: {exc}"[:2000])
            stats["error"] = str(exc)
            return SOURCE_INCOMPLETE
    loc_linked = _rows(conn, _LOCAL_ORDERS_BY_ID_SQL.format(table=orders_t), (list(linked),)) if linked else {}
    conn.commit()
    d_linked = diff_orders(list(linked.values()), loc_linked)
    resolvable = {**src_by_id, **linked}
    unresolved = sorted(p["id"] for p, _ in d_pays if P.extract_id(p.get("order")) not in resolvable)
    pays_to_write = [(p, w) for p, w in d_pays if p["id"] not in set(unresolved)]
    orders_to_write = d_orders + d_linked

    src_pay_ids = {p["id"] for p in src_pays}
    local_only_o = sorted(i for i in loc_orders if i not in src_by_id)
    local_only_p = sorted(i for i in loc_pays if i not in src_pay_ids)
    # The canonical upsert never rewrites a payment's order_id, so a payment Revel
    # moved to another order cannot be repaired here: report it, never "fix" it.
    reassigned = sorted(p["id"] for p in src_pays if p["id"] in loc_pays
                        and P.extract_id(p.get("order")) != loc_pays[p["id"]]["order_id"])
    feature_dates, recon_dates = classify_dates([o for o, _ in orders_to_write],
                                                [p for p, _ in pays_to_write],
                                                {**loc_orders, **loc_linked, **resolvable})
    counts = dict(
        source_orders=len(src_orders), source_payments=len(src_pays),
        local_orders=len(loc_orders), local_payments=len(loc_pays),
        orders_missing=sum(1 for _, w in orders_to_write if w == ["missing"]),
        orders_stale=sum(1 for _, w in orders_to_write if w != ["missing"]),
        payments_missing=sum(1 for _, w in d_pays if w == ["missing"]),
        payments_stale=sum(1 for _, w in d_pays if w != ["missing"]),
        linked_orders_fetched=len(linked),
        local_orders_not_in_source=len(local_only_o), local_payments_not_in_source=len(local_only_p),
        unresolved_payment_ids=unresolved, local_only_order_ids=local_only_o[:500],
        local_only_payment_ids=local_only_p[:500])
    stats.update(counts, source_pages={"orders": om["pages"], "payments": pm["pages"]})
    details = {"orders": {str(o["id"]): w for o, w in orders_to_write[:200]},
               "payments": {str(p["id"]): w for p, w in d_pays[:200]},
               "payments_order_reassigned": reassigned[:200]}
    if local_only_o or local_only_p:
        log.warning("  [completeness] est=%s local rows not in the source window (reported, never "
                    "deleted): orders=%s payments=%s", est_id, local_only_o[:20], local_only_p[:20])
    if unresolved:
        log.error("  [completeness] est=%s payment(s) whose order cannot be resolved, NOT written: %s",
                  est_id, unresolved[:20])

    n = len(orders_to_write) + len(pays_to_write)
    review = bool(unresolved or local_only_o or local_only_p or reassigned)
    if n > SWEEP_MAX_REPAIRS:
        log.error("  [completeness] est=%s %d differences exceed REVEL_COMPLETENESS_MAX_REPAIRS=%d; "
                  "NOT applying", est_id, n, SWEEP_MAX_REPAIRS)
        _finish(conn, sid, status=BLOCKED, error=f"{n} differences > {SWEEP_MAX_REPAIRS}",
                details=details, **counts)
        stats["error"] = "too_many_differences"
        return BLOCKED
    if n == 0:
        status = NEEDS_REVIEW if review else VERIFIED
        _finish(conn, sid, status=status, details=details, **counts)
        return status

    # 4. one transaction: data + queue + state. A crash before commit changes nothing.
    for o, why in orders_to_write:
        log.info("  [completeness] est=%s order %s %s", est_id, o["id"], ",".join(why))
    for p, why in pays_to_write:
        log.info("  [completeness] est=%s payment %s (order %s) %s", est_id, p["id"],
                 P.extract_id(p.get("order")), ",".join(why))
    import sync_updated as S
    today = date.today()
    repaired_orders = [o["id"] for o, _ in orders_to_write]
    try:
        with conn.cursor() as cur:
            if orders_to_write:
                P.upsert_orders(cur, [P.build_order_row(o, est_id, today) for o, _ in orders_to_write],
                                target=target)
            if pays_to_write:
                P.upsert_payments(cur, [S.build_payment_row(p, today) for p, _ in pays_to_write],
                                  target=target)
            if target == "shadow_v2" and feature_dates:
                dirty_date_queue.enqueue_dirty_dates(cur, est_id, feature_dates, source_run_id=run_id)
            _state_update(cur, sid, status=REPAIRING, repaired_order_ids=repaired_orders,
                          repaired_payment_ids=[p["id"] for p, _ in pays_to_write],
                          pending_dependent_order_ids=repaired_orders,
                          feature_dates=feature_dates, reconciliation_dates=recon_dates,
                          details=details, **counts)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    stats.update(applied=True, repaired_order_ids=repaired_orders[:50],
                 repaired_payment_ids=[p["id"] for p, _ in pays_to_write][:50],
                 feature_dates=sorted(feature_dates), reconciliation_dates=sorted(recon_dates))

    # 5. dependents, then proof
    if repaired_orders:
        try:
            stats["dependents"] = _dependents(context, conn, est_id, run_id, repaired_orders,
                                              modifier_cache, target, sync_items, sync_history,
                                              prefix="completeness")
        except Exception as exc:
            conn.rollback()
            log.error("  [completeness] est=%s dependents incomplete, will retry next run: %s",
                      est_id, exc)
            _finish(conn, sid, status=PARTIAL, error=str(exc)[:2000])
            stats["error"] = str(exc)
            return PARTIAL
    residual = _residual(conn, orders_t, payments_t, orders_to_write, pays_to_write)
    if residual:
        log.error("  [completeness] est=%s repaired rows still differ from source: %s", est_id, residual)
    status = NEEDS_REVIEW if (review or residual) else VERIFIED
    _finish(conn, sid, status=status, pending_dependent_order_ids=[],
            error=(f"residual differences after repair: {residual}"[:2000] if residual else None))
    return status


def _residual(conn, orders_t, payments_t, orders_written, pays_written) -> dict:
    """Re-read what was written and re-diff it against the source records."""
    lo = _rows(conn, _LOCAL_ORDERS_BY_ID_SQL.format(table=orders_t), ([o["id"] for o, _ in orders_written],)) \
        if orders_written else {}
    lp = _rows(conn, _LOCAL_PAYMENTS_BY_ID_SQL.format(table=payments_t), ([p["id"] for p, _ in pays_written],)) \
        if pays_written else {}
    conn.commit()
    out = {}
    for o, why in diff_orders([o for o, _ in orders_written], lo):
        out[f"order {o['id']}"] = why
    for p, why in diff_payments([p for p, _ in pays_written], lp):
        out[f"payment {p['id']}"] = why
    return out
