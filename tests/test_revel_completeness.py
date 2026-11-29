#!/usr/bin/env python3
"""Revel created_date completeness sweep: pure rules and compatibility (no DB).

The end-to-end sweep (real upserts, queue, state table, crash/retry, locks) is
pinned by tests/test_revel_completeness_db.py against an isolated database.

Production case (2026-11-29 audit): Ella payment 11433668 was missing from three
Payment responses whose updated_date windows covered it; its order 19498515 stayed
open locally. Revel later exposed the payment and closed the order WITHOUT moving
either updated_date, so the updated_date sync could never fetch them again.

Pins:
  1. diff rules (missing / stale, money rounding, second-precision times,
     monotonic refunded/deleted)
  2. source completeness: total_count agreement, early empty page, duplicates,
     missing ids, missing metadata -> SourceIncomplete
  3. pipeline.fetch_all_pages meta_out: observes pages without changing the
     result or the requests; timeout after earlier pages raises
  4. fetch_orders_by_id: one page per batch, establishment + id__in, fails
     closed if the filter is not honoured
  5. business dates: same-day, prepaid, midnight crossing, refund against an
     older order, DST (spring and fall)
  6. window: 7 Chicago days + today to now - 2 min; DST
  7. wiring: after the items self-heal, isolated, primary-sync gate, off by default
  8. compatibility: the updated_date sync, 48h overlap, ±0.5% tolerance and
     target isolation are unchanged; no file outside the sweep is touched
Run: venv/bin/python tests/test_revel_completeness.py
"""
import json
import os
import subprocess
import sys
import tempfile
from datetime import date, datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.chdir(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
os.environ.setdefault("ESTABLISHMENTS", "7")
os.environ["RAW_ARCHIVE_DIR"] = tempfile.mkdtemp(prefix="sweep-archive-")   # never the real archive
import pipeline as P  # noqa: E402
import revel_completeness as C  # noqa: E402
import sync_updated as S  # noqa: E402

P.time.sleep = lambda s: None          # retries without the 5 s waits
results = []
BASE = "cc5813bc1a1db695338cffb2c4ad36358c9cc9cb"      # deployed release: primary-sync code pinned byte-identical
TARGET = "33a6c77c3ac8de98cedf6cc3ada9b47545118df6"    # sidebar-redesign after PR #52: the PR's file scope


def check(name, ok, detail=""):
    results.append((name, bool(ok)))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if not ok and detail != "" else ""))


def raises(fn, exc=C.SourceIncomplete):
    try:
        fn()
    except exc as e:
        return str(e) or True
    return False


def utc(s):
    return P.parse_dt(s)


D = date.fromisoformat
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
check("negative refund amount compared exactly",
      C.diff_payments([{**OK_PAY, "amount": "-9.990000"}], LOCAL_PAYS)[0][1] == ["amount"])
check("order moved upstream is NOT a repairable difference (the upsert never rewrites order_id)",
      C.diff_payments([{**OK_PAY, "order": "/resources/Order/1/"}], LOCAL_PAYS) == [])
check("order missing locally detected", C.diff_orders([{**OK_ORDER, "id": 1}], LOCAL_ORDERS)[0][1] == ["missing"])
check("a record without created_date is ignored (cannot be dated)",
      C.diff_orders([{"id": 5, "created_date": None}], {}) == [])
check("customer is not compared (Revel rotates it without moving updated_date)",
      C.diff_orders([{**OK_ORDER, "customer": "/resources/Customer/387287/"}], LOCAL_ORDERS) == [])

print("2. source completeness")
recs = [{"id": 1}, {"id": 2}]
check("complete: total agrees on every page and equals the count",
      C.check_complete(recs, {"total_counts": [2, 2], "pages": 2, "stopped_on_empty_page": False}, "x")
      == {"total_count": 2, "pages": 2})
check("empty window is complete (total 0, one page)",
      C.check_complete([], {"total_counts": [0], "pages": 1, "stopped_on_empty_page": False}, "x")["total_count"] == 0)
check("duplicate ids -> SourceIncomplete", raises(lambda: C.check_complete(
    [{"id": 1}, {"id": 1}], {"total_counts": [2], "pages": 1}, "x")))
check("stopped on an empty page before total_count -> SourceIncomplete", raises(lambda: C.check_complete(
    recs, {"total_counts": [2500, 2500], "pages": 3, "stopped_on_empty_page": True}, "x")))
check("total_count changed during pagination -> SourceIncomplete", raises(lambda: C.check_complete(
    recs, {"total_counts": [2, 3], "pages": 2}, "x")))
check("count != total_count -> SourceIncomplete", raises(lambda: C.check_complete(
    recs, {"total_counts": [3], "pages": 1}, "x")))
check("record without id -> SourceIncomplete", raises(lambda: C.check_complete(
    [{"id": 1}, {}], {"total_counts": [2], "pages": 1}, "x")))
check("no pagination metadata (a fetcher that cannot prove completeness) -> SourceIncomplete",
      raises(lambda: C.check_complete(recs, {}, "x")))


def moving_fetch(script):
    calls = []

    def f(context, endpoint, params, label="", resource=None, meta_out=None, **kw):
        totals = script.pop(0)
        calls.append(kw.get("window_key"))
        meta_out.update(total_counts=totals, pages=len(totals), stopped_on_empty_page=False)
        return [{"id": i} for i in range(totals[-1])]
    return f, calls


f, calls = moving_fetch([[5218, 5219], [5219, 5219]])
got, m = C.fetch_complete(f, None, "Order", {}, "orders", "orders", {"window_key": "completeness"})
check("total_count moved while paging (live trading): re-fetched once, then accepted",
      len(got) == 5219 and calls == ["completeness", "completeness_refetch"], calls)
f, calls = moving_fetch([[5218, 5219], [5219, 5220]])
check("moved again on the re-fetch -> SourceIncomplete (no third fetch)",
      raises(lambda: C.fetch_complete(f, None, "Order", {}, "orders", "orders", {"window_key": "completeness"}))
      and len(calls) == 2)
f, calls = moving_fetch([[3000, 3000]])
check("other incompleteness (count != total) is NOT re-fetched",
      raises(lambda: C.fetch_complete(lambda *a, **k: (k["meta_out"].update(total_counts=[3000], pages=3,
             stopped_on_empty_page=False) or [{"id": 1}]), None, "Order", {}, "o", "orders", {})))


class Resp:
    def __init__(self, status, body):
        self.status, self._b = status, body

    def text(self):
        return self._b


class Ctx:
    """Fake Playwright context: pages served from a script of (status, payload|Exception)."""

    def __init__(self, script):
        self.script, self.requests = list(script), []
        self.request = self

    def get(self, endpoint, params=None):
        self.requests.append(dict(params))
        st, payload = self.script.pop(0)
        if isinstance(payload, Exception):
            raise payload
        return Resp(st, json.dumps(payload))


def page(ids, total):
    return {"meta": {"total_count": total}, "objects": [{"id": i} for i in ids]}


print("3. fetch_all_pages meta_out (observer only)")
two = [(200, page(range(1000), 1500)), (200, page(range(1000, 1500), 1500))]
ep = f"{P.BASE_URL}/resources/Payment/"
meta = {}
a = P.fetch_all_pages(Ctx(two), ep, {"order_by": "id"}, meta_out=meta)
b_ctx = Ctx(two)
b = P.fetch_all_pages(b_ctx, ep, {"order_by": "id"})
check("same records with and without meta_out", a == b and len(a) == 1500)
check("same requests with and without meta_out (limit 1000, offsets 0/1000)",
      [r["offset"] for r in b_ctx.requests] == [0, 1000] and all(r["limit"] == 1000 for r in b_ctx.requests))
check("meta_out records both pages' total_count and no early stop",
      meta == {"total_counts": [1500, 1500], "pages": 2, "stopped_on_empty_page": False}, meta)
meta = {}
short = P.fetch_all_pages(Ctx([(200, page(range(1000), 2500)), (200, page([], 2500))]), ep, {}, meta_out=meta)
check("empty page before total_count: legacy caller still gets the partial list (unchanged) ...",
      len(short) == 1000)
check("... but meta_out flags it and the sweep refuses it",
      meta["stopped_on_empty_page"] is True and raises(lambda: C.check_complete(short, meta, "x")), meta)
timeout = [(200, page(range(1000), 2000))] + [(200, RuntimeError("Timeout 30000ms exceeded"))] * 3
check("timeout after an earlier successful page raises (no partial list returned)",
      raises(lambda: P.fetch_all_pages(Ctx(timeout), ep, {}, meta_out={}), RuntimeError))
http429 = [(200, page(range(1000), 2000))] + [(429, {"error": "throttled"})] * 3
check("HTTP 429 is retried 3 times, then raises (never a partial success)",
      raises(lambda: P.fetch_all_pages(Ctx(http429), ep, {}, meta_out={}), RuntimeError))

print("4. fetch_orders_by_id")
ok_ctx = Ctx([(200, {"meta": {"total_count": 2}, "objects": [{"id": 5}, {"id": 9}]})])
got = C.fetch_orders_by_id(ok_ctx, 7, [5, 9, 11], "run-t1", date(2026, 11, 29))
check("returns only the found ids; 11 left for the caller to treat as unresolved", sorted(got) == [5, 9])
rq = ok_ctx.requests[0]
check("one request with establishment, id__in, order_by=id, limit 1000",
      rq["establishment"] == 7 and rq["id__in"] == "5,9,11" and rq["order_by"] == "id" and rq["limit"] == 1000)
check("filter not honoured (total_count larger than asked) -> SourceIncomplete",
      raises(lambda: C.fetch_orders_by_id(Ctx([(200, {"meta": {"total_count": 4000}, "objects": [
          {"id": i} for i in range(1000)]})]), 7, [5, 9], "run-t2")))
check("an id we did not ask for -> SourceIncomplete",
      raises(lambda: C.fetch_orders_by_id(Ctx([(200, {"meta": {"total_count": 1}, "objects": [
          {"id": 77}]})]), 7, [5], "run-t3")))
big = Ctx([(200, {"meta": {"total_count": 0}, "objects": []})] * 2)
C.fetch_orders_by_id(big, 7, list(range(1, 301)), "run-t4")
check("batched: 300 ids -> 2 requests of <= 200", [len(r["id__in"].split(",")) for r in big.requests] == [200, 100])
pay_ctx = Ctx([(200, {"meta": {"total_count": 2}, "objects": [
    {"id": 11433668, "order": "/resources/Order/19498515/"}, {"id": 11433669, "order": "/resources/Order/19498515/"}]})])
got = C.fetch_payments_by_order(pay_ctx, 7, [19498515], "run-t5", date(2026, 11, 29), "completeness_verify_1_a1_payments")
check("payments re-fetch: establishment + order__in (Payment refuses id filtering), one page",
      sorted(got) == [11433668, 11433669] and pay_ctx.requests[0]["order__in"] == "19498515"
      and pay_ctx.requests[0]["establishment"] == 7)
check("payments re-fetch: a payment of an order we did not ask for -> SourceIncomplete",
      raises(lambda: C.fetch_payments_by_order(Ctx([(200, {"meta": {"total_count": 1}, "objects": [
          {"id": 1, "order": "/resources/Order/42/"}]})]), 7, [19498515], "run-t6")))
check("payments re-fetch: total_count above the rows returned (another page exists) -> SourceIncomplete",
      raises(lambda: C.fetch_payments_by_order(Ctx([(200, {"meta": {"total_count": 1500}, "objects": [
          {"id": i, "order": "/resources/Order/5/"} for i in range(1000)]})]), 7, [5], "run-t7")))

print("5. business dates")
o = lambda i, c: {"id": i, "created_date": c}
p = lambda i, oid, c: {"id": i, "order": f"/resources/Order/{oid}/", "created_date": c}
f, r = C.classify_dates([o(1, "2026-11-22T13:40:36")], [p(2, 1, "2026-11-22T13:43:22")], {1: o(1, "2026-11-22T13:40:36")})
check("same day: feature {D}, recon {D}", f == {D("2026-11-22")} and r == {D("2026-11-22")})
f, r = C.classify_dates([], [p(2, 9, "2026-11-27T10:39:52")], {9: o(9, "2026-11-28T03:00:00")})
check("prepaid: no feature date (order unchanged); recon = payment day + pickup day",
      f == set() and r == {D("2026-11-27"), D("2026-11-28")})
f, r = C.classify_dates([], [p(2, 9, "2026-11-28T00:00:34")], {9: o(9, "2026-11-27T23:58:11")})
check("midnight crossing: recon = order day + next day", r == {D("2026-11-27"), D("2026-11-28")})
f, r = C.classify_dates([o(9, "2026-11-04T12:00:00")], [p(2, 9, "2026-11-25T20:56:12")], {9: o(9, "2026-11-04T12:00:00")})
check("refund against an older order: feature = old order day; recon = old day + refund day",
      f == {D("2026-11-04")} and r == {D("2026-11-04"), D("2026-11-25")})
f, r = C.classify_dates([], [p(2, 9, "2026-11-24T09:00:00")], {})
check("payment whose order is unresolved: only the payment day (no invented order date)",
      f == set() and r == {D("2026-11-24")})
check("DST spring-forward day: 23:30 CDT stays on 03-08, 00:30 CST on 03-08",
      C.business_date("2026-03-08T23:30:00") == D("2026-03-08") and C.business_date("2026-03-08T00:30:00") == D("2026-03-08"))
check("DST fall-back: 01:30 (repeated hour) on 11-01 stays on 11-01; DB UTC 2026-11-02 05:59 -> 11-01",
      C.business_date("2026-11-01T01:30:00") == D("2026-11-01")
      and C.business_date(datetime(2026, 11, 2, 5, 59, tzinfo=timezone.utc)) == D("2026-11-01"))

print("6. window")
s_, e_ = C.sweep_window(datetime(2026, 11, 29, 15, 10, tzinfo=timezone.utc), 7)
check("7 days: from 11-22 00:00 CT (06:00 UTC) to now - 2 min", s_ == datetime(2026, 11, 22, 6, 0, tzinfo=timezone.utc)
      and e_ == datetime(2026, 11, 29, 15, 8, tzinfo=timezone.utc), (s_, e_))
check("naive-CT bounds sent to Revel", S.format_revel_dt(s_) == "2026-11-22T00:00:00"
      and S.format_revel_dt(e_) == "2026-11-29T09:08:00")
s_, _ = C.sweep_window(datetime(2026, 3, 9, 12, 0, tzinfo=timezone.utc), 1)
check("DST: window start is local midnight (CST before the switch)", s_ == datetime(2026, 3, 8, 6, 0, tzinfo=timezone.utc), s_)
s_, _ = C.sweep_window(datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc), 1)
check("DST: window start is local midnight (CDT before fall-back)", s_ == datetime(2026, 11, 1, 5, 0, tzinfo=timezone.utc), s_)

print("7. wiring")
src = open("sync_updated.py").read()
seg = src[src.index("def run_establishment_updated"):src.index("# ─── Self-heal: paid orders with no items")]
check("called after items self-heal inside a try/except that rolls back and continues",
      seg.index("repair_missing_items(") < seg.index("completeness_sweep(")
      and 'report["completeness"] = {"status": "ERROR"' in seg)
psrc = open("pipeline.py").read()
loop = psrc[psrc.index("completeness_by_store = {}"):psrc.index("# Run each establishment")]
check("pipeline logs a separate COMPLETENESS SWEEP line per run (WARNING when any store is not VERIFIED)",
      "COMPLETENESS SWEEP:" in loop and "log.warning if not_ok else log.info" in loop)
check("the completeness result never feeds run_failures (primary success contract and exit code unchanged)",
      "run_failures" not in "\n".join(l for l in loop[loop.index("# Completeness sweep (revel_completeness.py"):]
                                       .splitlines() if not l.strip().startswith("#")))
comp_report = {"status": "PARTIAL", "enabled": True, "summary": {"status": "PARTIAL"}}
check("a completeness dict carries no rows_failed/rows_fetched, so it cannot fail or inflate the primary run",
      "rows_failed" not in comp_report and "rows_failed" not in C._summarize({"status": "PARTIAL"}))
check("retries re-verify against a fresh Revel re-fetch, never on dependents alone",
      "fetch_by_id(context, est_id" in csrc_ if (csrc_ := open("revel_completeness.py").read()) else False)
check("retries run after this run's sweep (changed in-window records are re-repaired first)",
      csrc_.index("stats[\"status\"] = _sweep(") < csrc_.index("stats[\"retries\"] = retry_pending("))
check("primary-sync gate: skipped unless orders, payments, items and history all synced for this store",
      "primary_ok=primary_ok" in seg and 'for r in ("orders", "payments", "order_items", "order_history")' in seg)
import re as _re
_gate = _re.search(r"primary_ok = (all\(.*?\)\))", seg, _re.S).group(1)
_ok = lambda rep: eval(_gate, {"report": rep})
check("gate truth table: all ok -> run; any primary resource failed (rows_failed -1) -> skip",
      _ok({"orders": {"rows_failed": 0}, "payments": {}, "order_items": {}, "order_history": {}})
      and not _ok({"orders": {}, "payments": {}, "order_items": {"rows_failed": -1}, "order_history": {}})
      and not _ok({"orders": {}, "payments": {"rows_failed": -1}, "order_items": {}, "order_history": {}}))
check("called after the orders watermark decision (the sweep never gates or moves it)",
      seg.index("commit_orders_watermark(") < seg.index("completeness_sweep("))
check("default REVEL_COMPLETENESS_SWEEP_DAYS is 0 (off)", C.SWEEP_DAYS == 0 or os.environ.get("REVEL_COMPLETENESS_SWEEP_DAYS"))
check("days=0 -> disabled, nothing touched", C.completeness_sweep(None, None, 7, "r", {}, days=0) == {"enabled": False})
check("mass-difference guard default unchanged (2000)", C.SWEEP_MAX_REPAIRS == 2000 or os.environ.get("REVEL_COMPLETENESS_MAX_REPAIRS"))
csrc = open("revel_completeness.py").read()
check("the sweep never references sync_state / watermark writers",
      "sync_state" not in csrc and "record_sync_success" not in csrc and "commit_orders_watermark" not in csrc)
check("the sweep never deletes", "DELETE" not in csrc.upper().replace("NEVER DELETE", "").replace("DELETES", "")
      .replace("DELETED", ""))

print("8. compatibility")


def base(path):
    return subprocess.run(["git", "show", f"{BASE}:{path}"], capture_output=True, text=True).stdout


def func(text, name):
    i = text.index(f"def {name}(")
    j = text.find("\ndef ", i + 1)
    return text[i:j]


bs = base("sync_updated.py")
for fn in ("sync_orders", "sync_payments", "get_sync_window", "record_sync_success",
           "sync_order_items_and_modifiers", "sync_order_history", "commit_orders_watermark"):
    check(f"sync_updated.{fn} byte-identical to the deployed release", func(src, fn) == func(bs, fn))
check("48h overlap unchanged", "OVERLAP = timedelta(hours=48)" in src)
bp = base("pipeline.py")
cur_p = open("pipeline.py").read()
check("pipeline.upsert_orders / upsert_payments / build_order_row byte-identical",
      all(func(cur_p, f) == func(bp, f) for f in ("upsert_orders", "upsert_payments", "build_order_row")))
check("±0.5% reconciliation tolerance unchanged", "RECON_TOLERANCE_PCT = 0.5" in open("chat_sql.py").read()
      and base("chat_sql.py") == open("chat_sql.py").read())
check("targets isolated: shadow_v2 -> *_v2 tables, production -> legacy tables, feature queue only for shadow_v2",
      C.tables("shadow_v2") == P.UPSERT_TARGETS["shadow_v2"] and C.tables("production") == P.UPSERT_TARGETS["production"]
      and all(v.endswith("_v2") for v in C.tables("shadow_v2").values())
      and not any(v.endswith("_v2") for v in C.tables("production").values())
      and raises(lambda: C.tables("bogus"), ValueError)
      and 'if target == "shadow_v2" and feature_dates:' in csrc)
changed = set(subprocess.run(["git", "diff", "--name-only", TARGET], capture_output=True, text=True).stdout.split())
changed |= set(subprocess.run(["git", "ls-files", "--others", "--exclude-standard"], capture_output=True,
                              text=True).stdout.split())
allowed = {"revel_completeness.py", "sync_updated.py", "pipeline.py", "migrations/66_revel_completeness_sweep.sql",
           "tests/test_revel_completeness.py", "tests/test_revel_completeness_db.py",
           "docs/REVEL_COMPLETENESS_SWEEP.md", "scripts/revel_completeness_trial.py"}
check("no file outside the sweep is changed (no HME, pricing, chat or monitoring code)",
      changed <= allowed, sorted(changed - allowed))

passed = sum(1 for _, ok in results if ok)
print(f"\n{passed}/{len(results)} passed")
sys.exit(0 if passed == len(results) else 1)
