#!/usr/bin/env python3
"""Revel created_date completeness sweep (revel_completeness.py).

Production case (2026-11-29 audit): Ella payment 11433668 (created/updated
2026-11-22 13:43:22 CT, $18.06) was missing from three Payment responses whose
updated_date windows covered it; its order 19498515 stayed open locally with
$18.06 due. Revel later exposed the payment and closed the order WITHOUT moving
either updated_date, so the updated_date sync could never fetch them again.

Pins:
  1. diff: missing / stale detection, money rounding, second-precision times,
     monotonic refunded/deleted never re-"repaired"
  2. the Ella case is repaired: exactly the missing payment + the stale order are
     upserted, dependents fetched only for that order, its date queued
  3. a clean window writes nothing (second run is a no-op)
  4. local rows absent from the source are reported, never deleted
  5. a mass difference (> max repairs) changes nothing
  6. disabled by default; a fetch failure raises before any write
  7. window = trailing Chicago days to now - safety delay; deterministic paging
  8. wired into run_establishment_updated and isolated there
Run: venv/bin/python tests/test_revel_completeness.py
"""
import os
import sys
from contextlib import contextmanager
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.chdir(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
os.environ.setdefault("ESTABLISHMENTS", "7")
import pipeline as P  # noqa: E402
import revel_completeness as C  # noqa: E402
import sync_updated as S  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok)))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if not ok and detail else ""))


def utc(s):
    return P.parse_dt(s)


# Verbatim shapes (ids, timestamps, amounts) from the Revel API / orders_v2 on 2026-11-29.
SRC_ORDER = {"id": 19498515, "created_date": "2026-11-22T13:40:36", "updated_date": "2026-11-22T13:43:50",
             "closed": True, "deleted": False, "final_total": "18.060000", "remaining_due": 0.0}
SRC_PAY = {"id": 11433668, "order": "/resources/Order/19498515/", "created_date": "2026-11-22T13:43:22",
           "updated_date": "2026-11-22T13:43:22", "payment_date": "2026-11-22T13:43:22",
           "amount": "18.060000", "tip": "0.000000", "refunded": False, "deleted": None}
OK_ORDER = {"id": 19498001, "created_date": "2026-11-22T12:00:00", "updated_date": "2026-11-22T12:05:00.123456",
            "closed": True, "deleted": False, "final_total": "9.990000", "remaining_due": 0.0}
OK_PAY = {"id": 11433001, "order": "/resources/Order/19498001/", "created_date": "2026-11-22T12:05:00",
          "updated_date": "2026-11-22T12:05:00", "payment_date": "2026-11-22T12:05:00",
          "amount": "9.99", "tip": "0", "refunded": False, "deleted": False}
LOCAL_ORDERS = {
    19498515: {"id": 19498515, "created_date": utc("2026-11-22T13:40:36"), "updated_date": utc("2026-11-22T13:43:50"),
               "closed": False, "deleted": False, "final_total": 18.06, "remaining_due": 18.06},
    19498001: {"id": 19498001, "created_date": utc("2026-11-22T12:00:00"), "updated_date": utc("2026-11-22T12:05:00"),
               "closed": True, "deleted": False, "final_total": 9.99, "remaining_due": 0.0},
}
LOCAL_PAYS = {11433001: {"id": 11433001, "order_id": 19498001, "created_date": utc("2026-11-22T12:05:00"),
                         "updated_date": utc("2026-11-22T12:05:00"), "payment_date": utc("2026-11-22T12:05:00"),
                         "amount": 9.99, "tip": 0.0, "refunded": False, "deleted": False}}


class Conn:
    """Answers the two local SELECTs; records commits/rollbacks."""

    def __init__(self, orders, pays):
        self.orders, self.pays, self.calls, self.params = orders, pays, [], []

    @contextmanager
    def cursor(self):
        yield self

    def execute(self, sql, params):
        self.params.append(params)
        src = self.orders if "remaining_due" in sql else self.pays
        rows = list(src.values())
        self.description = [(k,) for k in (rows[0].keys() if rows else ["id"])]
        self._rows = [tuple(r.values()) for r in rows]

    def fetchall(self):
        return self._rows

    def commit(self):
        self.calls.append("commit")

    def rollback(self):
        self.calls.append("rollback")


class Rig:
    def __init__(self, src_orders, src_pays, fail=None):
        self.src = {"Order": src_orders, "Payment": src_pays}
        self.fail, self.fetches, self.upserts, self.queued, self.items, self.hist = fail, [], [], [], [], []
        P.upsert_orders = lambda cur, rows, target="production": self.upserts.append(("orders", [r[0] for r in rows], target)) or {}
        P.upsert_payments = lambda cur, rows, target="production": self.upserts.append(("payments", [r[0] for r in rows], target)) or {}
        C.dirty_date_queue.enqueue_dirty_dates = lambda cur, est, dates, source_run_id=None: self.queued.append(sorted(dates))

    def fetch(self, context, endpoint, params, label="", **kw):
        res = endpoint.rstrip("/").split("/")[-1]
        self.fetches.append((res, dict(params), kw))
        if self.fail == res:
            raise RuntimeError("HTTP 502 at offset 1000")
        return [dict(x) for x in self.src[res]]

    def sync_items(self, context, conn, est, run_id, ids, cache, target="production", window_prefix=None):
        self.items.append((list(ids), window_prefix))
        return {"rows_affected": 1}, {"rows_affected": 0}

    def sync_history(self, context, conn, est, run_id, ids, target="production", window_prefix=None):
        self.hist.append(list(ids))
        return {"rows_affected": 1}

    def run(self, conn, days=7):
        return C.completeness_sweep(None, conn, 7, "run-t", {}, target="shadow_v2", days=days,
                                    now=datetime(2026, 11, 29, 15, 10, tzinfo=timezone.utc),
                                    fetch=self.fetch, sync_items=self.sync_items,
                                    sync_history=self.sync_history)


print("1. diff rules")
d = C.diff_orders([SRC_ORDER, OK_ORDER], LOCAL_ORDERS)
check("stale order found (closed + remaining_due), clean order not (microseconds ignored)",
      [(o["id"], w) for o, w in d] == [(19498515, ["closed", "remaining_due"])], d)
d = C.diff_payments([SRC_PAY, OK_PAY], LOCAL_PAYS)
check("missing payment found, matching payment not ('9.99' == 9.99)",
      [(p["id"], w) for p, w in d] == [(11433668, ["missing"])], d)
check("monotonic refunded: local True / source False is NOT a difference",
      C.diff_payments([{**OK_PAY, "refunded": False}], {11433001: {**LOCAL_PAYS[11433001], "refunded": True}}) == [])
check("source refunded True over local False IS a difference",
      C.diff_payments([{**OK_PAY, "refunded": True}], LOCAL_PAYS)[0][1] == ["refunded"])
check("amount change detected", C.diff_payments([{**OK_PAY, "amount": "10.49"}], LOCAL_PAYS)[0][1] == ["amount"])
check("order missing locally detected", C.diff_orders([{**OK_ORDER, "id": 1}], LOCAL_ORDERS)[0][1] == ["missing"])
check("a record without created_date is ignored (cannot be dated)",
      C.diff_orders([{"id": 5, "created_date": None}], {}) == [])

print("2. the Ella 11-22 case is repaired, and only it")
rig = Rig([SRC_ORDER, OK_ORDER], [SRC_PAY, OK_PAY])
conn = Conn(LOCAL_ORDERS, LOCAL_PAYS)
st = rig.run(conn)
check("exactly the stale order and the missing payment are upserted to the v2 tables",
      rig.upserts == [("orders", [19498515], "shadow_v2"), ("payments", [11433668], "shadow_v2")], rig.upserts)
check("stats: 1 stale order, 1 missing payment, applied",
      st["orders_stale"] == 1 and st["payments_missing"] == 1 and st["orders_missing"] == 0
      and st["payments_stale"] == 0 and st["applied"], st)
check("business date 2026-11-22 queued for feature recompute", rig.queued == [[datetime(2026, 11, 22).date()]],
      rig.queued)
check("items/modifiers/history fetched only for the repaired order, own archive prefix",
      rig.items == [([19498515], "completeness")] and rig.hist == [[19498515]], (rig.items, rig.hist))
check("one commit after the upserts", conn.calls == ["commit"], conn.calls)

print("3. clean window -> no write (idempotent second run)")
rig = Rig([OK_ORDER], [OK_PAY])
conn = Conn({19498001: LOCAL_ORDERS[19498001]}, LOCAL_PAYS)
st = rig.run(conn)
check("nothing upserted, queued, fetched for dependents, or committed",
      not rig.upserts and not rig.queued and not rig.items and conn.calls == [] and st["applied"] is False, st)

print("4. local-only rows are reported, never deleted")
rig = Rig([OK_ORDER], [OK_PAY])
conn = Conn(LOCAL_ORDERS, LOCAL_PAYS)            # 19498515 local, absent from source
st = rig.run(conn)
check("local order not in source -> counted, no write", st["local_orders_not_in_source"] == 1
      and not rig.upserts, st)

print("5. mass difference -> change nothing")
saved = C.SWEEP_MAX_REPAIRS
C.SWEEP_MAX_REPAIRS = 1
rig = Rig([SRC_ORDER, OK_ORDER], [SRC_PAY, OK_PAY])
st = rig.run(Conn(LOCAL_ORDERS, LOCAL_PAYS))
C.SWEEP_MAX_REPAIRS = saved
check("2 differences > max 1 -> error, nothing upserted", st.get("error") == "too_many_differences"
      and not rig.upserts, st)

print("6. disabled by default; fetch failure writes nothing")
check("default REVEL_COMPLETENESS_SWEEP_DAYS is 0 (off)", C.SWEEP_DAYS == 0 or
      os.environ.get("REVEL_COMPLETENESS_SWEEP_DAYS"))
rig = Rig([SRC_ORDER], [SRC_PAY])
check("days=0 -> disabled, no fetch", rig.run(Conn({}, {}), days=0) == {"enabled": False} and not rig.fetches)
rig = Rig([SRC_ORDER], [SRC_PAY], fail="Payment")
conn = Conn(LOCAL_ORDERS, LOCAL_PAYS)
try:
    rig.run(conn)
    raised = False
except RuntimeError:
    raised = True
check("payments fetch fails -> raises, nothing compared or written", raised and not rig.upserts
      and conn.calls == [])

print("7. window and paging")
rig = Rig([OK_ORDER], [OK_PAY])
conn = Conn({19498001: LOCAL_ORDERS[19498001]}, LOCAL_PAYS)
rig.run(conn, days=7)
p = rig.fetches[0][1]
check("created_date window = 7 Chicago days back to local midnight, up to now - 2 min (naive CT)",
      p["created_date__gte"] == "2026-11-22T00:00:00" and p["created_date__lt"] == "2026-11-29T09:08:00", p)
check("deterministic pagination (order_by=id) and establishment filter",
      p["order_by"] == "id" and p["establishment"] == 7)
check("raw archive window_key isolates sweep pages from the regular sync's",
      all(f[2]["window_key"] == "completeness" for f in rig.fetches))
lo, hi = conn.params[0][1], conn.params[0][2]
check("local comparison uses the same window", lo == datetime(2026, 11, 22, 6, 0, tzinfo=timezone.utc)
      and hi == datetime(2026, 11, 29, 15, 8, tzinfo=timezone.utc), (lo, hi))
s, e = C.sweep_window(datetime(2026, 3, 9, 12, 0, tzinfo=timezone.utc), 1)    # DST starts 03-08
check("DST: window start is local midnight (CST before, CDT after)",
      s == datetime(2026, 3, 8, 6, 0, tzinfo=timezone.utc), s)

print("8. wired into run_establishment_updated, isolated")
src = open("sync_updated.py").read()
seg = src[src.index("def run_establishment_updated"):src.index("# ─── Self-heal: paid orders with no items")]
check("called after items self-heal inside a try/except that rolls back and continues",
      seg.index("repair_missing_items(") < seg.index("completeness_sweep(")
      and 'report["completeness"] = {"error": str(exc)}' in seg)

passed = sum(1 for _, ok in results if ok)
print(f"\n{passed}/{len(results)} passed")
sys.exit(0 if passed == len(results) else 1)
