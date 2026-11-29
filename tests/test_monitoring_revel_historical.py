#!/usr/bin/env python3
"""Historical Revel reconciliation rechecks driven by the change journal (pure).

Run:  venv/bin/python tests/test_monitoring_revel_historical.py   (exit 0 = pass)

Pure: no database, no network. PostgreSQL is a routed fake returning change-journal
rows (migration 68's v_monitor_revel_financial_activity), chat_sql's verdict is a fake
breakdown, the incident store is in-memory SQLite. Every id and amount is SYNTHETIC.
How the journal is WRITTEN (triggers on the real tables, real pipeline upserts, the
completeness-repair write path) is proven on an isolated PostgreSQL by
tests/test_monitoring_revel_historical_db.py; this file proves what the monitor
DOES with the journal.

Change-request scenarios covered here (the rest are in the _db suite):
  12 four-date limit with more than four pending dates
  13 pending dates surviving far beyond any discovery window (no window exists)
  14 a failed historical recheck retried successfully
  15 repeated monitoring runs without duplicate work
  17 source synchronization failure
  18 monitoring view unavailable / change tracking incomplete
  20 existing incident preservation
  21 unexplained financial mismatch remains failing
  22 accounting ±0.5% threshold unchanged
  23 AI Chat / MCP financial trust behaviour unchanged
  24 no sensitive record information exposed through monitoring APIs
plus: prepaid / refund / void / midnight / item evidence mapped to the right days,
no netting across days, FIFO (no starvation), EXPIRED (never silent), evidence read
before evaluation (a change committed mid-run stays pending), crash discards the
evidence snapshot, deferral in the ingestion window, kill switch, excluded stores.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("LAYNES_MONITOR_CONFIG", "/nonexistent")

from monitoring import config as mcfg  # noqa: E402
from monitoring import engine, summary  # noqa: E402
from monitoring.checks import revel  # noqa: E402
from monitoring.config import CHICAGO  # noqa: E402
from monitoring.model import FAIL, HIGH, OK, PENDING, WARNING, dedup_key  # noqa: E402
from monitoring.store import Store, row_dict  # noqa: E402

results: list[tuple[str, bool]] = []


def check(name, ok, detail=""):
    results.append((name, bool(ok)))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {str(detail)[:400]}" if not ok and detail else ""))


def ct(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=CHICAGO).astimezone(timezone.utc)


# ── fakes ───────────────────────────────────────────────────────────────────
class FakeCursor:
    def __init__(self, pg):
        self.pg, self._rows = pg, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.pg.executed.append((sql, params))
        for needle, fn in self.pg.routes:
            if needle in sql:
                out = fn(params or {}) if callable(fn) else fn
                self._rows = [dict(r) for r in out]
                return
        raise AssertionError(f"FakePG: no route for SQL: {sql.strip()[:120]}")

    def fetchall(self):
        return self._rows


class FakePG:
    def __init__(self, routes):
        self.routes, self.executed = routes, []

    def cursor(self, cursor_factory=None):
        return FakeCursor(self)

    def rollback(self):
        pass

    def close(self):
        pass


class FakeChatSql:
    RECON_TOLERANCE_PCT = 0.5

    @staticmethod
    def _ro_conn():
        raise AssertionError("chat_sql's own connection must not be used by the monitor")

    def __init__(self, world):
        self.world, self.days, self.calls, self.fail_on = world, {}, [], set()

    def revel_store_breakdown(self, s, e):
        self.calls.append((s, e))
        if self.world.on_breakdown:
            self.world.on_breakdown(s)
        if s in self.fail_on:
            raise RuntimeError("synthetic breakdown failure: order 70000001 / token abc")
        return {"stores": self.days.get(s, default_day())}


MC, SHEP, PAS, KATY, CYP = 901, 902, 903, 904, 905
STORES = [{"id": MC, "name": "Store MC"}, {"id": SHEP, "name": "Store Shepherd"},
          {"id": PAS, "name": "Store Pasadena"}, {"id": KATY, "name": "Store Katy"},
          {"id": CYP, "name": "Store Cypress"}]
NAMES = {s["id"]: s["name"] for s in STORES}
ALL = {s["id"] for s in STORES}
REGULAR_DATES = ("2026-11-26", "2026-11-27", "2026-11-28")


def bd(est, status="PASS", cat=None, delta="+0.00%", reasons=()):
    return {"establishment_id": est, "store_name": NAMES[est], "revel_status": status,
            "failure_category": cat, "reconciliation_delta_pct_display": delta,
            "failure_reasons": list(reasons)}


def default_day():
    return [bd(x) for x in sorted(ALL)]


def day_with(*failing):
    f = {r["establishment_id"]: r for r in failing}
    return [f.get(x, bd(x)) for x in sorted(ALL)]


def timing(est, pct="+3.10%"):
    return bd(est, "FAIL", "payment_timing", pct, [f"sales reconciliation off by {pct} ($+10.00); tolerance ±0.5%"])


def mismatch(est, pct="-1.20%"):
    return bd(est, "FAIL", "reconciliation_mismatch", pct,
              [f"sales reconciliation off by {pct} ($-10.00); tolerance ±0.5%"])


def D(s):
    return date.fromisoformat(s)


def mark(est, kind, od, pd, at, n=1):
    """One journal row (store x type x order date x payment date)."""
    return {"establishment_id": est, "activity_type": kind, "order_business_date": D(od) if od else None,
            "payment_business_date": D(pd) if pd else None, "first_changed_at": at,
            "last_changed_at": at, "change_count": n}


NOW = ct(2026, 11, 29, 12, 0)          # regular lookback: 11-26..11-28; historical: 10-25..11-25
T = lambda d, h=12: ct(2026, 11, d, h)  # noqa: E731
TRACK_OK = {"triggers_enabled": 9, "triggers_expected": 9, "mark_errors_7d": 0,
            "last_mark_error_at": None, "tracking_since": ct(2026, 11, 20, 0)}


class World:
    def __init__(self, marks=(), sync=None):
        self.marks = list(marks)
        self.activity_error = None
        self.tracking = dict(TRACK_OK)
        self.on_breakdown = None
        self.status = None
        self.sync = sync if sync is not None else self.healthy_sync()
        self.cs = FakeChatSql(self)
        self.pg = FakePG([
            ("revel_historical_tracking", lambda p: self._guard() or [self.tracking]),
            ("revel_historical_activity", self._activity),
            ("revel_historical_sync_health", lambda p: self.sync),
            ("FROM establishments WHERE active", STORES),
            ("c.closed IS NOT TRUE", lambda p: [{"open_tickets": 0, "open_due": 0}]),
            ("closure_evidence", lambda p: [{"revel_real_orders": 5, "revel_trading_orders": 5,
                                             "revel_first_order_local": None, "revel_last_order_local": None,
                                             "revel_synced_past_date": True, "hme_stored_rows": 0}]),
        ])

    @staticmethod
    def healthy_sync(now=NOW):
        return [{"establishment_id": x, "resource": r, "status": "success",
                 "last_success_at": now - timedelta(hours=8)} for x in ALL for r in ("orders_v2", "payments_v2")]

    def _guard(self):
        if self.activity_error:
            raise self.activity_error

    def _activity(self, p):
        self._guard()
        self.last_params = p
        return [m for m in self.marks
                if any(x is not None and p["lo"] <= x <= p["hi"]
                       for x in (m["order_business_date"], m["payment_business_date"]))]

    def run(self, store, now=NOW, cfg=None, crash=False):
        cfg = cfg or make_cfg()
        orig = revel._chat_sql
        revel._chat_sql = lambda ctx: self.cs
        try:
            ctx = engine.Context(cfg, store, now, "data", pg_connect=lambda: self.pg)
            res = revel.reconciliation(ctx)
        finally:
            revel._chat_sql = orig
        if crash:                       # the engine drops buffered writes of a crashed check
            ctx.store_writes.clear()
            return res
        store.begin()
        engine.apply_results(store, cfg, res, now)
        for w in ctx.store_writes:
            w(store)
        store.commit()
        self.status = ctx.source_updates.get(revel.SRC_HIST_STATUS)
        return res


def make_cfg(**revel_over):
    base = {"notify": {"channels": ["log"], "dry_run": True}, "monitor": {"state_db": ":memory:"},
            "revel": {"lookback_days": 3, **revel_over}}
    return mcfg._merge(mcfg.DEFAULTS, base)


def hist(res, est=None, d=None):
    return [r for r in res if r.check == "sales_reconciliation" and r.evidence
            and "historical_recheck" in r.evidence
            and (est is None or r.store_id == est) and (d is None or r.business_date == d)]


def net(res, q):
    return next((r for r in res if r.check == "historical_recheck" and r.qualifier == q), None)


def hcalls(w):
    return [c for c in w.cs.calls if c[0] not in REGULAR_DATES]


def incidents(st):
    return st.db.execute("SELECT * FROM incidents").fetchall()


BIG = make_cfg(historical_max_dates_per_run=20)

# ═══════════════════════════════════════════════════════════════════════════
print("A. evidence -> store-days (both business dates; no netting)")
w = World([mark(MC, "PAYMENT", "2026-11-22", "2026-11-19", T(28, 9)),           # prepaid
           mark(SHEP, "REFUND", "2026-11-09", "2026-11-25", T(27, 20), 3),       # refund vs old ticket
           mark(KATY, "PAYMENT_DELETED", "2026-11-23", "2026-11-23", T(27, 10)),  # void
           mark(PAS, "PAYMENT", "2026-11-24", "2026-11-25", T(28, 1)),           # midnight crossing
           mark(CYP, "ITEM_CHANGE", "2026-11-21", None, T(28, 2)),              # late line items
           mark(MC, "PAYMENT", "2026-11-27", "2026-11-28", T(28, 3))])          # in the regular window
w.cs.days = {"2026-11-22": day_with(timing(MC)), "2026-11-19": day_with(timing(MC, "-3.10%")),
             "2026-11-24": day_with(timing(PAS, "+1.10%")),
             "2026-11-25": day_with(timing(PAS, "-1.10%"), mismatch(SHEP))}
st = Store(":memory:")
res = w.run(st, cfg=BIG)
got = {(r.store_id, r.business_date) for r in hist(res)}
check("prepaid: order date AND payment date", {(MC, "2026-11-22"), (MC, "2026-11-19")} <= got, got)
check("refund: the old ticket's day AND the refund day", {(SHEP, "2026-11-09"), (SHEP, "2026-11-25")} <= got)
check("void: its day", (KATY, "2026-11-23") in got)
check("late line items: the order's day", (CYP, "2026-11-21") in got)
check("in-window cross-day change: left to the regular pass (no double evaluation)",
      not any(d in REGULAR_DATES for _, d in got))
check("only stores the evidence names are judged for a date (no all-store sweep)",
      {e for e, d in got if d == "2026-11-25"} == {SHEP, PAS}, got)
pas = {r.business_date: r.difference for r in hist(res, PAS)}
check("midnight crossing: each side keeps its own verdict and difference (not netted)",
      pas == {"2026-11-24": "+1.10%", "2026-11-25": "-1.10%"}, pas)
r22 = hist(res, MC, "2026-11-22")[0]
check("prepaid stays FAIL WARNING payment_timing -- never auto-accepted",
      r22.state == FAIL and r22.severity == WARNING and r22.category == "payment_timing")
check("trigger evidence: type, both business dates, count, time",
      r22.evidence["historical_recheck"]["triggers"] == [{
          "activity": "PAYMENT", "order_business_date": "2026-11-22", "payment_business_date": "2026-11-19",
          "count": 1, "last_changed_at": T(28, 9).isoformat()}], r22.evidence)
check("accounting review flagged on a failing day, not on a passing one",
      r22.evidence["accounting_review_required"] is True
      and hist(res, KATY)[0].evidence["accounting_review_required"] is False)
o = {(d["date"], x["store_id"]): x for d in w.status[1]["rechecked"] for x in d["stores"]}
check("durable status: store, date, result, NEW incident, review flag, triggers",
      o[("2026-11-22", MC)]["incident"] == "new" and o[("2026-11-22", MC)]["state"] == FAIL
      and o[("2026-11-22", MC)]["triggers"] == ["PAYMENT"]
      and o[("2026-11-22", MC)]["trigger_dates"] == ["2026-11-19", "2026-11-22"]
      and o[("2026-11-23", KATY)]["incident"] == "none", o)
check("no network roll-up for historical days",
      not [r for r in res if r.check == "network_reconciliation" and r.business_date < "2026-11-26"])

print("21. unexplained financial mismatch remains failing")
s25 = hist(res, SHEP, "2026-11-25")[0]
check("refund-driven unexplained difference -> FAIL HIGH reconciliation_mismatch (not accepted)",
      s25.state == FAIL and s25.severity == HIGH and s25.category == "reconciliation_mismatch")
check("...and it opened an incident",
      st.active_incident(dedup_key("revel", "sales_reconciliation", SHEP, "2026-11-25")) is not None)

print("15. repeated monitoring runs without duplicate work")
n_inc, n_calls = len(incidents(st)), len(hcalls(w))
passing = ("2026-11-23", "2026-11-21", "2026-11-09")
for h in (13, 14, 15):
    res = w.run(st, now=ct(2026, 11, 29, h), cfg=BIG)
    check(f"run at {h}:00 -- no historical result", hist(res) == [])
again = hcalls(w)[n_calls:]
check("passing historical days are not re-computed on later runs",
      not [c for c in again if c[0] in ("2026-11-23", "2026-11-21")], again)
check("failing historical days are now open-incident days: re-checked by the EXISTING rule only",
      {c[0] for c in again} <= {"2026-11-22", "2026-11-19", "2026-11-24", "2026-11-25", "2026-11-09"}, again)
check("no duplicate incidents", len(incidents(st)) == n_inc, (len(incidents(st)), n_inc))
w.marks.append(mark(KATY, "REFUND", "2026-11-23", "2026-11-29", ct(2026, 11, 29, 15, 30)))
res = w.run(st, now=ct(2026, 11, 29, 16), cfg=BIG)
check("NEW evidence on an evaluated passing day -> evaluated exactly once more",
      [r.business_date for r in hist(res)] == ["2026-11-23"])
res = w.run(st, now=ct(2026, 11, 29, 17), cfg=BIG)
check("...and not again", hist(res) == [])

print("12. four-date limit with more than four pending dates")
many = [mark(MC, "REFUND", f"2026-11-{d:02d}", "2026-11-25", ct(2026, 11, 29, 0) + timedelta(minutes=d))
        for d in range(1, 21)]
w = World(many)
st = Store(":memory:")
res = w.run(st)
check("at most 4 historical dates per run", len(hcalls(w)) == 4, hcalls(w))
check("FIFO: the dates whose evidence has waited longest go first",
      sorted(c[0] for c in hcalls(w)) == ["2026-11-01", "2026-11-02", "2026-11-03", "2026-11-04"], hcalls(w))
bl = net(res, "backlog")
check("young backlog -> PENDING (queued), not an incident", bl.state == PENDING and "17 date(s)" in bl.title,
      bl.title)

print("13. pending dates survive -- there is no discovery window to fall out of")
runs, t = 1, NOW
while w.status[1]["backlog_dates"] and runs < 12:
    t += timedelta(days=1)          # one run a DAY: the evidence becomes days old
    w.sync = World.healthy_sync(t)
    w.run(st, now=t)
    runs += 1
check("all 21 dates evaluated eventually although their evidence is days old",
      not w.status[1]["backlog_dates"] and runs <= 6
      and {f"2026-11-{d:02d}" for d in range(1, 21)} | {"2026-11-25"} <= {c[0] for c in w.cs.calls},
      (runs, sorted({c[0] for c in w.cs.calls})))
check("no expiry while inside historical_max_age_days", net(w.run(st, now=t), "expired").state == OK)
w = World(many, sync=World.healthy_sync(ct(2026, 11, 30, 12)))
res = w.run(Store(":memory:"), now=ct(2026, 11, 30, 12), cfg=make_cfg(historical_max_dates_per_run=1))
check("backlog whose evidence waited > 24 h -> FAIL WARNING (visible; nothing skipped)",
      net(res, "backlog").state == FAIL and net(res, "backlog").severity == WARNING)

print("   EXPIRED: a pending day passing the age limit is recorded and raised, never dropped")
w = World([mark(KATY, "REFUND", "2026-10-26", "2026-11-25", T(28, 9))])
st = Store(":memory:")
w.sync = [x for x in World.healthy_sync() if x["establishment_id"] != KATY]   # KATY cannot be judged
w.run(st)
w.sync = World.healthy_sync(ct(2026, 12, 2, 12))
res = w.run(st, now=ct(2026, 12, 2, 12))       # 10-26 is now older than 35 days
ex = net(res, "expired")
check("aged-out pending day -> FAIL WARNING historical_recheck_expired naming store and date",
      ex.state == FAIL and ex.category == "historical_recheck_expired" and "Store Katy 2026-10-26" in ex.actual,
      ex.actual if ex else None)
check("...recorded durably as EXPIRED", st.db.execute(
    "SELECT status FROM revel_historical_evidence WHERE store_id=? AND business_date='2026-10-26'",
    (KATY,)).fetchone()[0] == "EXPIRED")
res = w.run(st, now=ct(2026, 12, 2, 13))
check("still raised on the next run (no flapping)", net(res, "expired").state == FAIL)
w.sync = World.healthy_sync(ct(2026, 12, 10, 13))
res = w.run(st, now=ct(2026, 12, 10, 13))
check("clears after historical_expired_tail_days", net(res, "expired").state == OK)
check("aging: evidence older than the expiry tail is pruned from the monitor store",
      st.db.execute("SELECT count(*) FROM revel_historical_evidence WHERE business_date < '2026-10-28'")
      .fetchone()[0] == 0)

print("14. a failed historical recheck retried successfully")
w = World([mark(MC, "PAYMENT", "2026-11-19", "2026-11-19", T(28, 9)),
           mark(SHEP, "REFUND", "2026-11-18", "2026-11-18", T(28, 9))])
w.cs.fail_on = {"2026-11-19"}
st = Store(":memory:")
res = w.run(st)
rc = net(res, "rechecks")
check("failed date -> rechecks FAIL WARNING with date + error class only (no message text)",
      rc.state == FAIL and rc.actual == "2026-11-19 (RuntimeError)", rc.actual)
check("the other date still completes", len(hist(res, SHEP, "2026-11-18")) == 1)
check("no evidence snapshot for the failed store-day (stays pending)", st.db.execute(
    "SELECT 1 FROM revel_historical_evidence WHERE store_id=? AND business_date='2026-11-19'", (MC,)).fetchone() is None)
w.cs.fail_on = set()
w.cs.calls.clear()
res = w.run(st, now=ct(2026, 11, 29, 13))
check("next run retries exactly the failed date", hcalls(w) == [("2026-11-19", "2026-11-20")]
      and len(hist(res, MC, "2026-11-19")) == 1, hcalls(w))
check("the recheck-failure incident resolves after the retry",
      net(res, "rechecks").state == OK
      and st.active_incident(dedup_key("revel", "historical_recheck", None, None, "rechecks")) is None)

print("   crash: buffered evidence is discarded with the check's results")
w = World([mark(MC, "PAYMENT", "2026-11-19", "2026-11-19", T(28, 9))])
st = Store(":memory:")
w.run(st, crash=True)
w.cs.calls.clear()
w.run(st, now=ct(2026, 11, 29, 13))
check("a crashed run leaves the date pending -> evaluated by the next run", ("2026-11-19", "2026-11-20") in w.cs.calls)
eng_src = open(os.path.join(ROOT, "monitoring", "engine.py")).read()
check("engine applies store_writes inside the results transaction and clears them on crash",
      eng_src.count("ctx.store_writes.clear()") >= 3 and "for write in ctx.store_writes" in eng_src)

print("   evidence is read BEFORE evaluation: a change committed mid-run stays pending")
w = World([mark(MC, "PAYMENT", "2026-11-19", "2026-11-19", T(28, 9))])
st = Store(":memory:")


def late_commit(day):
    if day == "2026-11-19" and len(w.marks) == 1:     # committed while the breakdown runs,
        w.marks[0] = {**w.marks[0], "change_count": 2}  # with a timestamp NOT newer than before


w.on_breakdown = late_commit
w.run(st)
w.on_breakdown = None
w.cs.calls.clear()
res = w.run(st, now=ct(2026, 11, 29, 13))
check("the mid-run change triggers one more evaluation (even without a newer timestamp)",
      [r.business_date for r in hist(res)] == ["2026-11-19"])

print("17. source synchronization failure")
sync = [x for x in World.healthy_sync() if x["establishment_id"] != MC] + [
    {"establishment_id": MC, "resource": "orders_v2", "status": "success", "last_success_at": NOW - timedelta(hours=2)},
    {"establishment_id": MC, "resource": "payments_v2", "status": "error", "last_success_at": NOW - timedelta(hours=40)}]
w = World([mark(MC, "REFUND", "2026-11-15", "2026-11-25", T(28, 9))], sync=sync)
st = Store(":memory:")
res = w.run(st)
check("store with a failing payment sync is NOT judged", hist(res, MC) == [] and hcalls(w) == [])
check("the skip is recorded with store and date (sync failure != reconciliation failure)",
      {"store_id": MC, "date": "2026-11-15"} in w.status[1]["skipped_sync"])
w.sync = World.healthy_sync(ct(2026, 11, 29, 14))
res = w.run(st, now=ct(2026, 11, 29, 14))
check("once the sync is healthy the same store-day is evaluated", len(hist(res, MC, "2026-11-15")) == 1)
w = World([mark(MC, "REFUND", "2026-11-15", "2026-11-25", T(28, 9))], sync=[])
res = w.run(Store(":memory:"))
check("unknown sync health -> nothing judged", hist(res) == [])

print("18. monitoring view unavailable / tracking incomplete -> fail closed")
import psycopg2  # noqa: E402
w = World([mark(MC, "REFUND", "2026-11-15", "2026-11-25", T(28, 9))])
w.activity_error = psycopg2.errors.UndefinedTable("relation v_monitor_revel_financial_activity does not exist")
st = Store(":memory:")
res = w.run(st)
sr = net(res, "selection")
check("journal unreadable -> selection FAIL WARNING; no older day judged",
      sr.state == FAIL and sr.severity == WARNING and sr.category == "historical_selection_unavailable"
      and hist(res) == [])
check("only the error class is recorded", w.status[1]["selection"] == {"available": False,
                                                                       "error_class": "UndefinedTable"})
has_tbl = st.db.execute("SELECT count(*) FROM sqlite_master WHERE name='revel_historical_evidence'").fetchone()[0]
check("no evidence snapshot written while the journal is unreadable",
      not has_tbl or st.db.execute("SELECT count(*) FROM revel_historical_evidence").fetchone()[0] == 0)
check("regular reconciliation unaffected", len([r for r in res if r.check == "sales_reconciliation"]) == 15)
w.activity_error = None
res = w.run(st, now=ct(2026, 11, 29, 13))
check("journal readable again -> selection resolves, the pending day is evaluated",
      net(res, "selection").state == OK and len(hist(res, MC, "2026-11-15")) == 1)
w = World([mark(MC, "REFUND", "2026-11-15", "2026-11-25", T(28, 9))])
w.tracking = {**TRACK_OK, "triggers_enabled": 6}
res = w.run(Store(":memory:"))
sr = net(res, "selection")
check("a disabled/missing change trigger -> selection FAIL historical_tracking_incomplete",
      sr.state == FAIL and sr.category == "historical_tracking_incomplete" and "6 of 9" in sr.actual, sr.actual)
check("...known evidence is still processed (more checking, never less)",
      len(hist(res, MC, "2026-11-15")) == 1 and len(hist(res, MC, "2026-11-25")) == 1)
w.tracking = {**TRACK_OK, "mark_errors_7d": 2, "last_mark_error_at": T(28, 3)}
res = w.run(Store(":memory:"))
check("mark failures in 7 days -> selection FAIL (journal may be missing changes)",
      net(res, "selection").state == FAIL and "2 change mark failure" in net(res, "selection").actual)

print("20. existing incident preservation")
st = Store(":memory:")
w = World()
w.cs.days = {"2026-11-22": day_with(timing(MC))}
w.sync = World.healthy_sync(ct(2026, 11, 23, 12))
w.run(st, now=ct(2026, 11, 23, 12), cfg=make_cfg(lookback_days=1))
inc = st.active_incident(dedup_key("revel", "sales_reconciliation", MC, "2026-11-22"))
check("setup: existing MC 11-22 incident open", inc is not None)
before = dict(inc)
w.marks = [mark(MC, "PAYMENT", "2026-11-22", "2026-11-19", T(28, 9))]
w.cs.days["2026-11-19"] = day_with(timing(MC, "-3.10%"))
w.sync = World.healthy_sync()
w.cs.calls.clear()
res = w.run(st)
after = st.active_incident(dedup_key("revel", "sales_reconciliation", MC, "2026-11-22"))
check("open-incident day stays on the established path (one breakdown, no historical copy)",
      hist(res, MC, "2026-11-22") == [] and w.cs.calls.count(("2026-11-22", "2026-11-23")) == 1)
check("existing incident: same id, still open, evidence and first detection untouched",
      after is not None and after["id"] == before["id"] and after["evidence"] == before["evidence"]
      and after["first_detected_at"] == before["first_detected_at"])
check("the mirror day opens its OWN incident", st.active_incident(
    dedup_key("revel", "sales_reconciliation", MC, "2026-11-19")) is not None)
st2 = Store(":memory:")
w = World()
w.cs.days = {"2026-11-10": day_with(mismatch(KATY))}
w.sync = World.healthy_sync(ct(2026, 11, 11, 12))
w.run(st2, now=ct(2026, 11, 11, 12), cfg=make_cfg(lookback_days=1))
old = st2.active_incident(dedup_key("revel", "sales_reconciliation", KATY, "2026-11-10"))
w.sync = World.healthy_sync()
res = w.run(st2, cfg=make_cfg(recheck_open_max_days=10))   # 11-10 beyond the open-incident horizon
check("without new evidence an aged-out open incident is never touched",
      old is not None and hist(res) == [] and st2.active_incident(
          dedup_key("revel", "sales_reconciliation", KATY, "2026-11-10"))["id"] == old["id"])
w.marks = [mark(KATY, "PAYMENT", "2026-11-10", "2026-11-10", T(28, 9))]
w.cs.days["2026-11-10"] = day_with()          # the day now passes in chat_sql
res = w.run(st2, now=ct(2026, 11, 29, 13), cfg=make_cfg(recheck_open_max_days=10))
check("with new evidence it is re-judged by the SAME verdict; it resolves only because its own "
      "store-day now PASSES (existing evidence rule), never by assumption",
      [r.state for r in hist(res, KATY, "2026-11-10")] == [OK]
      and st2.active_incident(dedup_key("revel", "sales_reconciliation", KATY, "2026-11-10")) is None)
rev = open(os.path.join(ROOT, "monitoring", "checks", "revel.py")).read()
hist_src = rev[rev.index("# ── historical rechecks"):rev.index("def days_to_check(")]
check("the historical code never resolves, acknowledges or edits incidents itself",
      not re.search(r"\.resolve\(|acknowledge|update_incident|UPDATE incidents", hist_src))

print("22. accounting ±0.5% threshold unchanged / 23. AI Chat / MCP unchanged")
d = mcfg.DEFAULTS["revel"]
check("bounded defaults: 35 days, 4 dates, 24 h backlog warning, 7-day expiry tail",
      (d["historical_max_age_days"], d["historical_max_dates_per_run"], d["historical_backlog_warn_hours"],
       d["historical_expired_tail_days"]) == (35, 4, 24, 7))
check("payment_timing severity default unchanged (WARNING)", d["payment_timing_severity"] == WARNING)
check("chat_sql tolerance is still ±0.5%", "RECON_TOLERANCE_PCT = 0.5" in open(os.path.join(ROOT, "chat_sql.py")).read())
w = World([mark(MC, "PAYMENT", "2026-11-15", "2026-11-15", T(28, 9))])
w.cs.days = {"2026-11-15": day_with(timing(MC, "+0.60%"))}
r = hist(w.run(Store(":memory:")), MC, "2026-11-15")[0]
check("historical verdict carries chat_sql's tolerance (±0.5%) and verdict",
      r.expected == "orders vs payments within ±0.5%" and r.state == FAIL)
base = os.environ.get("HISTRECHECK_BASE", "aeead3bb073e8d4aaeba5bdbe214520782fdddba")
try:
    changed = subprocess.run(["git", "-C", ROOT, "diff", "--name-only", base], capture_output=True,
                             text=True, check=True).stdout.split()
    changed += subprocess.run(["git", "-C", ROOT, "ls-files", "--others", "--exclude-standard"],
                              capture_output=True, text=True, check=True).stdout.split()
    forbidden = [f for f in changed if f in ("chat_sql.py", "pipeline.py", "sync_updated.py", "revel_completeness.py",
                                             "hme_load.py", "migration_v2.py", "run.sh")
                 or f.startswith(("mcp_server/", "r365", "deploy/systemd", "frontend/", "backend/"))
                 or (f.startswith("migrations/") and not f.startswith("migrations/68_"))]
    check("scope: chat_sql / MCP / backend / sync / sweep / HME / R365 / timers / other migrations untouched",
          forbidden == [], forbidden)
except (subprocess.CalledProcessError, FileNotFoundError) as e:
    check("scope check (git available)", False, e)

print("24. no sensitive record information exposed through monitoring APIs")
w = World([mark(SHEP, "REFUND", "2026-11-09", "2026-11-25", T(27, 20), 3),
           mark(MC, "PAYMENT", "2026-11-19", "2026-11-19", T(28, 9))])
w.cs.days = {"2026-11-09": day_with(mismatch(SHEP))}
w.cs.fail_on = {"2026-11-19"}
st = Store(":memory:")
w.run(st)
payload = json.dumps({"overview": summary.overview(st, NOW, make_cfg()),
                      "incidents": [row_dict(x) for x in st.history(100, None, None)]}, default=str)
leaks = [x for x in ("70000001", "token abc", "synthetic breakdown failure", "order_id", "transaction",
                     "customer") if x in payload]
check("overview + incident API payloads carry no ids, tokens or exception text", leaks == [], leaks)
allowed = {"activity", "order_business_date", "payment_business_date", "count", "last_changed_at"}
inc = st.active_incident(dedup_key("revel", "sales_reconciliation", SHEP, "2026-11-09"))
ev = json.loads(inc["evidence"])
check("incident trigger evidence has only type, dates, count, time",
      all(set(t) == allowed for t in ev["historical_recheck"]["triggers"]), ev)
check("durable status exposes counts/dates/states only",
      set(w.status[1]) <= {"as_of", "max_age_days", "max_dates_per_run", "range", "tracking", "selection",
                           "rechecked", "backlog_dates", "errors", "skipped_sync", "expired", "deferred"},
      set(w.status[1]))

print("   ingestion window, kill switch, excluded stores, bounded query")
w = World([mark(MC, "PAYMENT", "2026-11-15", "2026-11-15", T(28, 9))])
res = w.run(Store(":memory:"), now=ct(2026, 11, 29, 9, 0))
check("before 09:45 Chicago: deferred -- no journal read, no historical result, no breakdown",
      not any("revel_historical_activity" in q for q, _ in w.pg.executed)
      and [r for r in res if r.check == "historical_recheck"] == [] and hcalls(w) == [])
w = World([mark(MC, "PAYMENT", "2026-11-15", "2026-11-15", T(28, 9))])
res = w.run(Store(":memory:"), cfg=make_cfg(historical_recheck_enabled=False))
check("kill switch -> exactly the old behaviour (no journal read, no historical results)",
      [r for r in res if r.check == "historical_recheck"] == [] and hist(res) == []
      and not any("revel_historical" in q for q, _ in w.pg.executed))
w = World([mark(MC, "PAYMENT", "2026-11-15", "2026-11-15", T(28, 9))])
res = w.run(Store(":memory:"), cfg=make_cfg(accepted_stores={str(MC): "test exclusion"}))
check("excluded stores are not re-judged", hist(res, MC) == [])
check("the journal query is bounded by date (35 days + 7-day expiry tail .. today)",
      w.last_params["lo"] == date(2026, 10, 18) and w.last_params["hi"] == date(2026, 11, 29), w.last_params)

failed = [n for n, ok in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} passed" + (f"; FAILED: {failed}" if failed else ""))
sys.exit(1 if failed else 0)
