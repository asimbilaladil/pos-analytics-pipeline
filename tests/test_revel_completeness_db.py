#!/usr/bin/env python3
"""Revel completeness sweep against a REAL PostgreSQL schema (isolated test DB).

Exercises revel_completeness.completeness_sweep end-to-end with the canonical
row builders and upserts, the real feature_recompute_queue, migration 66's
state table, PostgreSQL advisory locks and real transaction rollback. Revel
and the dependent fetchers are fakes, so no network is used.

Requires REVEL_SWEEP_TEST_DSN pointing at a THROWAWAY database whose schema has
the v2 tables (orders_v2, payments_v2, order_items_v2, modifier_items_v2,
order_history_v2), the legacy tables (orders, payments, order_items,
modifier_items, order_history), feature_recompute_queue, sync_state,
establishments (ids 6, 7) and migrations/66 applied. It refuses to run against
the production database (name 'laynes' or port 5432); every test starts from
emptied tables.

Numbered cases follow the PR #51 final-review brief:
  R1-R10  retry correctness (authoritative re-fetch before VERIFIED)
  C11-C17 crash safety, restart, duplicate and concurrent invocation
  X18-X25 compatibility (Ella, prepaid, midnight, refund, DST, target isolation;
          48h overlap and ±0.5% tolerance are pinned by the unit suite)
  plus source-completeness and mass-difference guards, lock, primary gate,
  missing table, nothing deleted, watermarks untouched.
Run: REVEL_SWEEP_TEST_DSN=... venv/bin/python tests/test_revel_completeness_db.py
"""
import os
import sys
import threading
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
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if not ok and detail != "" else ""))


NOW = datetime(2026, 11, 29, 15, 10, tzinfo=timezone.utc)      # window 11-22 00:00 CT .. 11-29 09:08 CT
EST = 7
_REAL = {"upsert_orders": P.upsert_orders, "upsert_payments": P.upsert_payments,
         "enqueue": C.dirty_date_queue.enqueue_dirty_dates, "verify": C.verify_repairs}
ALL_TABLES = ("revel_completeness_sweeps, feature_recompute_queue, modifier_items_v2, order_history_v2, "
              "order_items_v2, payments_v2, orders_v2, modifier_items, order_history, order_items, payments, "
              "orders, sync_state")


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


def restore():
    P.upsert_orders, P.upsert_payments = _REAL["upsert_orders"], _REAL["upsert_payments"]
    C.dirty_date_queue.enqueue_dirty_dates = _REAL["enqueue"]
    C.verify_repairs = _REAL["verify"]


def reset(conn):
    restore()
    q(conn, f"TRUNCATE {ALL_TABLES} RESTART IDENTITY CASCADE")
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


def seed(conn, orders=(), pays=(), items=True):
    """Put records into the local v2 tables with the canonical builders."""
    import sync_updated as S
    with conn.cursor() as cur:
        if orders:
            P.upsert_orders(cur, [P.build_order_row(o, EST, date(2026, 11, 29)) for o in orders],
                            target="shadow_v2")
        if pays:
            P.upsert_payments(cur, [S.build_payment_row(p, date(2026, 11, 29)) for p in pays],
                              target="shadow_v2")
        if items:
            cur.execute("INSERT INTO order_items_v2 (id, order_id, establishment_id, created_date, ingestion_date) "
                        "SELECT id * 10, id, establishment_id, created_date, current_date FROM orders_v2 "
                        "ON CONFLICT DO NOTHING")
    conn.commit()


class Revel:
    """Fake Revel. `orders`/`pays` are the live source; `stale_window` makes the
    created_date window return an older snapshot while by-id lookups see the
    live one (a source that changed after the window was read)."""

    def __init__(self, orders, pays, mode=None):
        self.orders, self.pays, self.mode = orders, pays, mode
        self.stale_window = None
        self.calls, self.by_id_calls, self.by_order_calls = [], [], []
        self.block = None

    def fetch(self, context, endpoint, params, label="", resource=None, meta_out=None, **kw):
        res = endpoint.rstrip("/").split("/")[-1]
        self.calls.append((res, dict(params), kw.get("window_key")))
        if self.block:
            self.block()
        if self.mode == "crash_fetch":
            raise Crash()
        view = self.stale_window or {"Order": self.orders, "Payment": self.pays}
        src = view["Order"] if res == "Order" else view["Payment"]
        rows = sorted((dict(r) for r in src
                       if params["created_date__gte"] <= r["created_date"] < params["created_date__lt"]),
                      key=lambda r: r["id"])
        n = len(rows)
        meta_out.update(total_counts=[n], pages=1, stopped_on_empty_page=False)
        if self.mode == "duplicate" and res == "Payment" and rows:
            rows.append(dict(rows[0]))
            meta_out["total_counts"] = [n + 1]
        if self.mode == "partial" and res == "Payment":
            meta_out.update(total_counts=[n + 1000, n + 1000], pages=2, stopped_on_empty_page=True)
        if self.mode == "timeout" and res == "Payment":
            raise RuntimeError("Timeout 30000ms exceeded at offset 1000")
        return rows

    def fetch_by_id(self, context, est, ids, run_id, d=None, prefix=None):
        self.by_id_calls.append((list(ids), prefix))
        if self.mode == "by_id_fails" or (self.mode == "verify_fails" and prefix.startswith("completeness_verify")):
            raise C.SourceIncomplete(f"{prefix}: id__in not honoured")
        return {o["id"]: dict(o) for o in self.orders if o["id"] in ids}

    def fetch_pays_by_order(self, context, est, order_ids, run_id, d=None, prefix=None):
        self.by_order_calls.append((list(order_ids), prefix))
        if self.mode == "verify_pages":
            raise C.SourceIncomplete(f"{prefix}: order__in not honoured or incomplete (total_count 3, got 2)")
        return {p["id"]: dict(p) for p in self.pays if P.extract_id(p.get("order")) in order_ids}


class Deps:
    """Fake dependents: write items / modifiers / history like the real ones and
    report what they 'fetched'."""

    def __init__(self, mode=None):
        self.mode, self.item_calls, self.hist_calls = mode, [], []

    def items(self, context, conn, est, run_id, ids, cache, target="shadow_v2", window_prefix=None):
        self.item_calls.append((list(ids), window_prefix))
        if self.mode == "crash_items":
            raise Crash()
        if self.mode == "items":
            raise RuntimeError("HTTP 502 fetching OrderItems")
        t = C.tables(target)
        with conn.cursor() as cur:
            if self.mode != "no_items":
                cur.execute(f"INSERT INTO {t['order_items']} (id, order_id, establishment_id, created_date, "
                            "ingestion_date) SELECT id * 10, id, establishment_id, created_date, current_date "
                            f"FROM {t['orders']} WHERE id = ANY(%s) ON CONFLICT DO NOTHING", (list(ids),))
                if self.mode != "lost_modifiers":
                    cur.execute(f"INSERT INTO {t['modifier_items']} (id, order_item_id, order_id, establishment_id, "
                                "created_date) SELECT id * 100, id * 10, id, establishment_id, created_date "
                                f"FROM {t['orders']} WHERE id = ANY(%s) ON CONFLICT DO NOTHING", (list(ids),))
            if self.mode == "modifiers":
                raise RuntimeError("modifier_items_v2 upsert failed")   # same txn as the items
        conn.commit()
        return ({"rows_fetched": len(ids), "rows_affected": len(ids)},
                {"rows_fetched": len(ids), "rows_affected": len(ids)})

    def history(self, context, conn, est, run_id, ids, target="shadow_v2", window_prefix=None):
        self.hist_calls.append(list(ids))
        if self.mode == "history":
            raise RuntimeError("HTTP 503 fetching OrderHistory")
        if self.mode == "crash_history":
            raise Crash()
        t = C.tables(target)
        with conn.cursor() as cur:
            if self.mode != "lost_history":
                cur.execute(f"INSERT INTO {t['order_history']} (id, order_id) SELECT id * 1000, id "
                            f"FROM {t['orders']} WHERE id = ANY(%s) ON CONFLICT DO NOTHING", (list(ids),))
        conn.commit()
        return {"rows_fetched": len(ids), "rows_affected": len(ids)}


def sweep(conn, revel, deps=None, run_id="run-1", now=NOW, target="shadow_v2", **kw):
    deps = deps or Deps()
    return C.completeness_sweep(None, conn, EST, run_id, {}, target=target, days=7, now=now,
                                fetch=revel.fetch, fetch_by_id=revel.fetch_by_id,
                                fetch_pays_by_order=revel.fetch_pays_by_order,
                                sync_items=deps.items, sync_history=deps.history, **kw)


def state(conn, run_id=None):
    rows = q(conn, "SELECT id, run_id, status, attempts, repaired_order_ids, repaired_payment_ids, "
                   "pending_dependent_order_ids, unresolved_payment_ids, feature_dates, "
                   "reconciliation_dates, error, details FROM revel_completeness_sweeps ORDER BY id")
    keys = ["id", "run_id", "status", "attempts", "orders", "payments", "pending", "unresolved",
            "feature", "recon", "error", "details"]
    out = [dict(zip(keys, r)) for r in rows]
    return [r for r in out if run_id is None or r["run_id"] == run_id]


def events(s):
    return [(e["step"], e["outcome"]) for e in (s["details"].get("events") or [])]


def queued(conn):
    return sorted(r[0] for r in q(conn, "SELECT business_date FROM feature_recompute_queue"))


def local_order(conn, i, table="orders_v2"):
    r = q(conn, f"SELECT closed, remaining_due, final_total FROM {table} WHERE id = %s", (i,))
    return r[0] if r else None


def local_pay_ids(conn, table="payments_v2"):
    return sorted(r[0] for r in q(conn, f"SELECT id FROM {table}"))


def watermark(conn):
    return q(conn, "SELECT window_start, window_end, status, last_run_id FROM sync_state")


def crash_then_reconnect(conn, fn):
    try:
        fn()
        died = False
    except Crash:
        died = True
    conn.close()                                     # the process is gone
    restore()
    return died, connect()


D = date.fromisoformat
ELLA_O_LOCAL = ro(19498515, "2026-11-22T13:40:36", updated="2026-11-22T13:43:50", closed=False,
                  total="18.06", due=18.06)
ELLA_O_SRC = {**ELLA_O_LOCAL, "closed": True, "remaining_due": 0.0}
ELLA_P = rp(11433668, 19498515, "2026-11-22T13:43:22", "18.060000")
OK_O = ro(19498001, "2026-11-22T12:00:00", total="9.99")
OK_P = rp(11433001, 19498001, "2026-11-22T12:05:00", "9.99")
NEW_O = ro(19498777, "2026-11-23T11:00:00", total="12.00")
NEW_P = rp(11500100, 19498777, "2026-11-23T11:01:00", "12.00")

conn = connect()

# ─────────────────────────────────────────────────────────────────────────────
print("X18. Ella late-visible payment (and the basics)")
reset(conn)
seed(conn, [ELLA_O_LOCAL, OK_O], [OK_P])
wm0 = watermark(conn)
rv, dp = Revel([ELLA_O_SRC, OK_O], [ELLA_P, OK_P]), Deps()
st = sweep(conn, rv, dp)
s = state(conn)[0]
check("Ella: order closed and payment inserted", local_order(conn, 19498515)[0] is True
      and 11433668 in local_pay_ids(conn), (local_order(conn, 19498515), local_pay_ids(conn)))
check("Ella: VERIFIED with persisted evidence from this run's complete fetch",
      s["status"] == "VERIFIED" and s["orders"] == [19498515] and s["payments"] == [11433668]
      and s["details"]["verification"]["source"] == "this run's complete fetch"
      and s["details"]["verification"]["items"] >= 1, s)
check("Ella: feature recompute queued for the ORDER's business date only",
      queued(conn) == [D("2026-11-22")] and s["feature"] == [D("2026-11-22")], (queued(conn), s["feature"]))
check("Ella: dependents fetched only for the repaired order, own archive prefix",
      dp.item_calls == [([19498515], "completeness")] and dp.hist_calls == [[19498515]], dp.item_calls)
check("Ella: event history repair -> verify", events(s) == [("repair", "REPAIRING"), ("verify", "VERIFIED")],
      events(s))
check("Ella: per-store summary separates completeness from the primary sync",
      st["summary"]["status"] == "VERIFIED" and st["summary"]["missing"] == 1 and st["summary"]["stale"] == 1
      and st["summary"]["repaired"] == 2 and st["summary"]["awaiting_verification"] is False, st["summary"])
check("watermark (sync_state) untouched", watermark(conn) == wm0)
q(conn, "DELETE FROM feature_recompute_queue")
dp2 = Deps()
sweep(conn, rv, dp2, run_id="run-2")
s2 = state(conn, "run-2")[0]
check("C16 duplicate/repeated invocation: nothing repaired, queued or re-fetched",
      s2["status"] == "VERIFIED" and s2["orders"] == [] and queued(conn) == [] and dp2.item_calls == [])

print("   late-visible several days later; local record differing; source not provably complete")
reset(conn)
seed(conn, [OK_O], [])
late = rp(11433002, 19498001, "2026-11-23T10:00:00", "9.99")
sweep(conn, Revel([OK_O], []), run_id="r-a")
sweep(conn, Revel([OK_O], [late]), run_id="r-b")
check("payment first visible on a later run (updated_date unchanged) is inserted, VERIFIED",
      local_pay_ids(conn) == [11433002] and state(conn, "r-b")[0]["status"] == "VERIFIED")
reset(conn)
seed(conn, [OK_O], [OK_P])
sweep(conn, Revel([OK_O], [{**OK_P, "amount": "10.49"}]))
check("existing local payment differing from Revel corrected",
      float(q(conn, "SELECT amount FROM payments_v2 WHERE id = 11433001")[0][0]) == 10.49)
for mode, label in (("duplicate", "duplicate API records"), ("partial", "partial pagination"),
                    ("timeout", "timeout after earlier successful pages")):
    reset(conn)
    seed(conn, [ELLA_O_LOCAL, OK_O], [OK_P])
    st = sweep(conn, Revel([ELLA_O_SRC, OK_O], [ELLA_P, OK_P], mode=mode))
    s = state(conn)[0]
    check(f"{label}: SOURCE_INCOMPLETE, nothing written, summary flags it",
          s["status"] == "SOURCE_INCOMPLETE" and local_order(conn, 19498515)[0] is False
          and 11433668 not in local_pay_ids(conn) and queued(conn) == []
          and st["summary"]["source_incomplete"] is True, s["status"])

# ─────────────────────────────────────────────────────────────────────────────
print("R1-R10. retry correctness")


def partial_run(conn, rv, mode="items", run_id="p1"):
    """A repair whose dependents fail: PARTIAL with the repaired ids durable."""
    sweep(conn, rv, Deps(mode), run_id=run_id)
    return state(conn, run_id)[0]


reset(conn)
seed(conn, [OK_O], [OK_P])
rv = Revel([OK_O, NEW_O], [OK_P, NEW_P])
s = partial_run(conn, rv)
check("setup: items fail -> PARTIAL, order + payment repaired, order pending",
      s["status"] == "PARTIAL" and s["orders"] == [19498777] and s["payments"] == [11500100]
      and s["pending"] == [19498777], s)
st = sweep(conn, rv, Deps(), run_id="p2")
s = state(conn, "p1")[0]
check("R1 dependents complete + authoritative re-fetch matches -> VERIFIED",
      s["status"] == "VERIFIED" and s["attempts"] == 1 and s["pending"] == [], s)
check("R1 the re-fetch read exactly the repaired order (id__in) and its payments (order__in)",
      ([19498777], "completeness_verify_1_a1_orders") in rv.by_id_calls
      and ([19498777], "completeness_verify_1_a1_payments") in rv.by_order_calls, (rv.by_id_calls, rv.by_order_calls))
check("R1 verification evidence persisted (re-fetched source, attempt 1, items/modifiers/history counted)",
      s["details"]["verification"]["source"] == "re-fetched from Revel" and s["details"]["verification"]["attempt"] == 1
      and s["details"]["verification"]["modifiers"] == 1 and s["details"]["verification"]["history"] == 1,
      s["details"].get("verification"))
check("R1 the earlier failure evidence is kept (append-only events)",
      events(s) == [("repair", "REPAIRING"), ("dependents", "PARTIAL"), ("retry_started", "PARTIAL"),
                    ("retry", "VERIFIED")], events(s))
check("R1 run summary reports the retry outcome", st["summary"]["retries"] == {"VERIFIED": 1}, st["summary"])

# R2: source ORDER changed after the partial repair. In the window: this run's sweep
# re-repairs it first, then the retry re-fetches and verifies.
reset(conn)
seed(conn, [OK_O], [OK_P])
rv = Revel([OK_O, NEW_O], [OK_P, NEW_P])
partial_run(conn, rv)
rv.orders = [OK_O, {**NEW_O, "final_total": "13.50", "updated_date": "2026-11-24T08:00:00"}]
sweep(conn, rv, Deps(), run_id="p2")
s = state(conn, "p1")[0]
check("R2 changed source order (in window): re-repaired by this run's sweep, then re-fetched -> VERIFIED",
      s["status"] == "VERIFIED" and float(local_order(conn, 19498777)[2]) == 13.50
      and state(conn, "p2")[0]["orders"] == [19498777], (s["status"], s["error"]))
# ... and when the window snapshot did not show the change, the re-fetch catches it
reset(conn)
seed(conn, [OK_O], [OK_P])
rv = Revel([OK_O, NEW_O], [OK_P, NEW_P])
partial_run(conn, rv)
rv.stale_window = {"Order": [OK_O, NEW_O], "Payment": [OK_P, NEW_P]}
rv.orders = [OK_O, {**NEW_O, "final_total": "13.50", "updated_date": "2026-11-24T08:00:00"}]
sweep(conn, rv, Deps(), run_id="p2")
s = state(conn, "p1")[0]
check("R2 changed source order seen only by the re-fetch -> PARTIAL, never VERIFIED, reason recorded",
      s["status"] == "PARTIAL" and "order 19498777: differs from Revel (final_total,updated_date)" in s["error"],
      (s["status"], s["error"]))

# R3: source PAYMENT changed after the partial repair, seen only by the re-fetch.
reset(conn)
seed(conn, [OK_O], [OK_P])
rv = Revel([OK_O, NEW_O], [OK_P, NEW_P])
partial_run(conn, rv)
rv.stale_window = {"Order": [OK_O, NEW_O], "Payment": [OK_P, NEW_P]}
rv.pays = [OK_P, {**NEW_P, "amount": "11.00", "updated_date": "2026-11-24T08:00:00"}]
sweep(conn, rv, Deps(), run_id="p2")
s = state(conn, "p1")[0]
check("R3 changed source payment -> PARTIAL (re-fetch differs), never VERIFIED",
      s["status"] == "PARTIAL" and "payment 11500100: differs from Revel" in s["error"], (s["status"], s["error"]))
rv.stale_window = None
sweep(conn, rv, Deps(), run_id="p3")
s = state(conn, "p1")[0]
check("R3 once this run's sweep has the new value, the next retry verifies -> VERIFIED (attempt 2)",
      s["status"] == "VERIFIED" and s["attempts"] == 2
      and float(q(conn, "SELECT amount FROM payments_v2 WHERE id = 11500100")[0][0]) == 11.00, s)

# R4: unresolved linked order recorded at repair time -> NEEDS_REVIEW after a clean retry.
reset(conn)
seed(conn, [OK_O], [OK_P])
orphan = rp(11500005, 19999999, "2026-11-24T09:00:00", "5.00")
rv = Revel([OK_O, NEW_O], [OK_P, NEW_P, orphan])
s = partial_run(conn, rv)
sweep(conn, rv, Deps(), run_id="p2")
s = state(conn, "p1")[0]
check("R4 unresolved payment-order relationship -> NEEDS_REVIEW (not VERIFIED), not retried again",
      s["status"] == "NEEDS_REVIEW" and s["unresolved"] == [11500005] and "cannot be resolved" in s["error"], s)
sweep(conn, rv, Deps(), run_id="p3")
check("R4 NEEDS_REVIEW is not retried automatically", state(conn, "p1")[0]["attempts"] == 1)

for mode, label in (("no_items", "R5 missing dependent items"), ("modifiers", "R6 failed modifier fetch"),
                    ("lost_modifiers", "R6 modifiers fetched but not stored"),
                    ("history", "R7 failed order-history fetch"),
                    ("lost_history", "R7 history fetched but not stored")):
    reset(conn)
    seed(conn, [OK_O], [OK_P])
    rv = Revel([OK_O, NEW_O], [OK_P, NEW_P])
    s = partial_run(conn, rv, mode=mode)
    check(f"{label} -> PARTIAL, pending kept, reason recorded",
          s["status"] == "PARTIAL" and s["pending"] == [19498777] and s["error"], (s["status"], s["error"]))
    sweep(conn, rv, Deps(mode), run_id="p2")
    check(f"{label}: the retry hits the same failure -> still PARTIAL (attempt 1), not VERIFIED",
          state(conn, "p1")[0]["status"] == "PARTIAL" and state(conn, "p1")[0]["attempts"] == 1)

for mode, label in (("verify_fails", "R8 failed source re-fetch"),
                    ("verify_pages", "R9 re-fetch pagination incomplete")):
    reset(conn)
    seed(conn, [OK_O], [OK_P])
    rv = Revel([OK_O, NEW_O], [OK_P, NEW_P])
    partial_run(conn, rv)
    rv.mode = mode
    sweep(conn, rv, Deps(), run_id="p2")
    s = state(conn, "p1")[0]
    check(f"{label} -> PARTIAL (dependents succeeded, but no authoritative proof), never VERIFIED",
          s["status"] == "PARTIAL" and "revalidation source not provably complete" in s["error"],
          (s["status"], s["error"]))

reset(conn)
seed(conn, [OK_O], [OK_P])
rv = Revel([OK_O, NEW_O], [OK_P, NEW_P])
partial_run(conn, rv, run_id="x0")
for k in range(1, C.SWEEP_MAX_ATTEMPTS + 2):
    sweep(conn, rv, Deps("items"), run_id=f"x{k}")
s = state(conn, "x0")[0]
check(f"R10 retry limit: {C.SWEEP_MAX_ATTEMPTS} failed retries -> RETRY_EXHAUSTED, attempts capped",
      s["status"] == "RETRY_EXHAUSTED" and s["attempts"] == C.SWEEP_MAX_ATTEMPTS, (s["status"], s["attempts"]))
check("R10 every failed attempt's evidence kept (3 retry failures + exhaustion)",
      [e for e in events(s) if e[0] == "retry"] == [("retry", "PARTIAL")] * 3 + [("retry", "RETRY_EXHAUSTED")],
      events(s))
n_items_calls = sum(1 for e in events(s) if e[0] == "retry_started")
sweep(conn, rv, Deps("items"), run_id="x9")
check("R10 exhausted rows are never retried again", sum(1 for e in events(state(conn, "x0")[0])
                                                        if e[0] == "retry_started") == n_items_calls)

# ─────────────────────────────────────────────────────────────────────────────
print("C11-C17. crash safety")
for where, label in (("fetch", "C11 crash before any write"),
                     ("orders", "C11 crash inside the repair transaction (after the order upsert)"),
                     ("payments", "C11 crash inside the repair transaction (after the payment upsert)")):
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
    died, conn = crash_then_reconnect(conn, lambda: sweep(conn, rv, run_id="dies"))
    s = state(conn, "dies")[0]
    check(f"{label}: nothing persisted, nothing queued, state RUNNING",
          died and local_order(conn, 19498515)[0] is False and 11433668 not in local_pay_ids(conn)
          and queued(conn) == [] and s["status"] == "RUNNING", s["status"])
    sweep(conn, Revel([ELLA_O_SRC, OK_O], [ELLA_P, OK_P]), run_id="next")
    check(f"{label}: C15 restart marks it ABANDONED and repairs -> VERIFIED",
          state(conn, "dies")[0]["status"] == "ABANDONED" and state(conn, "next")[0]["status"] == "VERIFIED"
          and local_order(conn, 19498515)[0] is True)

for mode, label in (("crash_items", "C12 crash immediately after commit (before dependents)"),
                    ("crash_history", "C13 crash during dependent synchronization (after items)"),
                    ("verify", "C14 crash during final verification")):
    reset(conn)
    seed(conn, [ELLA_O_LOCAL, OK_O], [OK_P])
    rv = Revel([ELLA_O_SRC, OK_O], [ELLA_P, OK_P])
    if mode == "verify":
        def _v(*a, **k):
            raise Crash()
        C.verify_repairs = _v
    died, conn = crash_then_reconnect(conn, lambda: sweep(conn, rv, Deps(None if mode == "verify" else mode),
                                                          run_id="dies"))
    s = state(conn, "dies")[0]
    check(f"{label}: repair durable, state REPAIRING, pending = [order]",
          died and s["status"] == "REPAIRING" and s["pending"] == [19498515]
          and local_order(conn, 19498515)[0] is True and 11433668 in local_pay_ids(conn), s["status"])
    dp = Deps()
    sweep(conn, rv, dp, run_id="next")
    s = state(conn, "dies")[0]
    check(f"{label}: C15 restart retries + re-fetches -> VERIFIED (attempt 1), new sweep repairs nothing",
          s["status"] == "VERIFIED" and s["attempts"] == 1 and state(conn, "next")[0]["orders"] == []
          and s["details"]["verification"]["source"] == "re-fetched from Revel", (s["status"], s["error"]))

reset(conn)
seed(conn, [OK_O], [OK_P])
rv = Revel([OK_O, NEW_O], [OK_P, NEW_P])
partial_run(conn, rv)
sweep(conn, rv, Deps(), run_id="p2")
sweep(conn, rv, Deps(), run_id="p2")       # the same run invoked twice
sweep(conn, rv, Deps(), run_id="p3")
s = state(conn, "p1")[0]
check("C16 duplicate invocation of the same repair: verified once, attempts stay 1, no further retries",
      s["status"] == "VERIFIED" and s["attempts"] == 1
      and sum(1 for e in events(s) if e[0] == "retry_started") == 1, events(s))

reset(conn)
seed(conn, [ELLA_O_LOCAL, OK_O], [OK_P])
conn_b = connect()
started, release = threading.Event(), threading.Event()
rv_a = Revel([ELLA_O_SRC, OK_O], [ELLA_P, OK_P])


def _hold():
    started.set()
    release.wait(10)


rv_a.block = _hold
out = {}
ta = threading.Thread(target=lambda: out.update(a=sweep(conn, rv_a, run_id="A")))
ta.start()
started.wait(10)
rv_b = Revel([ELLA_O_SRC, OK_O], [ELLA_P, OK_P])
out["b"] = sweep(conn_b, rv_b, run_id="B")
rv_a.block = None
release.set()
ta.join(20)
conn_b.close()
check("C17 concurrent sweeps of one store: the second is SKIPPED_LOCKED and fetches nothing",
      out["b"]["status"] == "SKIPPED_LOCKED" and rv_b.calls == [], out["b"].get("status"))
check("C17 the first completes VERIFIED; the repair was applied exactly once",
      out.get("a", {}).get("status") == "VERIFIED" and len([s for s in state(conn) if s["orders"]]) == 1)

# ─────────────────────────────────────────────────────────────────────────────
print("X19-X25. business dates and compatibility")
reset(conn)
prepaid_o = ro(19623204, "2026-11-30T03:00:00", total="171.01")        # pickup day, after the window
prepaid_p = rp(11500002, 19623204, "2026-11-27T10:39:52", "171.01")
seed(conn, [prepaid_o], [])
rv = Revel([prepaid_o], [prepaid_p])
sweep(conn, rv)
s = state(conn)[0]
check("X19 prepaid future order: order fetched by id (outside the window), payment written, VERIFIED",
      ([19623204], "completeness_linked") in rv.by_id_calls and local_pay_ids(conn) == [11500002]
      and s["status"] == "VERIFIED", (rv.by_id_calls, s["status"]))
check("X19 prepaid: recon dates = payment day 11-27 + pickup day 11-30; no feature recompute",
      s["recon"] == [D("2026-11-27"), D("2026-11-30")] and s["feature"] == [] and queued(conn) == [], s["recon"])

reset(conn)
mid_o = ro(19651891, "2026-11-27T23:58:11", total="42.34")
seed(conn, [mid_o], [])
sweep(conn, Revel([mid_o], [rp(11500003, 19651891, "2026-11-28T00:00:34", "42.34")]))
s = state(conn)[0]
check("X20 midnight crossing: recon dates 11-27 (order) and 11-28 (payment), VERIFIED",
      s["recon"] == [D("2026-11-27"), D("2026-11-28")] and s["status"] == "VERIFIED", s["recon"])

reset(conn)
old_local = ro(19072560, "2026-11-04T12:00:00", total="15.80")
old_src = {**old_local, "final_total": "0.000000", "updated_date": "2026-11-25T20:56:12"}
seed(conn, [old_local], [rp(11300000, 19072560, "2026-11-04T12:01:00", "15.80")])
rv = Revel([old_src], [rp(11500004, 19072560, "2026-11-25T20:56:12", "-15.800000")])
sweep(conn, rv)
s = state(conn)[0]
check("X21 refund against a historical ticket: negative amount stored, old ticket's zeroed total repaired",
      float(q(conn, "SELECT amount FROM payments_v2 WHERE id = 11500004")[0][0]) == -15.80
      and float(local_order(conn, 19072560)[2]) == 0.0 and s["status"] == "VERIFIED", s["status"])
check("X21 refund: feature recompute for the OLD ticket's date; recon dates 11-04 and 11-25",
      queued(conn) == [D("2026-11-04")] and s["recon"] == [D("2026-11-04"), D("2026-11-25")], s["recon"])

reset(conn)
dst_o = ro(19100001, "2026-11-01T01:30:00", total="8.00")              # repeated hour (fall-back)
sweep(conn, Revel([dst_o], [rp(11100001, 19100001, "2026-11-01T01:31:00", "8.00")]),
      now=datetime(2026, 11, 3, 15, 10, tzinfo=timezone.utc))
s = state(conn)[0]
check("X22 Chicago DST fall-back: repeated-hour order dated 11-01, queued for 11-01, VERIFIED",
      s["feature"] == [D("2026-11-01")] and queued(conn) == [D("2026-11-01")] and s["status"] == "VERIFIED", s)

reset(conn)
rv = Revel([ELLA_O_SRC, OK_O], [ELLA_P, OK_P])
st = sweep(conn, rv, target="production")
check("X25 target=production writes only the legacy tables, queues nothing",
      local_pay_ids(conn, "payments") == [11433001, 11433668] and local_pay_ids(conn) == []
      and q(conn, "SELECT count(*) FROM orders_v2")[0][0] == 0 and queued(conn) == []
      and st["status"] == "VERIFIED", st["status"])
reset(conn)
sweep(conn, Revel([ELLA_O_SRC, OK_O], [ELLA_P, OK_P]))
check("X25 target=shadow_v2 never touches the legacy tables",
      q(conn, "SELECT (SELECT count(*) FROM orders) + (SELECT count(*) FROM payments) + "
              "(SELECT count(*) FROM order_items)")[0][0] == 0 and len(local_pay_ids(conn)) == 2)

# ─────────────────────────────────────────────────────────────────────────────
print("guards")
reset(conn)
seed(conn, [OK_O], [])
rv = Revel([OK_O], [rp(11500006, None, "2026-11-24T09:05:00", "6.00")])
sweep(conn, rv)
s = state(conn)[0]
check("payment without an order: not written, NEEDS_REVIEW", s["status"] == "NEEDS_REVIEW"
      and s["unresolved"] == [11500006] and local_pay_ids(conn) == [])
reset(conn)
seed(conn, [OK_O], [])
sweep(conn, Revel([OK_O], [rp(11500007, 19623299, "2026-11-24T09:00:00", "5.00")], mode="by_id_fails"))
check("linked-order lookup fails -> SOURCE_INCOMPLETE, nothing written",
      state(conn)[0]["status"] == "SOURCE_INCOMPLETE" and local_pay_ids(conn) == [])
reset(conn)
seed(conn, [ELLA_O_LOCAL, OK_O], [OK_P])
saved = C.SWEEP_MAX_REPAIRS
C.SWEEP_MAX_REPAIRS = 1
sweep(conn, Revel([ELLA_O_SRC, OK_O], [ELLA_P, OK_P]))
C.SWEEP_MAX_REPAIRS = saved
check("mass difference (2 > max 1): BLOCKED, nothing written",
      state(conn)[0]["status"] == "BLOCKED_MASS_DIFFERENCE" and local_order(conn, 19498515)[0] is False
      and 11433668 not in local_pay_ids(conn))
rv = Revel([ELLA_O_SRC, OK_O], [ELLA_P, OK_P])
st = sweep(conn, rv, primary_ok=False)
check("regular sync failed this run: SKIPPED_PRIMARY_FAILED, no fetch, no retries",
      st["status"] == "SKIPPED_PRIMARY_FAILED" and rv.calls == [] and "retries" not in st)
reset(conn)
seed(conn, [ELLA_O_LOCAL, OK_O], [OK_P])
st = sweep(conn, Revel([OK_O], [OK_P]))
check("local order absent from the source: NEEDS_REVIEW, row kept (nothing deleted)",
      state(conn)[0]["status"] == "NEEDS_REVIEW" and local_order(conn, 19498515) is not None
      and st["summary"]["needs_review"] is True)
reset(conn)
seed(conn, [OK_O], [OK_P])
sweep(conn, Revel([OK_O], [{**OK_P, "order": "/resources/Order/19498999/"}]))
check("payment moved to another order upstream: NEEDS_REVIEW, order_id not rewritten",
      state(conn)[0]["status"] == "NEEDS_REVIEW"
      and q(conn, "SELECT order_id FROM payments_v2 WHERE id = 11433001")[0][0] == 19498001)
q(conn, "ALTER TABLE revel_completeness_sweeps RENAME TO revel_completeness_sweeps_x")
rv = Revel([OK_O], [OK_P])
st = sweep(conn, rv)
q(conn, "ALTER TABLE revel_completeness_sweeps_x RENAME TO revel_completeness_sweeps")
check("migration 66 not applied: NOT_INSTALLED, no fetch", st["status"] == "NOT_INSTALLED" and rv.calls == [])

conn.close()
passed = sum(1 for _, ok in results if ok)
print(f"\n{passed}/{len(results)} passed")
sys.exit(0 if passed == len(results) else 1)
