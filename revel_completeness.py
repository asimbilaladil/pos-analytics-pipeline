"""
revel_completeness.py
=====================
Bounded created_date completeness sweep for Revel Orders and Payments.

Why: the daily sync is driven by updated_date windows (sync_updated.py, 48h
overlap). That finds every record Revel *changes*, but not one that becomes
visible in the API later WITHOUT its updated_date moving, or whose updated_date
moves BACKWARDS. Production evidence (2026-11-29 audit): Ella payment 11433668
(created/updated 2026-11-22 13:43 CT) was absent from the Payment responses of
the 11-23, 11-24 and 11-25 runs, whose updated_date windows all covered it, and
its order 19498515 was returned three times as open with its full total due.
Later Revel showed the payment and the order closed, with neither updated_date
changed, so no future updated_date window could ever fetch them. The ±0.5%
reconciliation tolerance hid the gap. (Recovered in production 2026-11-29 with
the existing one-store/one-day backfill tools.) The same day Revel moved the
updated_date/payment_date of Ella payments 11468686 and 11469645 backwards,
to before the sync watermark.

What it does, per establishment, after the regular sync, only when
REVEL_COMPLETENESS_SWEEP_DAYS > 0 and this store's regular sync succeeded:

  1. Takes a per-store PostgreSQL advisory lock (no two sweeps of one store
     overlap) and marks RUNNING rows of dead processes ABANDONED.
  2. Fetches Orders and Payments by created_date for the trailing N Chicago
     days plus today (to now - safety delay), order_by=id, raw pages archived
     (window_key="completeness"). The source is used only when it is PROVABLY
     complete: every page agreed on total_count, the record count equals it,
     no page came back empty early, no duplicate ids.
  3. Compares with the target tables on the fields reconciliation depends on.
     Each differing payment's order is resolved -- from the window, else by id
     from Revel -- and compared too. A payment whose order cannot be resolved
     is not written.
  4. In ONE transaction: upserts only the differing records, queues feature
     recompute for the business dates of repaired ORDERS, and moves its state
     row to REPAIRING (pending dependents durable). A crash before that commit
     changes nothing.
  5. Fetches items/modifiers/history for the repaired orders, then VERIFIES
     (verify_repairs) before anything is called VERIFIED.
  6. Retries earlier REPAIRING/PARTIAL sweeps of the store (bounded by
     REVEL_COMPLETENESS_MAX_ATTEMPTS): dependents again, then an authoritative,
     read-only RE-FETCH of exactly the repaired records from Revel (Orders by
     id__in, Payments by order__in), then the same verify_repairs. A retry is
     never VERIFIED because the dependent calls returned.

verify_repairs -- every repaired record must:
  * be present in the (re-)fetched source and locally, same establishment,
    same Chicago business date, no difference on the compared fields;
  * (payments) link to an order present locally; no unresolved payment;
  * (orders with money) have items; every item / modifier / history row the
    dependent fetch returned must be stored.
Failures are classified: retryable (dependents, a source value changed since
the repair, source not provably complete) -> PARTIAL; not retryable (record
gone from the source, establishment/date mismatch, unresolved order) ->
NEEDS_REVIEW. Every attempt appends an event to details.events; the evidence of
the passing verification is stored in details.verification. Earlier failure
events are never overwritten.

Business dates (unchanged rules, nothing invented):
  order date   = Chicago date of the ORDER's created_date (features, v_orders_classified)
  payment date = Chicago date of the PAYMENT's created_date (v_payments_daily_v2)
  feature_dates        = order dates of repaired orders (queued for recompute)
  reconciliation_dates = feature_dates + payment dates + linked-order dates

It never deletes, never edits a source record, never touches a watermark.
`customer` is deliberately not compared (Revel re-points anonymous orders to a
new generic customer every day without moving updated_date).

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
ID_BATCH = 200                      # ids per id__in / order__in request (always one page)
LOCK_KEY = 7341                     # pg_advisory_lock(LOCK_KEY, establishment_id)
STATE_TABLE = "revel_completeness_sweeps"

# ── statuses ────────────────────────────────────────────────────────────────
RUNNING = "RUNNING"                        # started; no data written yet
VERIFIED = "VERIFIED"                      # verify_repairs passed (or nothing to repair)
REPAIRING = "REPAIRING"                    # repairs committed; not yet verified
PARTIAL = "PARTIAL"                        # repairs committed; verification failed, retryable
NEEDS_REVIEW = "NEEDS_REVIEW"              # needs a person; never retried automatically
SOURCE_INCOMPLETE = "SOURCE_INCOMPLETE"    # fetch failed / not provably complete; nothing written
BLOCKED = "BLOCKED_MASS_DIFFERENCE"        # > MAX_REPAIRS differences; nothing written
SKIPPED_LOCKED = "SKIPPED_LOCKED"
SKIPPED_PRIMARY_FAILED = "SKIPPED_PRIMARY_FAILED"
ABANDONED = "ABANDONED"                    # a RUNNING row whose process died (nothing was written)
RETRY_EXHAUSTED = "RETRY_EXHAUSTED"        # still unverified after MAX_ATTEMPTS retries; operator
RETRYABLE = (REPAIRING, PARTIAL)

_LOCAL_ORDERS_SQL = """
SELECT id, establishment_id, created_date, updated_date, closed, deleted, final_total, remaining_due
FROM {table} WHERE establishment_id = %s AND created_date >= %s AND created_date < %s
"""
_LOCAL_PAYMENTS_SQL = """
SELECT id, establishment_id, order_id, created_date, updated_date, payment_date, amount, tip, refunded, deleted
FROM {table} WHERE establishment_id = %s AND created_date >= %s AND created_date < %s
"""
_LOCAL_ORDERS_BY_ID_SQL = """
SELECT id, establishment_id, created_date, updated_date, closed, deleted, final_total, remaining_due
FROM {table} WHERE id = ANY(%s)
"""
_LOCAL_PAYMENTS_BY_ID_SQL = """
SELECT id, establishment_id, order_id, created_date, updated_date, payment_date, amount, tip, refunded, deleted
FROM {table} WHERE id = ANY(%s)
"""


class SourceIncomplete(RuntimeError):
    """The source list cannot be proven complete; nothing may be written from it."""


class SourceMoving(SourceIncomplete):
    """total_count changed while paging: the store is trading. Re-fetched once."""


def tables(target: str) -> dict:
    if target not in P.UPSERT_TARGETS:
        raise ValueError(f"unknown target {target!r}")
    return P.UPSERT_TARGETS[target]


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
    upsert can never change would be 'repaired' on every run. order_id is not a
    repairable field (the canonical upsert never rewrites it); a moved payment
    is reported separately."""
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
    """(feature_dates, reconciliation_dates) for the records about to be written."""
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
    paging (a store trading), fetch ONCE more under a fresh archive key; a second
    move, or any other incompleteness, raises and nothing is written."""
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


def _fetch_by_filter(context, est_id, resource_path, archive_resource, field, ids, run_id,
                     window_prefix, belongs, archive_date=None) -> list:
    """One single-page GET per ID_BATCH ids with establishment + <field>__in.
    Fails closed (SourceIncomplete) unless every page is complete
    (total_count == rows returned) and every row belongs to the ids asked for."""
    out = []
    for n, i in enumerate(range(0, len(ids), ID_BATCH)):
        batch = ids[i:i + ID_BATCH]
        params = {"establishment": est_id, f"{field}__in": ",".join(map(str, batch)),
                  "order_by": "id", "limit": 1000, "offset": 0, "format": "json"}
        attempt = [0]
        endpoint = f"{P.BASE_URL}/resources/{resource_path}/"

        def _get():
            attempt[0] += 1
            r = context.request.get(endpoint, params=params)
            body = r.text()
            if P._is_auth_failure(r.status, body):
                raise P.RevelAuthError(f"auth failure: HTTP {r.status} ({window_prefix})")
            if r.status != 200:
                raise RuntimeError(f"HTTP {r.status} ({window_prefix}): {body[:200]}")
            raw_archive.archive_response(
                archive_resource, run_id, body, endpoint=endpoint, query_params=params, page=1,
                offset=0, attempt=attempt[0], window_key=f"{window_prefix}_{n:03d}",
                archive_date=archive_date or datetime.now(timezone.utc).date(),
                fetch_time=datetime.now(timezone.utc), establishment_id=est_id,
                pipeline_version=P.SCRIPT_VERSION)
            return json.loads(body)

        data = P.with_retries(_get, attempts=3, delay=5, label=window_prefix,
                              non_retryable=(P.RevelAuthError,))
        objs = data.get("objects", [])
        total = data.get("meta", {}).get("total_count")
        got = [o.get("id") for o in objs]
        if total != len(objs) or None in got or len(set(got)) != len(got) \
                or not all(belongs(o, set(batch)) for o in objs):
            raise SourceIncomplete(f"{window_prefix}: {field}__in not honoured or incomplete "
                                   f"(asked {len(batch)}, total_count {total}, got {len(objs)})")
        out.extend(objs)
    return out


def fetch_orders_by_id(context, est_id: int, order_ids: list, run_id: str,
                       archive_date: date = None, window_prefix: str = "completeness_linked") -> dict:
    """{id: Revel order} for the given ids of THIS establishment (read-only)."""
    rows = _fetch_by_filter(context, est_id, "Order", "orders", "id", list(order_ids), run_id,
                            window_prefix, lambda o, asked: o.get("id") in asked, archive_date)
    return {o["id"]: o for o in rows}


def fetch_payments_by_order(context, est_id: int, order_ids: list, run_id: str,
                            archive_date: date = None, window_prefix: str = "completeness_verify_pay") -> dict:
    """{id: Revel payment} for every payment of the given orders (read-only).
    The Payment endpoint refuses id filtering; order__in is honoured (probed
    2026-11-29) and is checked on every row here."""
    rows = _fetch_by_filter(context, est_id, "Payment", "payments", "order", list(order_ids), run_id,
                            window_prefix, lambda p, asked: P.extract_id(p.get("order")) in asked,
                            archive_date)
    return {p["id"]: p for p in rows}


# ── local reads ─────────────────────────────────────────────────────────────
def _rows(conn, sql, params):
    with conn.cursor() as cur:
        cur.execute(sql, params)
        cols = [c[0] for c in cur.description]
        return {r[0]: dict(zip(cols, r)) for r in cur.fetchall()}


def _scalar_map(conn, sql, params):
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return dict(cur.fetchall())


def _state_table_exists(conn) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass(%s) IS NOT NULL", (STATE_TABLE,))
        ok = cur.fetchone()[0]
    conn.commit()
    return bool(ok)


# ── verification ────────────────────────────────────────────────────────────
def verify_repairs(conn, est_id, target, order_ids, payment_ids, src_orders: dict, src_pays: dict,
                   deps: dict = None, unresolved=()) -> tuple:
    """(retryable_problems, review_problems, evidence). VERIFIED requires both
    lists empty. src_* are AUTHORITATIVE Revel records keyed by id (this run's
    fetch, or a fresh re-fetch on retry)."""
    t = tables(target)
    retry, review = [], []
    lo = _rows(conn, _LOCAL_ORDERS_BY_ID_SQL.format(table=t["orders"]), (list(order_ids),)) if order_ids else {}
    lp = _rows(conn, _LOCAL_PAYMENTS_BY_ID_SQL.format(table=t["payments"]), (list(payment_ids),)) if payment_ids else {}
    for i in order_ids:
        s, l = src_orders.get(i), lo.get(i)
        if s is None:
            review.append(f"order {i}: no longer returned by Revel")
            continue
        if l is None:
            retry.append(f"order {i}: missing locally")
            continue
        if l["establishment_id"] != est_id or (P.extract_id(s.get("establishment")) or est_id) != est_id:
            review.append(f"order {i}: establishment mismatch")
        if business_date(s.get("created_date")) != business_date(l["created_date"]):
            review.append(f"order {i}: business date {business_date(l['created_date'])} locally, "
                          f"{business_date(s.get('created_date'))} in Revel")
        for _, why in diff_orders([s], {i: l}):
            retry.append(f"order {i}: differs from Revel ({','.join(why)})")
    pay_orders = set()
    for i in payment_ids:
        s, l = src_pays.get(i), lp.get(i)
        if s is None:
            review.append(f"payment {i}: no longer returned by Revel")
            continue
        if l is None:
            retry.append(f"payment {i}: missing locally")
            continue
        oid = P.extract_id(s.get("order"))
        if oid is None or oid != l["order_id"]:
            review.append(f"payment {i}: order {l['order_id']} locally, {oid} in Revel")
        pay_orders.add(l["order_id"])
        if l["establishment_id"] not in (None, est_id) or (P.extract_id(s.get("establishment")) or est_id) != est_id:
            review.append(f"payment {i}: establishment mismatch")
        if business_date(s.get("created_date")) != business_date(l["created_date"]):
            review.append(f"payment {i}: business date mismatch")
        for _, why in diff_payments([s], {i: l}):
            retry.append(f"payment {i}: differs from Revel ({','.join(why)})")
    if pay_orders:
        present = set(_rows(conn, _LOCAL_ORDERS_BY_ID_SQL.format(table=t["orders"]), (sorted(pay_orders),)))
        for oid in sorted(pay_orders - present):
            review.append(f"order {oid} of a repaired payment is not present locally")
    for pid in unresolved:
        review.append(f"payment {pid}: linked order could not be resolved")

    evidence = {"orders_checked": len(order_ids), "payments_checked": len(payment_ids)}
    if order_ids:
        ids = list(order_ids)
        n_items = _scalar_map(conn, f"SELECT order_id, count(*) FROM {t['order_items']} "
                                    f"WHERE order_id = ANY(%s) GROUP BY 1", (ids,))
        n_mods = _scalar_map(conn, f"SELECT order_id, count(*) FROM {t['modifier_items']} "
                                   f"WHERE order_id = ANY(%s) GROUP BY 1", (ids,))
        n_hist = _scalar_map(conn, f"SELECT order_id, count(*) FROM {t['order_history']} "
                                   f"WHERE order_id = ANY(%s) GROUP BY 1", (ids,))
        for i in ids:
            l = lo.get(i)
            if l and not l["deleted"] and _money(l["final_total"]) and not n_items.get(i):
                retry.append(f"order {i}: has money but no items")
        if deps is not None:
            for key, local_n, label in (("order_items", sum(n_items.values()), "items"),
                                        ("modifier_items", sum(n_mods.values()), "modifiers"),
                                        ("order_history", sum(n_hist.values()), "history rows")):
                fetched = int((deps.get(key) or {}).get("rows_fetched") or 0)
                if local_n < fetched:
                    retry.append(f"{label}: {fetched} fetched from Revel but only {local_n} stored")
        no_hist = [i for i in ids if not n_hist.get(i)]
        evidence.update(items=sum(n_items.values()), modifiers=sum(n_mods.values()),
                        history=sum(n_hist.values()), orders_without_history=no_hist[:50])
    conn.commit()
    return retry, review, evidence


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
    """details is MERGED (details || new), never replaced, so evidence written by
    an earlier step or attempt survives."""
    bad = set(fields) - _STATE_COLS
    if bad:
        raise ValueError(f"unknown state columns {bad}")
    sets, vals = [], []
    for k, v in fields.items():
        if k == "details":
            sets.append("details = details || %s::jsonb")
            vals.append(json.dumps(v, default=str))
            continue
        sets.append(f"{k} = %s")
        vals.append(sorted(v) if isinstance(v, (set, frozenset)) else v)
    if fields.get("status") in _FINAL:
        sets.append("finished_at = now()")
    cur.execute(f"UPDATE {STATE_TABLE} SET {', '.join(sets)}, updated_at = now() WHERE id = %s",
                vals + [sid])


def _event(cur, sid, run_id, step, outcome, reasons=None, **extra):
    """Append-only history in details.events: a later attempt never erases an
    earlier one's evidence."""
    ev = {"at": datetime.now(timezone.utc).isoformat(), "run_id": run_id, "step": step,
          "outcome": outcome, "reasons": (reasons or [])[:50], **extra}
    cur.execute(f"""UPDATE {STATE_TABLE}
                    SET details = jsonb_set(details, '{{events}}',
                                            COALESCE(details->'events', '[]'::jsonb) || %s::jsonb),
                        updated_at = now()
                    WHERE id = %s""", (json.dumps([ev], default=str), sid))


def _finish(conn, sid, run_id=None, step=None, reasons=None, **fields):
    with conn.cursor() as cur:
        _state_update(cur, sid, **fields)
        if step:
            _event(cur, sid, run_id, step, fields.get("status"), reasons)
    conn.commit()


def _abandon_stale(conn, est_id, target, run_id) -> int:
    """A RUNNING row from another run means that process died before its data
    transaction committed (REPAIRING is written in the SAME transaction as the
    upserts), so it changed nothing."""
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
    """Items (+ nested modifiers) and history for order_ids. Raises on failure.
    Success here proves only that the calls returned; verify_repairs decides."""
    items, mods = sync_items(context, conn, est_id, run_id, order_ids, modifier_cache,
                             target=target, window_prefix=prefix)
    hist = sync_history(context, conn, est_id, run_id, order_ids, target=target,
                        window_prefix=prefix)
    return {"order_items": items, "modifier_items": mods, "order_history": hist}


# ── retries ─────────────────────────────────────────────────────────────────
def retry_pending(context, conn, est_id, run_id, modifier_cache, target, sync_items,
                  sync_history, fetch_by_id, fetch_pays_by_order) -> list:
    """Re-verify earlier REPAIRING/PARTIAL sweeps of this store. Per row, at most
    SWEEP_MAX_ATTEMPTS attempts in total (one per scheduled run), then
    RETRY_EXHAUSTED. Each attempt: dependents for the pending orders, a fresh
    read-only re-fetch of exactly the repaired records, verify_repairs."""
    with conn.cursor() as cur:
        cur.execute(f"""SELECT id, repaired_order_ids, repaired_payment_ids, pending_dependent_order_ids,
                               unresolved_payment_ids, attempts, details->'review_reasons'
                        FROM {STATE_TABLE}
                        WHERE establishment_id = %s AND target = %s AND status = ANY(%s)
                          AND run_id <> %s ORDER BY id""", (est_id, target, list(RETRYABLE), run_id))
        rows = cur.fetchall()
    conn.commit()
    out = []
    for sid, rep_orders, rep_pays, pending, unresolved, attempts, review_reasons in rows:
        if attempts >= SWEEP_MAX_ATTEMPTS:
            _finish(conn, sid, run_id, "retry", [f"still unverified after {attempts} attempt(s)"],
                    status=RETRY_EXHAUSTED, error=f"still unverified after {attempts} attempt(s); operator review")
            out.append({"id": sid, "status": RETRY_EXHAUSTED})
            continue
        attempt = attempts + 1
        # Count the attempt durably BEFORE doing anything: a crash mid-retry still uses it.
        _finish(conn, sid, run_id, "retry_started", [f"attempt {attempt}"], attempts=attempt, status=PARTIAL)
        status, reasons, evidence = _retry_one(context, conn, sid, est_id, run_id, modifier_cache, target,
                                               list(rep_orders), list(rep_pays), list(pending),
                                               list(unresolved), review_reasons or [], attempt,
                                               sync_items, sync_history, fetch_by_id, fetch_pays_by_order)
        fields = {"status": status, "error": ("; ".join(reasons)[:2000] if reasons else None)}
        if status == VERIFIED:
            fields.update(pending_dependent_order_ids=[],
                          details={"verification": {**evidence, "run_id": run_id, "attempt": attempt,
                                                    "source": "re-fetched from Revel"}})
        _finish(conn, sid, run_id, "retry", reasons, **fields)
        log.log(logging.INFO if status == VERIFIED else logging.ERROR,
                "  [completeness] est=%s retry of sweep %s (attempt %d): %s %s", est_id, sid, attempt,
                status, "; ".join(reasons)[:300])
        out.append({"id": sid, "status": status, "attempt": attempt, "reasons": reasons[:5]})
    return out


def _retry_one(context, conn, sid, est_id, run_id, modifier_cache, target, rep_orders, rep_pays,
               pending, unresolved, review_reasons, attempt, sync_items, sync_history,
               fetch_by_id, fetch_pays_by_order) -> tuple:
    deps = None
    if pending:
        try:
            deps = _dependents(context, conn, est_id, run_id, pending, modifier_cache, target,
                               sync_items, sync_history, prefix=f"completeness_retry_{sid}")
        except Exception as exc:
            conn.rollback()
            return PARTIAL, [f"dependents: {exc}"], {}
    # Authoritative, bounded, read-only re-fetch of exactly what was repaired.
    t = tables(target)
    lp = _rows(conn, _LOCAL_PAYMENTS_BY_ID_SQL.format(table=t["payments"]), (rep_pays,)) if rep_pays else {}
    conn.commit()
    pay_orders = sorted({r["order_id"] for r in lp.values() if r["order_id"]})
    try:
        src_orders = fetch_by_id(context, est_id, sorted(set(rep_orders) | set(pay_orders)), run_id,
                                 date.today(), f"completeness_verify_{sid}_a{attempt}_orders") \
            if (rep_orders or pay_orders) else {}
        src_pays = fetch_pays_by_order(context, est_id, pay_orders, run_id, date.today(),
                                       f"completeness_verify_{sid}_a{attempt}_payments") if pay_orders else {}
    except Exception as exc:
        conn.rollback()
        return PARTIAL, [f"revalidation source not provably complete: {exc}"], {}
    retry, review, evidence = verify_repairs(conn, est_id, target, rep_orders, rep_pays, src_orders,
                                             src_pays, deps, unresolved)
    review += list(review_reasons)
    if review:
        return NEEDS_REVIEW, review + retry, evidence
    if retry:
        return PARTIAL, retry, evidence
    return VERIFIED, [], evidence


# ── the sweep ───────────────────────────────────────────────────────────────
def completeness_sweep(context, conn, est_id: int, run_id: str, modifier_cache: dict,
                       target: str = "shadow_v2", days: int = None, now: datetime = None,
                       primary_ok: bool = True, fetch=None, fetch_by_id=None,
                       fetch_pays_by_order=None, sync_items=None, sync_history=None) -> dict:
    """Returns a stats dict whose "status" is the persisted sweep status and whose
    "summary" is the compact per-store completeness report. Never raises for a
    source problem (it is recorded); unexpected errors propagate to the caller,
    which isolates them."""
    days = SWEEP_DAYS if days is None else days
    if days <= 0:
        return {"enabled": False}
    tables(target)
    import sync_updated as S
    fetch = fetch or P.fetch_all_pages
    fetch_by_id = fetch_by_id or fetch_orders_by_id
    fetch_pays_by_order = fetch_pays_by_order or fetch_payments_by_order
    sync_items = sync_items or S.sync_order_items_and_modifiers
    sync_history = sync_history or S.sync_order_history
    start, end = sweep_window(now or datetime.now(timezone.utc), days)
    lo_s, hi_s = S.format_revel_dt(start), S.format_revel_dt(end)
    stats = {"enabled": True, "window": [lo_s, hi_s], "status": None}

    if not _state_table_exists(conn):
        log.error("  [completeness] est=%s state table %s missing (migration 66 not applied); "
                  "sweep NOT run", est_id, STATE_TABLE)
        stats["status"] = "NOT_INSTALLED"
        return _summarize(stats)
    if not _try_lock(conn, est_id):
        _state_insert(conn, run_id, est_id, target, start, end, SKIPPED_LOCKED,
                      "another sweep of this store holds the lock")
        stats["status"] = SKIPPED_LOCKED
        return _summarize(stats)
    try:
        stats["abandoned"] = _abandon_stale(conn, est_id, target, run_id)
        if not primary_ok:
            _state_insert(conn, run_id, est_id, target, start, end, SKIPPED_PRIMARY_FAILED,
                          "the regular sync of this store failed in this run")
            stats["status"] = SKIPPED_PRIMARY_FAILED
            return _summarize(stats)
        sid = _state_insert(conn, run_id, est_id, target, start, end)
        stats["sweep_id"] = sid
        stats["status"] = _sweep(context, conn, sid, est_id, run_id, modifier_cache, target,
                                 start, end, lo_s, hi_s, stats, fetch, fetch_by_id,
                                 sync_items, sync_history)
        # Retries run AFTER this run's sweep, so a record whose source changed
        # since an earlier partial repair has already been re-repaired (in the
        # window) before it is re-verified against a fresh re-fetch.
        stats["retries"] = retry_pending(context, conn, est_id, run_id, modifier_cache, target,
                                         sync_items, sync_history, fetch_by_id, fetch_pays_by_order)
        return _summarize(stats)
    finally:
        _unlock(conn, est_id)


def _summarize(stats: dict) -> dict:
    """The per-store completeness line kept separate from the primary sync result."""
    retries = stats.get("retries") or []
    stats["summary"] = {
        "status": stats.get("status"),
        "missing": (stats.get("orders_missing") or 0) + (stats.get("payments_missing") or 0),
        "stale": (stats.get("orders_stale") or 0) + (stats.get("payments_stale") or 0),
        "repaired": len(stats.get("repaired_order_ids_all") or []) + len(stats.get("repaired_payment_ids_all") or []),
        "awaiting_verification": stats.get("status") in (REPAIRING, PARTIAL),
        "source_incomplete": stats.get("status") == SOURCE_INCOMPLETE,
        "unresolved_payments": len(stats.get("unresolved_payment_ids") or []),
        "needs_review": stats.get("status") == NEEDS_REVIEW,
        "retries": {s: sum(1 for r in retries if r["status"] == s)
                    for s in (VERIFIED, PARTIAL, NEEDS_REVIEW, RETRY_EXHAUSTED)
                    if any(r["status"] == s for r in retries)},
    }
    stats.pop("repaired_order_ids_all", None)
    stats.pop("repaired_payment_ids_all", None)
    return stats


def _sweep(context, conn, sid, est_id, run_id, modifier_cache, target, start, end, lo_s, hi_s,
           stats, fetch, fetch_by_id, sync_items, sync_history) -> str:
    t = tables(target)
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
        _finish(conn, sid, run_id, "fetch", [str(exc)], status=SOURCE_INCOMPLETE, error=str(exc)[:2000])
        stats["error"] = str(exc)
        return SOURCE_INCOMPLETE

    # 2. compare
    loc_orders = _rows(conn, _LOCAL_ORDERS_SQL.format(table=t["orders"]), (est_id, start, end))
    loc_pays = _rows(conn, _LOCAL_PAYMENTS_SQL.format(table=t["payments"]), (est_id, start, end))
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
            linked = fetch_by_id(context, est_id, linked_ids, run_id, date.today(), "completeness_linked")
        except Exception as exc:
            conn.rollback()
            log.error("  [completeness] est=%s linked orders not resolvable, nothing written: %s",
                      est_id, exc)
            _finish(conn, sid, run_id, "linked_orders", [str(exc)], status=SOURCE_INCOMPLETE,
                    error=f"linked orders: {exc}"[:2000])
            stats["error"] = str(exc)
            return SOURCE_INCOMPLETE
    loc_linked = _rows(conn, _LOCAL_ORDERS_BY_ID_SQL.format(table=t["orders"]), (list(linked),)) if linked else {}
    conn.commit()
    d_linked = diff_orders(list(linked.values()), loc_linked)
    resolvable = {**src_by_id, **linked}
    unresolved = sorted(p["id"] for p, _ in d_pays if P.extract_id(p.get("order")) not in resolvable)
    unresolved_set = set(unresolved)
    pays_to_write = [(p, w) for p, w in d_pays if p["id"] not in unresolved_set]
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
    review_reasons = ([f"{len(local_only_o)} local order(s) not in the source window"] if local_only_o else []) \
        + ([f"{len(local_only_p)} local payment(s) not in the source window"] if local_only_p else []) \
        + ([f"payment(s) moved to another order upstream: {reassigned[:20]}"] if reassigned else []) \
        + ([f"payment(s) whose order cannot be resolved (not written): {unresolved[:20]}"] if unresolved else [])
    details = {"orders": {str(o["id"]): w for o, w in orders_to_write[:200]},
               "payments": {str(p["id"]): w for p, w in d_pays[:200]},
               "payments_order_reassigned": reassigned[:200], "review_reasons": review_reasons}
    if local_only_o or local_only_p:
        log.warning("  [completeness] est=%s local rows not in the source window (reported, never "
                    "deleted): orders=%s payments=%s", est_id, local_only_o[:20], local_only_p[:20])
    if unresolved:
        log.error("  [completeness] est=%s payment(s) whose order cannot be resolved, NOT written: %s",
                  est_id, unresolved[:20])

    n = len(orders_to_write) + len(pays_to_write)
    if n > SWEEP_MAX_REPAIRS:
        log.error("  [completeness] est=%s %d differences exceed REVEL_COMPLETENESS_MAX_REPAIRS=%d; "
                  "NOT applying", est_id, n, SWEEP_MAX_REPAIRS)
        _finish(conn, sid, run_id, "compare", [f"{n} differences > {SWEEP_MAX_REPAIRS}"], status=BLOCKED,
                error=f"{n} differences > {SWEEP_MAX_REPAIRS}", details=details, **counts)
        stats["error"] = "too_many_differences"
        return BLOCKED
    if n == 0:
        status = NEEDS_REVIEW if review_reasons else VERIFIED
        _finish(conn, sid, run_id, "compare", review_reasons, status=status, details=details,
                error=("; ".join(review_reasons)[:2000] or None), **counts)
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
    repaired_pays = [p["id"] for p, _ in pays_to_write]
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
                          repaired_payment_ids=repaired_pays, pending_dependent_order_ids=repaired_orders,
                          feature_dates=feature_dates, reconciliation_dates=recon_dates,
                          details=details, **counts)
            _event(cur, sid, run_id, "repair", REPAIRING,
                   [f"{len(repaired_orders)} order(s), {len(repaired_pays)} payment(s) upserted"])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    stats.update(applied=True, repaired_order_ids=repaired_orders[:50], repaired_payment_ids=repaired_pays[:50],
                 repaired_order_ids_all=repaired_orders, repaired_payment_ids_all=repaired_pays,
                 feature_dates=sorted(feature_dates), reconciliation_dates=sorted(recon_dates))

    # 5. dependents, then verification against this run's authoritative source
    deps = None
    if repaired_orders:
        try:
            deps = _dependents(context, conn, est_id, run_id, repaired_orders, modifier_cache, target,
                               sync_items, sync_history, prefix="completeness")
            stats["dependents"] = deps
        except Exception as exc:
            conn.rollback()
            log.error("  [completeness] est=%s dependents incomplete, will retry next run: %s", est_id, exc)
            _finish(conn, sid, run_id, "dependents", [str(exc)], status=PARTIAL, error=str(exc)[:2000])
            stats["error"] = str(exc)
            return PARTIAL
    src_pays_by_id = {p["id"]: p for p in src_pays}
    retry, review, evidence = verify_repairs(conn, est_id, target, repaired_orders, repaired_pays,
                                             resolvable, src_pays_by_id, deps)
    review += review_reasons
    if review:
        status, reasons = NEEDS_REVIEW, review + retry
    elif retry:
        status, reasons = PARTIAL, retry
    else:
        status, reasons = VERIFIED, []
    fields = {"status": status, "error": ("; ".join(reasons)[:2000] if reasons else None)}
    if status == VERIFIED:
        fields.update(pending_dependent_order_ids=[],
                      details={"verification": {**evidence, "run_id": run_id, "attempt": 0,
                                                "source": "this run's complete fetch"}})
    _finish(conn, sid, run_id, "verify", reasons, **fields)
    if status != VERIFIED:
        log.error("  [completeness] est=%s repairs not verified (%s): %s", est_id, status,
                  "; ".join(reasons)[:300])
    return status
