#!/usr/bin/env python3
"""Revel completeness sweep against a REAL PostgreSQL schema (isolated test DB).

Exercises revel_completeness.completeness_sweep end-to-end with the canonical
row builders and upserts, the real feature_recompute_queue, migration 66's
state table, PostgreSQL advisory locks and real transaction rollback. Revel
and the dependent fetchers are fakes, so no network is used.

Requires REVEL_SWEEP_TEST_DSN pointing at a THROWAWAY database whose schema has
orders_v2, payments_v2, order_items_v2, feature_recompute_queue, sync_state,
establishments (ids 6, 7) and migrations/66 applied. It refuses to run against
the production database (name 'laynes' or port 5432), and every test starts
from an emptied set of tables.

Covers (synthetic fixtures shaped like the 2026-11-22 Ella case):
  A. missing / late-visible records, no-difference run, duplicate / partial /
     timeout source -> nothing written
  B. business dates: same-day, prepaid future order, midnight crossing, refund
     against an older order (negative amount), order outside the window,
     unresolvable order, payment without an order
  C. crash and retry: crash before any write, after the order upsert, after the
     payment upsert, after commit (before dependents); items / modifiers /
     history failure; retry after partial; retry exhaustion; repeated sweep is
     a no-op; mass-difference guard; lock; primary-sync failure; missing table
  D. watermarks (sync_state) never touched; nothing deleted
Run: REVEL_SWEEP_TEST_DSN=... venv/bin/python tests/test_revel_completeness_db.py
"""
import os
import sys
from datetime import date, datetime, timezone

DSN = os.environ.get("REVEL_SWEEP_TEST_DSN")
if not DSN:
    print("SKIPPED: REVEL_SWEEP_TEST_DSN not set (needs an isolated test database)")
    sys.exit(0)
if "dbname=laynes " in DSN + " " or "port=5432" in DSN or DSN.rstrip().endswith("/laynes"):
    print("REFUSING: REVEL_SWEEP_TEST_DSN looks like the production database")
    sys.exit(2)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.chdir(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import psycopg2  # noqa: E402
import pipeline as P  # noqa: E402
import revel_completeness as C  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok)))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if not ok and detail is not None and detail != "" else ""))


NOW = datetime(2026, 11, 29, 15, 10, tzinfo=timezone.utc)      # window 11-22 00:00 CT .. 11-29 09:08 CT
EST = 7
_REAL = {"upsert_orders": P.upsert_orders, "upsert_payments": P.upsert_payments,
         "enqueue": C.dirty_date_queue.enqueue_dirty_dates}


class Crash(BaseException):
    """Simulated process death: not an Exception, so no handler swallows it."""


def connect():
    c = psycopg2.connect(DSN)
    with c.cursor() as cur:
        cur.execute("SELECT current_database(), inet_server_port()")
        db, port = cur.fetchone()
    assert db != "laynes" and port != 5432, "refusing production"
    c.commit()
    return c


def q(conn, sql, params=None):
    with conn.cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall() if cur.description else None
    conn.commit()
    return rows


def reset(conn):
    P.upsert_orders, P.upsert_payments = _REAL["upsert_orders"], _REAL["upsert_payments"]
    C.dirty_date_queue.enqueue_dirty_dates = _REAL["enqueue"]
    q(conn, "TRUNCATE revel_completeness_sweeps, feature_recompute_queue, order_items_v2, "
            "payments_v2, sync_state RESTART IDENTITY CASCADE")
    q(conn, "TRUNCATE orders_v2 CASCADE")
    q(conn, "INSERT INTO sync_state (resource, establishment_id, window_start, window_end, status, "
            "last_run_id) VALUES ('orders_v2', 7, '2026-11-27 15:00+00', '2026-11-29 15:08+00', "
            "'success', 'wm-run')")


def ro(i, created, *, updated=None, closed=True, total="10.00", due=0.0, deleted=False):
    return {"id": i, "created_date": created, "updated_date": updated or created, "closed": closed,
            "deleted": deleted, "final_total": total, "remaining_due": due,
            "establishment": "/enterprise/Establishment/7/"}


def rp(i, order, created, amount, *, updated=None):
    return {"id": i, "order": (f"/resources/Order/{order}/" if order else None),
            "created_date": created, "updated_date": updated or created, "payment_date": created,
            "amount": amount, "tip": "0.000000", "refunded": False, "deleted": False,
            "establishment": "/enterprise/Establishment/7/", "payment_type": 2}


def seed(conn, orders=(), pays=()):
    """Put records into the local v2 tables with the canonical builders."""
    import sync_updated as S
    with conn.cursor() as cur:
        if orders:
            P.upsert_orders(cur, [P.build_order_row(o, EST, date(2026, 11, 29)) for o in orders],
                            target="shadow_v2")
        if pays:
            P.upsert_payments(cur, [S.build_payment_row(p, date(2026, 11, 29)) for p in pays],
                              target="shadow_v2")
        cur.execute("INSERT INTO order_items_v2 (id, order_id, establishment_id, created_date, ingestion_date) "
                    "SELECT id * 10, id, establishment_id, created_date, current_date FROM orders_v2 "
                    "ON CONFLICT DO NOTHING")
    conn.commit()


class Revel:
    """Fake Revel: created_date-window paging with honest or broken metadata."""

    def __init__(self, orders, pays, mode=None):
        self.orders, self.pays, self.mode, self.calls, self.by_id_calls = orders, pays, mode, [], []

    def fetch(self, context, endpoint, params, label="", resource=None, meta_out=None, **kw):
        res = endpoint.rstrip("/").split("/")[-1]
        self.calls.append((res, dict(params), kw.get("window_key")))
        if self.mode == "crash_fetch":
            raise Crash()
        src = self.orders if res == "Order" else self.pays
        rows = sorted((dict(r) for r in src
                       if params["created_date__gte"] <= r["created_date"] < params["created_date__lt"]),
                      key=lambda r: r["id"])
        n = len(rows)
        if meta_out is not None:
            meta_out.update(total_counts=[n], pages=1, stopped_on_empty_page=False)
        if self.mode == "duplicate" and res == "Payment" and rows:
            rows.append(dict(rows[0]))
            meta_out["total_counts"] = [n + 1]
        if self.mode == "partial" and res == "Payment":
            meta_out.update(total_counts=[n + 1000, n + 1000], pages=2, stopped_on_empty_page=True)
        if self.mode == "timeout" and res == "Payment":
            raise RuntimeError("Timeout 30000ms exceeded at offset 1000")
        return rows

    def fetch_by_id(self, context, est, ids, run_id, d):
        self.by_id_calls.append(list(ids))
        if self.mode == "by_id_fails":
            raise C.SourceIncomplete("linked orders: id__in not honoured")
        return {o["id"]: dict(o) for o in self.orders if o["id"] in ids}


class Deps:
    def __init__(self, mode=None):
        self.mode, self.item_calls, self.hist_calls = mode, [], []

    def items(self, context, conn, est, run_id, ids, cache, target="shadow_v2", window_prefix=None):
        self.item_calls.append((list(ids), window_prefix))
        if self.mode == "crash_items":
            raise Crash()
        if self.mode == "items":
            raise RuntimeError("HTTP 502 fetching OrderItems")
        with conn.cursor() as cur:
            if self.mode != "no_items":
                cur.execute("INSERT INTO order_items_v2 (id, order_id, establishment_id, created_date, "
                            "ingestion_date) SELECT id * 10, id, establishment_id, created_date, current_date "
                            "FROM orders_v2 WHERE id = ANY(%s) ON CONFLICT DO NOTHING", (list(ids),))
            if self.mode == "modifiers":
                raise RuntimeError("modifier_items_v2 upsert failed")   # same txn as the items
        conn.commit()
        return {"rows_affected": len(ids)}, {"rows_affected": 0}

    def history(self, context, conn, est, run_id, ids, target="shadow_v2", window_prefix=None):
        self.hist_calls.append(list(ids))
        if self.mode == "history":
            raise RuntimeError("HTTP 503 fetching OrderHistory")
        return {"rows_affected": len(ids)}


def sweep(conn, revel, deps=None, run_id="run-1", **kw):
    deps = deps or Deps()
    return C.completeness_sweep(None, conn, EST, run_id, {}, target="shadow_v2", days=7, now=NOW,
                                fetch=revel.fetch, fetch_by_id=revel.fetch_by_id,
                                sync_items=deps.items, sync_history=deps.history, **kw)


def state(conn, run_id=None):
    rows = q(conn, "SELECT id, run_id, status, attempts, repaired_order_ids, repaired_payment_ids, "
                   "pending_dependent_order_ids, unresolved_payment_ids, feature_dates, "
                   "reconciliation_dates, error FROM revel_completeness_sweeps ORDER BY id")
    keys = ["id", "run_id", "status", "attempts", "orders", "payments", "pending", "unresolved",
            "feature", "recon", "error"]
    out = [dict(zip(keys, r)) for r in rows]
    return [r for r in out if run_id is None or r["run_id"] == run_id]


def queued(conn):
    return sorted(r[0] for r in q(conn, "SELECT business_date FROM feature_recompute_queue"))


def local_order(conn, i):
    r = q(conn, "SELECT closed, remaining_due, final_total FROM orders_v2 WHERE id = %s", (i,))
    return r[0] if r else None


def local_pay_ids(conn):
    return sorted(r[0] for r in q(conn, "SELECT id FROM payments_v2"))


def watermark(conn):
    return q(conn, "SELECT window_start, window_end, status, last_run_id FROM sync_state")


D = date.fromisoformat
# The Ella shape: order closed upstream, still open locally; payment never seen locally.
ELLA_O_LOCAL = ro(19498515, "2026-11-22T13:40:36", updated="2026-11-22T13:43:50", closed=False,
                  total="18.06", due=18.06)
ELLA_O_SRC = {**ELLA_O_LOCAL, "closed": True, "remaining_due": 0.0}
ELLA_P = rp(11433668, 19498515, "2026-11-22T13:43:22", "18.060000")
OK_O = ro(19498001, "2026-11-22T12:00:00", total="9.99")
OK_P = rp(11433001, 19498001, "2026-11-22T12:05:00", "9.99")

conn = connect()

print("A. missing and late-visible records")
reset(conn)
seed(conn, [ELLA_O_LOCAL, OK_O], [OK_P])
wm0 = watermark(conn)
rv, dp = Revel([ELLA_O_SRC, OK_O], [ELLA_P, OK_P]), Deps()
st = sweep(conn, rv, dp)
s = state(conn)[0]
check("Ella: order closed and payment inserted", local_order(conn, 19498515)[0] is True
      and 11433668 in local_pay_ids(conn), (local_order(conn, 19498515), local_pay_ids(conn)))
check("Ella: status VERIFIED, exactly the 2 records repaired", s["status"] == "VERIFIED"
      and s["orders"] == [19498515] and s["payments"] == [11433668], s)
check("Ella: feature recompute queued for the ORDER's business date only", queued(conn) == [D("2026-11-22")]
      and s["feature"] == [D("2026-11-22")], (queued(conn), s))
check("Ella: dependents fetched only for the repaired order, own archive prefix",
      dp.item_calls == [([19498515], "completeness")] and dp.hist_calls == [[19498515]], dp.item_calls)
check("Ella: no Order-by-id lookup needed (order inside the window)", rv.by_id_calls == [])
check("source pages requested with order_by=id and window_key=completeness",
      all(c[1]["order_by"] == "id" and c[2] == "completeness" for c in rv.calls), rv.calls)
check("watermark (sync_state) untouched", watermark(conn) == wm0)

print("   no differences / repeated sweep")
q(conn, "DELETE FROM feature_recompute_queue")
dp2 = Deps()
st2 = sweep(conn, rv, dp2, run_id="run-2")
s2 = state(conn, "run-2")[0]
check("second sweep: VERIFIED, nothing repaired, nothing queued, no dependents",
      s2["status"] == "VERIFIED" and s2["orders"] == [] and s2["payments"] == [] and queued(conn) == []
      and dp2.item_calls == [], (s2, queued(conn)))

print("   late-visible payment several days after creation")
reset(conn)
seed(conn, [OK_O], [])
late = rp(11433002, 19498001, "2026-11-23T10:00:00", "9.99")     # first visible on a later run
st = sweep(conn, Revel([OK_O], []), run_id="r-a")
check("run 1 (payment not yet visible): VERIFIED, nothing written", state(conn, "r-a")[0]["status"] == "VERIFIED"
      and local_pay_ids(conn) == [])
st = sweep(conn, Revel([OK_O], [late]), run_id="r-b")
check("run 2 (now visible, updated_date unchanged): payment inserted, VERIFIED",
      local_pay_ids(conn) == [11433002] and state(conn, "r-b")[0]["status"] == "VERIFIED")

print("   existing local record differs from Revel")
reset(conn)
seed(conn, [OK_O], [OK_P])
changed = {**OK_P, "amount": "10.49", "updated_date": "2026-11-22T12:05:00"}
sweep(conn, Revel([OK_O], [changed]))
amt = q(conn, "SELECT amount FROM payments_v2 WHERE id = 11433001")[0][0]
check("payment amount corrected to the source value", float(amt) == 10.49, amt)

print("   source not provably complete -> nothing written")
for mode, label in (("duplicate", "duplicate API records"), ("partial", "partial pagination"),
                    ("timeout", "timeout after earlier successful pages")):
    reset(conn)
    seed(conn, [ELLA_O_LOCAL, OK_O], [OK_P])
    st = sweep(conn, Revel([ELLA_O_SRC, OK_O], [ELLA_P, OK_P], mode=mode))
    s = state(conn)[0]
    check(f"{label}: SOURCE_INCOMPLETE, order still open, payment absent, nothing queued",
          s["status"] == "SOURCE_INCOMPLETE" and local_order(conn, 19498515)[0] is False
          and 11433668 not in local_pay_ids(conn) and queued(conn) == [], (s, st.get("error")))

print("B. business dates")
reset(conn)
seed(conn, [OK_O], [])
same = rp(11500001, 19498001, "2026-11-22T12:06:00", "9.99")
sweep(conn, Revel([OK_O], [same]))
s = state(conn)[0]
check("same-day payment: recon dates {11-22}; no feature recompute (features never read payments)",
      s["recon"] == [D("2026-11-22")] and s["feature"] == [] and queued(conn) == [], s)

reset(conn)
prepaid_o = ro(19623204, "2026-11-30T03:00:00", total="171.01")       # pickup day, after the window
prepaid_p = rp(11500002, 19623204, "2026-11-27T10:39:52", "171.01")
seed(conn, [prepaid_o], [])
rv = Revel([prepaid_o], [prepaid_p])
sweep(conn, rv)
s = state(conn)[0]
check("prepaid future order: order fetched by id (outside the window), payment written",
      rv.by_id_calls == [[19623204]] and local_pay_ids(conn) == [11500002], rv.by_id_calls)
check("prepaid: recon dates = payment day 11-27 + order day 11-30; order unchanged -> no recompute",
      s["recon"] == [D("2026-11-27"), D("2026-11-30")] and s["feature"] == [] and s["status"] == "VERIFIED", s)

reset(conn)
mid_o = ro(19651891, "2026-11-27T23:58:11", total="42.34")
mid_p = rp(11500003, 19651891, "2026-11-28T00:00:34", "42.34")
seed(conn, [mid_o], [])
sweep(conn, Revel([mid_o], [mid_p]))
s = state(conn)[0]
check("midnight crossing: recon dates 11-27 (order) and 11-28 (payment)",
      s["recon"] == [D("2026-11-27"), D("2026-11-28")] and s["status"] == "VERIFIED", s)

reset(conn)
old_local = ro(19072560, "2026-11-04T12:00:00", total="15.80")
old_src = {**old_local, "final_total": "0.000000", "updated_date": "2026-11-25T20:56:12"}
refund = rp(11500004, 19072560, "2026-11-25T20:56:12", "-15.800000")
seed(conn, [old_local], [rp(11300000, 19072560, "2026-11-04T12:01:00", "15.80")])
rv = Revel([old_src], [refund])
sweep(conn, rv)
s = state(conn)[0]
amt = q(conn, "SELECT amount FROM payments_v2 WHERE id = 11500004")[0][0]
check("refund against an older order: negative amount stored as negative", float(amt) == -15.80, amt)
check("refund: old order fetched by id and its zeroed total repaired",
      rv.by_id_calls == [[19072560]] and float(local_order(conn, 19072560)[2]) == 0.0, local_order(conn, 19072560))
check("refund: feature recompute for the OLD order's date; recon dates 11-04 and 11-25",
      queued(conn) == [D("2026-11-04")] and s["feature"] == [D("2026-11-04")]
      and s["recon"] == [D("2026-11-04"), D("2026-11-25")], (queued(conn), s))

reset(conn)
orphan = rp(11500005, 19999999, "2026-11-24T09:00:00", "5.00")       # order not in Revel either
noorder = rp(11500006, None, "2026-11-24T09:05:00", "6.00")
rv = Revel([OK_O], [orphan, noorder, OK_P])
seed(conn, [OK_O], [])
sweep(conn, rv)
s = state(conn)[0]
check("unresolvable order / payment without order: not written, NEEDS_REVIEW, listed",
      s["status"] == "NEEDS_REVIEW" and sorted(s["unresolved"]) == [11500005, 11500006]
      and local_pay_ids(conn) == [11433001], (s, local_pay_ids(conn)))

reset(conn)
seed(conn, [OK_O], [])
rv = Revel([OK_O], [rp(11500007, 19623299, "2026-11-24T09:00:00", "5.00")], mode="by_id_fails")
sweep(conn, rv)
check("linked-order lookup fails -> SOURCE_INCOMPLETE, nothing written",
      state(conn)[0]["status"] == "SOURCE_INCOMPLETE" and local_pay_ids(conn) == [])

print("C. crash and retry")
for where, label in (("fetch", "crash before any write"), ("orders", "crash after the order upsert"),
                     ("payments", "crash after the payment upsert")):
    reset(conn)
    seed(conn, [ELLA_O_LOCAL, OK_O], [OK_P])
    rv = Revel([ELLA_O_SRC, OK_O], [ELLA_P, OK_P], mode="crash_fetch" if where == "fetch" else None)
    if where == "orders":
        def _o(cur, rows, target="production"):
            _REAL["upsert_orders"](cur, rows, target=target)
            raise Crash()
        P.upsert_orders = _o
    if where == "payments":
        def _p(cur, rows, target="production"):
            _REAL["upsert_payments"](cur, rows, target=target)
            raise Crash()
        P.upsert_payments = _p
    try:
        sweep(conn, rv, run_id="dies")
        died = False
    except Crash:
        died = True
    conn.close()                                     # the process is gone
    conn = connect()
    P.upsert_orders, P.upsert_payments = _REAL["upsert_orders"], _REAL["upsert_payments"]
    s = state(conn, "dies")[0]
    check(f"{label}: nothing persisted (order open, payment absent, nothing queued), state RUNNING",
          died and local_order(conn, 19498515)[0] is False and 11433668 not in local_pay_ids(conn)
          and queued(conn) == [] and s["status"] == "RUNNING", s)
    sweep(conn, Revel([ELLA_O_SRC, OK_O], [ELLA_P, OK_P]), run_id="next")
    check(f"{label}: next run marks it ABANDONED and repairs -> VERIFIED",
          state(conn, "dies")[0]["status"] == "ABANDONED" and state(conn, "next")[0]["status"] == "VERIFIED"
          and local_order(conn, 19498515)[0] is True)

reset(conn)
seed(conn, [ELLA_O_LOCAL, OK_O], [OK_P])
try:
    sweep(conn, Revel([ELLA_O_SRC, OK_O], [ELLA_P, OK_P]), Deps("crash_items"), run_id="dies")
except Crash:
    pass
conn.close()
conn = connect()
s = state(conn, "dies")[0]
check("crash after commit, before dependents: repairs durable, state REPAIRING, pending = [order]",
      s["status"] == "REPAIRING" and s["pending"] == [19498515] and local_order(conn, 19498515)[0] is True, s)
dp = Deps()
sweep(conn, Revel([ELLA_O_SRC, OK_O], [ELLA_P, OK_P]), dp, run_id="next")
s = state(conn, "dies")[0]
check("next run retries the dependents of that order only -> VERIFIED, attempts 1",
      s["status"] == "VERIFIED" and s["attempts"] == 1 and s["pending"] == []
      and dp.item_calls[0] == ([19498515], f"completeness_retry_{s['id']}"), (s, dp.item_calls))
check("the new sweep itself finds nothing left to repair",
      state(conn, "next")[0]["orders"] == [] and state(conn, "next")[0]["status"] == "VERIFIED")

for mode, label in (("items", "order items fetch fails"), ("modifiers", "modifier upsert fails"),
                    ("history", "order history fetch fails"), ("no_items", "items call returns but rows missing")):
    reset(conn)
    q(conn, "DELETE FROM order_items_v2")
    seed(conn, [OK_O], [OK_P])
    q(conn, "DELETE FROM order_items_v2")
    new_o = ro(19498777, "2026-11-23T11:00:00", total="12.00")
    sweep(conn, Revel([OK_O, new_o], [OK_P]), Deps(mode), run_id="p1")
    s = state(conn, "p1")[0]
    check(f"{label}: PARTIAL (never VERIFIED), pending = [repaired order], order row kept",
          s["status"] == "PARTIAL" and s["pending"] == [19498777] and local_order(conn, 19498777) is not None, s)

sweep(conn, Revel([OK_O, new_o], [OK_P]), Deps(), run_id="p2")
s = state(conn, "p1")[0]
items = q(conn, "SELECT count(*) FROM order_items_v2 WHERE order_id = 19498777")[0][0]
check("retry after partial completion: dependents complete -> VERIFIED, items present",
      s["status"] == "VERIFIED" and items == 1, (s, items))
sweep(conn, Revel([OK_O, new_o], [OK_P]), Deps(), run_id="p3")
check("retry is idempotent: a later run neither retries nor repairs again",
      state(conn, "p1")[0]["attempts"] == 1 and state(conn, "p3")[0]["orders"] == []
      and items == q(conn, "SELECT count(*) FROM order_items_v2 WHERE order_id = 19498777")[0][0])

reset(conn)
seed(conn, [OK_O], [OK_P])
q(conn, "DELETE FROM order_items_v2")
new_o = ro(19498778, "2026-11-23T11:00:00", total="12.00")
for k in range(C.SWEEP_MAX_ATTEMPTS + 2):
    sweep(conn, Revel([OK_O, new_o], [OK_P]), Deps("items"), run_id=f"x{k}")
s = state(conn, "x0")[0]
check(f"retries are bounded: after {C.SWEEP_MAX_ATTEMPTS} failed retries -> RETRY_EXHAUSTED",
      s["status"] == "RETRY_EXHAUSTED" and s["attempts"] == C.SWEEP_MAX_ATTEMPTS, s)

reset(conn)
seed(conn, [ELLA_O_LOCAL, OK_O], [OK_P])
saved = C.SWEEP_MAX_REPAIRS
C.SWEEP_MAX_REPAIRS = 1
sweep(conn, Revel([ELLA_O_SRC, OK_O], [ELLA_P, OK_P]))
C.SWEEP_MAX_REPAIRS = saved
check("mass difference (2 > max 1): BLOCKED, nothing written",
      state(conn)[0]["status"] == "BLOCKED_MASS_DIFFERENCE" and local_order(conn, 19498515)[0] is False
      and 11433668 not in local_pay_ids(conn))

reset(conn)
seed(conn, [ELLA_O_LOCAL, OK_O], [OK_P])
other = connect()
q(other, "SELECT pg_advisory_lock(%s, %s)", (C.LOCK_KEY, EST))
rv = Revel([ELLA_O_SRC, OK_O], [ELLA_P, OK_P])
st = sweep(conn, rv)
check("store already being swept: SKIPPED_LOCKED, no fetch, nothing written",
      st["status"] == "SKIPPED_LOCKED" and rv.calls == [] and 11433668 not in local_pay_ids(conn))
other.close()

rv = Revel([ELLA_O_SRC, OK_O], [ELLA_P, OK_P])
st = sweep(conn, rv, primary_ok=False)
check("regular sync failed this run: SKIPPED_PRIMARY_FAILED, no fetch",
      st["status"] == "SKIPPED_PRIMARY_FAILED" and rv.calls == [])

print("D. nothing deleted; local-only rows reported")
reset(conn)
seed(conn, [ELLA_O_LOCAL, OK_O], [OK_P])
st = sweep(conn, Revel([OK_O], [OK_P]))
check("local order absent from the source: NEEDS_REVIEW, row kept",
      state(conn)[0]["status"] == "NEEDS_REVIEW" and local_order(conn, 19498515) is not None
      and st["local_orders_not_in_source"] == 1, st)

reset(conn)
seed(conn, [OK_O], [OK_P])
moved = {**OK_P, "order": "/resources/Order/19498999/"}
st = sweep(conn, Revel([OK_O], [moved]))
check("payment moved to another order upstream: reported (NEEDS_REVIEW), not rewritten",
      state(conn)[0]["status"] == "NEEDS_REVIEW"
      and q(conn, "SELECT order_id FROM payments_v2 WHERE id = 11433001")[0][0] == 19498001)

q(conn, "ALTER TABLE revel_completeness_sweeps RENAME TO revel_completeness_sweeps_x")
rv = Revel([OK_O], [OK_P])
st = sweep(conn, rv)
q(conn, "ALTER TABLE revel_completeness_sweeps_x RENAME TO revel_completeness_sweeps")
check("migration 66 not applied: NOT_INSTALLED, no fetch, nothing written",
      st["status"] == "NOT_INSTALLED" and rv.calls == [])

conn.close()
passed = sum(1 for _, ok in results if ok)
print(f"\n{passed}/{len(results)} passed")
sys.exit(0 if passed == len(results) else 1)
