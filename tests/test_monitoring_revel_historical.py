#!/usr/bin/env python3
"""Historical Revel reconciliation rechecks driven by later source activity.

Run:  venv/bin/python tests/test_monitoring_revel_historical.py   (exit 0 = pass)

Pure: no database, no network. PostgreSQL is a routed fake, chat_sql's verdict is a
fake breakdown, the incident store is in-memory SQLite. Every id and amount below is
SYNTHETIC. The SQL and the monitor role's permissions are exercised against a real,
isolated PostgreSQL by tests/test_monitoring_isolated_db.py.

Scenarios (numbered as in the change request):
  1  Missouri City prepaid paid 11-19 for an 11-22 order
  2  Missouri City prepaid paid 11-21 for an 11-25 order
  3  Missouri City 11-27/28 cross-day ticket (inside the regular window)
  4  Shepherd 11-25 refunds against earlier tickets
  5  Pasadena midnight payment (11-27/28 regular; 11-24/25 historical)
  6  Katy 11-23 payment refunded 11-24
  7  Cypress prepaid for an 11-27 order
  8  payment timestamp moving backward (synced after the last check)
  9  duplicate payment updates
 10  missing / incomplete payment-source evidence (fail closed)
 11  a legitimately reconciled historical day
 12  an older day outside the configured limit
 13  repeat runs without duplicate incidents
 14  failure followed by retry
 15  existing incident preservation
 16  AI Chat / MCP trust behaviour and accounting rules unchanged
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

from monitoring import config as mcfg  # noqa: E402
from monitoring import engine  # noqa: E402
from monitoring.checks import revel  # noqa: E402
from monitoring.config import CHICAGO  # noqa: E402
from monitoring.model import ACCEPTED, FAIL, HIGH, OK, PENDING, WARNING, dedup_key  # noqa: E402
from monitoring.store import Store  # noqa: E402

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

    def fetchone(self):
        return self._rows[0] if self._rows else None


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

    def __init__(self):
        self.days: dict[str, list] = {}
        self.calls: list[tuple] = []
        self.fail_on: set[str] = set()

    def revel_store_breakdown(self, s, e):
        self.calls.append((s, e))
        if s in self.fail_on:
            raise RuntimeError("synthetic breakdown failure")
        return {"stores": self.days.get(s, default_day())}


# synthetic store ids / names (no production ids are needed for the logic)
MC, SHEP, PAS, KATY, CYP = 901, 902, 903, 904, 905
STORES = [{"id": MC, "name": "Store MC"}, {"id": SHEP, "name": "Store Shepherd"},
          {"id": PAS, "name": "Store Pasadena"}, {"id": KATY, "name": "Store Katy"},
          {"id": CYP, "name": "Store Cypress"}]
NAMES = {s["id"]: s["name"] for s in STORES}


def bd(est, status="PASS", cat=None, delta="+0.00%", reasons=()):
    return {"establishment_id": est, "store_name": NAMES[est], "revel_status": status,
            "failure_category": cat, "reconciliation_delta_pct_display": delta,
            "failure_reasons": list(reasons)}


def default_day():
    return [bd(s["id"]) for s in STORES]


def timing(est, pct="+3.10%"):
    return bd(est, "FAIL", "payment_timing", pct,
              [f"sales reconciliation off by {pct} ($+10.00); tolerance ±0.5%"])


def mismatch(est, pct="-1.20%"):
    return bd(est, "FAIL", "reconciliation_mismatch", pct,
              [f"sales reconciliation off by {pct} ($-10.00); tolerance ±0.5%"])


def act(est, kind, order_d, pay_d, at, n=1, arrived=None):
    """One _ACTIVITY_SQL row (store x activity type x order date x payment date)."""
    return {"establishment_id": est, "activity_type": kind,
            "order_business_date": date.fromisoformat(order_d),
            "payment_business_date": date.fromisoformat(pay_d) if pay_d else None,
            "n": n, "last_activity_at": at, "arrived_at": arrived or at}


NOW = ct(2026, 11, 29, 12, 0)          # 11-26..11-28 are the regular lookback days
REGULAR = {date(2026, 11, 26), date(2026, 11, 27), date(2026, 11, 28)}
OLDEST, NEWEST = date(2026, 10, 25), date(2026, 11, 25)
ALL_OK = {s["id"] for s in STORES}


class World:
    """Fake PostgreSQL + chat_sql for one scenario."""

    def __init__(self, activity=(), sync=None, activity_error=None):
        self.activity = list(activity)
        self.activity_error = activity_error
        self.sync = sync if sync is not None else [
            {"establishment_id": s["id"], "resource": r, "status": "success",
             "last_success_at": NOW - timedelta(hours=8)}
            for s in STORES for r in ("orders_v2", "payments_v2")]
        self.cs = FakeChatSql()
        self.pg = FakePG([
            ("revel_historical_activity", self._activity),
            ("revel_historical_sync_health", lambda p: self.sync),
            ("FROM establishments WHERE active", STORES),
            ("c.closed IS NOT TRUE", lambda p: [{"open_tickets": 0, "open_due": 0}]),
            ("closure_evidence", lambda p: [{"revel_real_orders": 5, "revel_trading_orders": 5,
                                             "revel_first_order_local": None,
                                             "revel_last_order_local": None,
                                             "revel_synced_past_date": True, "hme_stored_rows": 0}]),
        ])

    def _activity(self, p):
        if self.activity_error:
            raise self.activity_error
        self.last_activity_params = p
        return self.activity

    def run(self, store, now=NOW, cfg=None, apply=True):
        cfg = cfg or make_cfg()
        orig = revel._chat_sql
        revel._chat_sql = lambda ctx: self.cs
        try:
            ctx = engine.Context(cfg, store, now, "data", pg_connect=lambda: self.pg)
            res = revel.reconciliation(ctx)
        finally:
            revel._chat_sql = orig
        if apply:
            engine.apply_results(store, cfg, res, now)
        self.status = ctx.source_updates.get(revel.SRC_HIST_STATUS)
        return res


def make_cfg(**revel_over):
    base = {"notify": {"channels": ["log"], "dry_run": True}, "monitor": {"state_db": ":memory:"},
            "revel": {"lookback_days": 3, **revel_over}}
    return mcfg._merge(mcfg.DEFAULTS, base)


def hist(res, est=None, d=None):
    """Store-day reconciliation results produced by the historical pass."""
    return [r for r in res if r.check == "sales_reconciliation" and r.evidence
            and "historical_recheck" in r.evidence
            and (est is None or r.store_id == est) and (d is None or r.business_date == d)]


def net(res, q):
    return next((r for r in res if r.check == "historical_recheck" and r.qualifier == q), None)


def sel(activity, last_checked=None, max_dates=4, sync_ok=ALL_OK, regular=REGULAR):
    return revel.select_historical(activity, oldest=OLDEST, newest=NEWEST, regular_days=regular,
                                   last_checked=last_checked or {}, max_dates=max_dates,
                                   sync_ok=sync_ok)


def picked(s):
    return {(e, d) for d, ps in {**s["selected"], **s["backlog"]}.items() for e in ps}


T = lambda d, h=12: ct(2026, 11, d, h)  # noqa: E731


# ═══════════════════════════════════════════════════════════════════════════
print("1. prepaid: Missouri City paid 11-19 for an 11-22 order")
a1 = [act(MC, "PAYMENT", "2026-11-22", "2026-11-19", T(28, 9))]
s = sel(a1)
check("both the order date and the payment date are selected", picked(s) == {(MC, "2026-11-22"), (MC, "2026-11-19")},
      picked(s))
w = World(a1)
w.cs.days = {"2026-11-22": [timing(MC)] + [bd(x) for x in ALL_OK - {MC}],
             "2026-11-19": [timing(MC, "-3.10%")] + [bd(x) for x in ALL_OK - {MC}]}
st = Store(":memory:")
res = w.run(st)
r22, r19 = hist(res, MC, "2026-11-22"), hist(res, MC, "2026-11-19")
check("11-22 re-evaluated with the SAME verdict: FAIL WARNING payment_timing (not accepted)",
      len(r22) == 1 and r22[0].state == FAIL and r22[0].severity == WARNING
      and r22[0].category == "payment_timing", r22)
check("11-19 (the payment date mirror) is re-evaluated too",
      len(r19) == 1 and r19[0].state == FAIL and r19[0].category == "payment_timing")
ev = r22[0].evidence
check("evidence records why: activity type, both business dates, count, time",
      ev["historical_recheck"]["triggers"][0] == {
          "activity": "PAYMENT", "order_business_date": "2026-11-22",
          "payment_business_date": "2026-11-19", "count": 1,
          "last_activity_at": T(28, 9).isoformat()}, ev)
check("accounting review flagged on a failing historical day", ev["accounting_review_required"] is True)
check("only the triggered store is evaluated for that date (no all-store sweep)",
      {r.store_id for r in hist(res)} == {MC})
check("a historical failure opens an incident (new)",
      st.active_incident(dedup_key("revel", "sales_reconciliation", MC, "2026-11-22")) is not None)
outc = {(d["date"], o["store_id"]): o for d in w.status[1]["rechecked"] for o in d["stores"]}
check("durable status marks the failing historical day as a NEW incident",
      outc[("2026-11-22", MC)]["incident"] == "new", outc)
o = outc[("2026-11-22", MC)]
check("durable status fields present",
      o["state"] == FAIL and o["triggers"] == ["PAYMENT"] and o["accounting_review_required"] is True
      and o["trigger_dates"] == ["2026-11-19", "2026-11-22"] and "checked_at" in w.status[1]["rechecked"][0])

print("2. prepaid: Missouri City paid 11-21 for an 11-25 order")
s = sel([act(MC, "PAYMENT", "2026-11-25", "2026-11-21", T(28, 9))])
check("11-25 (just outside the regular window) and 11-21 selected",
      picked(s) == {(MC, "2026-11-25"), (MC, "2026-11-21")}, picked(s))

print("3. Missouri City 11-27/28 cross-day ticket (regular window)")
s = sel([act(MC, "PAYMENT", "2026-11-27", "2026-11-28", T(28, 1))])
check("both dates already in the regular pass -> nothing historical (no double evaluation)",
      picked(s) == set(), picked(s))

print("4. Shepherd: 11-25 refunds against earlier tickets")
a4 = [act(SHEP, "REFUND", "2026-11-09", "2026-11-25", T(27, 20), n=3),
      act(SHEP, "REFUND", "2026-11-18", "2026-11-25", T(27, 21), n=8),
      act(SHEP, "REFUND", "2026-11-19", "2026-11-25", T(27, 22), n=15)]
s = sel(a4)
check("every refunded ticket's day AND the refund day are selected",
      picked(s) == {(SHEP, d) for d in ("2026-11-09", "2026-11-18", "2026-11-19", "2026-11-25")}, picked(s))
w = World(a4)
w.cs.days = {d: [mismatch(SHEP)] + [bd(x) for x in ALL_OK - {SHEP}]
             for d in ("2026-11-09", "2026-11-18", "2026-11-19", "2026-11-25")}
st = Store(":memory:")
res = w.run(st)
hs = hist(res, SHEP)
check("refund-affected days fail HIGH reconciliation_mismatch -- refunds are NOT auto-accepted",
      len(hs) == 4 and all(r.state == FAIL and r.severity == HIGH
                           and r.category == "reconciliation_mismatch" for r in hs), hs)
check("refund trigger recorded on each", all(r.evidence["historical_recheck"]["triggers"][0]["activity"] == "REFUND"
                                             for r in hs))
check("no network roll-up is raised for historical days",
      not [r for r in res if r.check == "network_reconciliation"
           and r.business_date in ("2026-11-09", "2026-11-18", "2026-11-19", "2026-11-25")])

print("5. Pasadena midnight payment")
s = sel([act(PAS, "PAYMENT", "2026-11-27", "2026-11-28", T(28, 0))])
check("11-27/28 crossing is the regular pass's job", picked(s) == set())
s = sel([act(PAS, "PAYMENT", "2026-11-24", "2026-11-25", T(28, 9))])
check("an older midnight crossing selects both sides", picked(s) == {(PAS, "2026-11-24"), (PAS, "2026-11-25")})
w = World([act(PAS, "PAYMENT", "2026-11-24", "2026-11-25", T(28, 9))])
w.cs.days = {"2026-11-24": [timing(PAS, "+1.10%")] + [bd(x) for x in ALL_OK - {PAS}],
             "2026-11-25": [timing(PAS, "-1.10%")] + [bd(x) for x in ALL_OK - {PAS}]}
res = w.run(Store(":memory:"))
check("not netted across the two days: each side keeps its own verdict and difference",
      {(r.business_date, r.difference) for r in hist(res, PAS)}
      == {("2026-11-24", "+1.10%"), ("2026-11-25", "-1.10%")})

print("6. Katy 11-23 payment refunded 11-24")
a6 = [act(KATY, "PAYMENT", "2026-11-23", "2026-11-23", T(24, 10)),
      act(KATY, "REFUND", "2026-11-23", "2026-11-24", T(27, 10)),
      act(KATY, "PAYMENT_DELETED", "2026-11-23", "2026-11-23", T(27, 10))]
s = sel(a6)
check("the sale day and the refund day are both selected",
      picked(s) == {(KATY, "2026-11-23"), (KATY, "2026-11-24")}, picked(s))
trig = s["selected"]["2026-11-23"][KATY]
check("void (deleted payment) and refund are distinct trigger types",
      {t["activity"] for t in trig} == {"PAYMENT", "REFUND", "PAYMENT_DELETED"})

print("7. Cypress prepaid for an 11-27 order")
s = sel([act(CYP, "PAYMENT", "2026-11-27", "2026-11-24", T(26, 15))])
check("only the older payment day is historical; 11-27 stays in the regular pass",
      picked(s) == {(CYP, "2026-11-24")}, picked(s))

print("8. payment timestamp moving backward")
key = (MC, "2026-11-20")
back = act(MC, "PAYMENT", "2026-11-20", "2026-11-20", T(27, 8), arrived=T(29, 4))
s = sel([back], last_checked={key: T(28, 12)})
check("source time older than the last check but SYNCED after it -> selected", key in picked(s))
s = sel([act(MC, "PAYMENT", "2026-11-20", "2026-11-20", T(27, 8), arrived=T(27, 9))],
        last_checked={key: T(28, 12)})
check("already evaluated after it arrived -> not selected", key not in picked(s))

print("9. duplicate payment updates")
dup = [act(MC, "PAYMENT", "2026-11-21", "2026-11-21", T(28, 9), n=7),
       act(MC, "PAYMENT", "2026-11-21", "2026-11-21", T(28, 10), n=3),
       act(SHEP, "PAYMENT", "2026-11-21", "2026-11-21", T(28, 11))]
w = World(dup)
res = w.run(Store(":memory:"))
check("one breakdown per date, however many updates", w.cs.calls.count(("2026-11-21", "2026-11-22")) == 1,
      w.cs.calls)
check("one result per store-day", sorted(r.store_id for r in hist(res, d="2026-11-21")) == [MC, SHEP])

print("10. missing / incomplete payment-source evidence")
import psycopg2  # noqa: E402
w = World(activity_error=psycopg2.errors.UndefinedTable("relation does not exist"))
st = Store(":memory:")
res = w.run(st)
selr = net(res, "selection")
check("discovery query fails -> selection FAIL (WARNING), fail closed",
      selr.state == FAIL and selr.severity == WARNING and selr.category == "historical_selection_unavailable")
check("no historical day is judged from an incomplete selection", hist(res) == [])
check("only the error class is recorded (no message, no SQL)",
      w.status[1]["selection"] == {"available": False, "error_class": "UndefinedTable"})
check("regular reconciliation is unaffected",
      len([r for r in res if r.check == "sales_reconciliation"]) == len(STORES) * 3)
check("sync failure is distinguished from reconciliation failure (own check + category)",
      selr.check == "historical_recheck" and selr.check != "sales_reconciliation")
w2 = World([act(MC, "REFUND", "2026-11-15", "2026-11-25", T(28, 9))])
w2.activity_error = None
res = w2.run(st)
check("selection recovers -> the selection incident resolves on evidence",
      net(res, "selection").state == OK
      and st.active_incident(dedup_key("revel", "historical_recheck", None, None, "selection")) is None)
# store sync unhealthy: not judged, recorded
sync = [r for r in World().sync if r["establishment_id"] != MC] + [
    {"establishment_id": MC, "resource": "orders_v2", "status": "success", "last_success_at": NOW - timedelta(hours=2)},
    {"establishment_id": MC, "resource": "payments_v2", "status": "error", "last_success_at": NOW - timedelta(hours=40)}]
w = World([act(MC, "REFUND", "2026-11-15", "2026-11-25", T(28, 9))], sync=sync)
res = w.run(Store(":memory:"))
check("store whose payment sync is failing/stale is NOT re-judged", hist(res, MC) == [])
check("...and the skip is recorded with the store and date",
      {"store_id": MC, "date": "2026-11-15"} in w.status[1]["skipped_sync"], w.status)
s = sel([act(MC, "REFUND", "2026-11-15", "2026-11-25", T(28, 9))], sync_ok=None)
check("unknown sync health -> nothing judged", s["selected"] == {} and len(s["skipped_sync"]) == 2)
s = sel([act(MC, "REFUND", "2026-11-15", "2026-11-25", T(28, 9))], last_checked={(MC, "2026-11-15"): T(28, 8)},
        sync_ok=set())
check("a skipped store-day stays pending (retried once the sync is healthy)",
      sel([act(MC, "REFUND", "2026-11-15", "2026-11-25", T(28, 9))],
          last_checked={(MC, "2026-11-15"): T(28, 8)})["selected"] != {})

print("11. legitimately reconciled historical day")
w = World([act(KATY, "PAYMENT", "2026-11-12", "2026-11-12", T(28, 9))])
st = Store(":memory:")
res = w.run(st)
rk = hist(res, KATY, "2026-11-12")
check("PASS from chat_sql -> OK, no incident, no review flag",
      len(rk) == 1 and rk[0].state == OK and rk[0].evidence["accounting_review_required"] is False
      and st.active_incident(rk[0].key) is None)

print("12. older day outside the configured limit")
s = sel([act(MC, "REFUND", "2026-10-20", "2026-11-25", T(28, 9))])
check("order day older than historical_max_age_days is not selected; the refund day is",
      picked(s) == {(MC, "2026-11-25")}, picked(s))
w = World([act(MC, "REFUND", "2026-10-20", "2026-11-25", T(28, 9))])
w.run(Store(":memory:"))
p = w.last_activity_params
check("query is bounded: activity window and date range passed as parameters",
      p["since"] == NOW - timedelta(hours=72) and p["oldest"] == OLDEST and p["newest"] == NEWEST, p)
check("future/today never selected",
      sel([act(MC, "PAYMENT", "2026-11-29", "2026-11-29", T(29, 9))], regular=set()) ["selected"] == {})

print("13. repeat runs without duplicate incidents")
a13 = [act(SHEP, "REFUND", "2026-11-18", "2026-11-25", T(27, 21), n=8)]
w = World(a13)
w.cs.days = {d: [mismatch(SHEP)] + [bd(x) for x in ALL_OK - {SHEP}] for d in ("2026-11-18", "2026-11-25")}
st = Store(":memory:")
w.run(st)
n1 = len(st.db.execute("SELECT * FROM incidents").fetchall())
calls1 = len(w.cs.calls)
for h in (13, 14, 15):
    w.run(st, now=ct(2026, 11, 29, h, 0))
n2 = len(st.db.execute("SELECT * FROM incidents").fetchall())
check("same evidence on later runs -> no recheck, no new incident", n1 == n2 and n1 >= 2, (n1, n2))
check("once open, the failing day is re-checked by the EXISTING open-incident rule, once per run",
      [c for c in w.cs.calls[calls1:] if c[0] == "2026-11-18"] == [("2026-11-18", "2026-11-19")] * 3,
      w.cs.calls[calls1:])
w.activity = a13 + [act(SHEP, "REFUND", "2026-11-18", "2026-11-28", ct(2026, 11, 29, 15, 30))]
res = w.run(st, now=ct(2026, 11, 29, 16, 0))
check("NEW evidence on an open-incident day -> no historical duplicate, still one incident",
      hist(res, SHEP, "2026-11-18") == []
      and len(st.db.execute("SELECT * FROM incidents WHERE business_date='2026-11-18'").fetchall()) == 1)
# a reconciled historical day is evaluated once per piece of evidence, not every run
w = World([act(KATY, "PAYMENT", "2026-11-12", "2026-11-12", T(28, 9))])
st = Store(":memory:")
w.run(st)
for h in (13, 14, 15):
    w.run(st, now=ct(2026, 11, 29, h, 0))
check("passing historical day: one breakdown for one piece of evidence across 4 runs",
      w.cs.calls.count(("2026-11-12", "2026-11-13")) == 1, w.cs.calls)
w.activity.append(act(KATY, "REFUND", "2026-11-12", "2026-11-28", ct(2026, 11, 29, 15, 10)))
w.run(st, now=ct(2026, 11, 29, 16, 0))
check("new evidence later -> evaluated exactly once more", w.cs.calls.count(("2026-11-12", "2026-11-13")) == 2)

print("14. failure followed by retry")
a14 = [act(MC, "PAYMENT", "2026-11-19", "2026-11-19", T(28, 9)),
       act(SHEP, "REFUND", "2026-11-18", "2026-11-18", T(28, 9))]
w = World(a14)
w.cs.fail_on = {"2026-11-19"}
st = Store(":memory:")
res = w.run(st)
rc = net(res, "rechecks")
check("a failed date -> rechecks FAIL WARNING naming the date and error class only",
      rc.state == FAIL and rc.severity == WARNING and "2026-11-19 (RuntimeError)" in rc.actual
      and "synthetic" not in rc.actual, rc.actual)
check("the other date still completes", len(hist(res, SHEP, "2026-11-18")) == 1)
check("nothing is recorded for the failed date (stays pending)",
      st.db.execute("SELECT 1 FROM latest_results WHERE dedup_key=?",
                    (dedup_key("revel", "sales_reconciliation", MC, "2026-11-19"),)).fetchone() is None)
w.cs.fail_on = set()
res = w.run(st, now=ct(2026, 11, 29, 13, 0))
check("next run retries exactly the failed date", ("2026-11-19", "2026-11-20") in w.cs.calls
      and len(hist(res, MC, "2026-11-19")) == 1 and hist(res, SHEP) == [])
check("the recheck-failure incident resolves after the successful retry",
      net(res, "rechecks").state == OK
      and st.active_incident(dedup_key("revel", "historical_recheck", None, None, "rechecks")) is None)

print("15. existing incident preservation")
st = Store(":memory:")
w = World()
w.cs.days = {"2026-11-22": [timing(MC)] + [bd(x) for x in ALL_OK - {MC}]}
w.run(st, now=ct(2026, 11, 23, 12, 0), cfg=make_cfg(lookback_days=1))
inc = st.active_incident(dedup_key("revel", "sales_reconciliation", MC, "2026-11-22"))
check("setup: existing MC 11-22 incident open", inc is not None)
before = dict(inc)
w.activity = [act(MC, "PAYMENT", "2026-11-22", "2026-11-19", T(28, 9))]
w.cs.days["2026-11-19"] = [timing(MC, "-3.10%")] + [bd(x) for x in ALL_OK - {MC}]
w.cs.calls.clear()
res = w.run(st)
check("open-incident day stays with the regular re-check (not duplicated by the historical pass)",
      hist(res, MC, "2026-11-22") == [] and w.cs.calls.count(("2026-11-22", "2026-11-23")) == 1)
after = st.active_incident(dedup_key("revel", "sales_reconciliation", MC, "2026-11-22"))
check("existing incident preserved: same id, still open, evidence untouched",
      after is not None and after["id"] == before["id"] and after["evidence"] == before["evidence"]
      and after["opened_at" if "opened_at" in after.keys() else "first_detected_at"]
      == before["opened_at" if "opened_at" in before.keys() else "first_detected_at"])
check("the mirror day 11-19 opens its OWN incident", st.active_incident(
      dedup_key("revel", "sales_reconciliation", MC, "2026-11-19")) is not None)
# an incident on a day NOT re-evaluated is never touched
st2 = Store(":memory:")
w = World()
w.cs.days = {"2026-11-10": [mismatch(KATY)] + [bd(x) for x in ALL_OK - {KATY}]}
w.run(st2, now=ct(2026, 11, 11, 12, 0), cfg=make_cfg(lookback_days=1))
old = st2.active_incident(dedup_key("revel", "sales_reconciliation", KATY, "2026-11-10"))
w.run(st2, cfg=make_cfg(recheck_open_max_days=10))   # 11-10 beyond both horizons now
check("an incident beyond every horizon is never auto-resolved",
      old is not None and st2.active_incident(dedup_key("revel", "sales_reconciliation", KATY,
                                                        "2026-11-10"))["id"] == old["id"])
# historical OK never resolves anything it did not evaluate
check("historical OK touches only its own key (resolve needs the same store-day key)",
      all(r.key.startswith("revel:sales_reconciliation:") for r in hist(res)))

print("bounded processing and backlog")
many = [act(MC, "REFUND", f"2026-11-{d:02d}", "2026-11-25", ct(2026, 11, 29, d % 12)) for d in range(1, 21)]
s = sel(many, max_dates=4)
check("at most max_dates_per_run dates selected; the rest is backlog",
      len(s["selected"]) == 4 and len(s["backlog"]) == 17, (len(s["selected"]), len(s["backlog"])))
check("most recent activity first", sorted(s["selected"]) ==
      sorted(sorted({f"2026-11-{d:02d}" for d in range(1, 21)} | {"2026-11-25"},
                    key=lambda d: (max(t["last_activity_at"] for ts in {**s["selected"], **s["backlog"]}[d].values()
                                       for t in ts), d), reverse=True)[:4]))
w = World(many)
st = Store(":memory:")
res = w.run(st)
bl = net(res, "backlog")
check("young backlog -> PENDING (queued), not an incident", bl.state == PENDING and "queued" in bl.title, bl.title)
hcalls = [c for c in w.cs.calls if c[0] not in ("2026-11-26", "2026-11-27", "2026-11-28")]
check("one run evaluates at most 4 historical dates", len(hcalls) == 4, hcalls)
runs = 1
while w.status[1]["backlog_dates"] and runs < 10:
    w.run(st, now=NOW + timedelta(hours=runs))
    runs += 1
check("the backlog drains across hourly runs (21 dates / 4 = 6 runs)", runs == 6 and not w.status[1]["backlog_dates"],
      runs)
old_backlog = [act(MC, "REFUND", f"2026-11-{d:02d}", "2026-11-25", T(27, 8)) for d in range(1, 11)]
w = World(old_backlog)
res = w.run(Store(":memory:"), cfg=make_cfg(historical_max_dates_per_run=1))
bl = net(res, "backlog")
check("backlog older than historical_backlog_warn_hours -> FAIL WARNING (visible, nothing skipped)",
      bl.state == FAIL and bl.severity == WARNING and bl.category == "historical_recheck_backlog", bl)
w = World(many)
cs_before = len(w.cs.calls)
res = w.run(Store(":memory:"), now=ct(2026, 11, 29, 9, 0))
check("inside the daily ingestion window: deferred, no historical result, no breakdown",
      [r for r in res if r.check == "historical_recheck"] == [] and hist(res) == []
      and w.status[1]["deferred"])
res = w.run(Store(":memory:"), cfg=make_cfg(historical_recheck_enabled=False))
check("disabled by config -> exactly the old behaviour",
      [r for r in res if r.check == "historical_recheck"] == [] and hist(res) == [])
w = World([act(MC, "PAYMENT", "2026-11-15", "2026-11-15", T(28, 9))])
res = w.run(Store(":memory:"), cfg=make_cfg(accepted_stores={str(MC): "test exclusion"}))
check("accepted (excluded) stores are not re-judged", hist(res, MC) == [])

print("16. AI Chat / MCP trust and accounting rules unchanged")
d = mcfg.DEFAULTS["revel"]
check("historical defaults are bounded",
      d["historical_activity_window_hours"] == 72 and d["historical_max_age_days"] == 35
      and d["historical_max_dates_per_run"] == 4 and d["historical_backlog_warn_hours"] == 24)
check("payment_timing severity default unchanged (WARNING)", d["payment_timing_severity"] == WARNING)
chat_src = open(os.path.join(ROOT, "chat_sql.py")).read()
check("chat_sql tolerance is still ±0.5%", "RECON_TOLERANCE_PCT = 0.5" in chat_src)
w = World([act(MC, "PAYMENT", "2026-11-15", "2026-11-15", T(28, 9))])
w.cs.days = {"2026-11-15": [timing(MC, "+0.60%")] + [bd(x) for x in ALL_OK - {MC}]}
res = w.run(Store(":memory:"))
r = hist(res, MC, "2026-11-15")[0]
check("historical verdict uses chat_sql's tolerance text (±0.5%)", r.expected == "orders vs payments within ±0.5%")
# public evidence carries no ids, amounts, tenders or users
allowed = {"activity", "order_business_date", "payment_business_date", "count", "last_activity_at"}
check("trigger evidence has only dates, type, count, time",
      all(set(t) == allowed for t in r.evidence["historical_recheck"]["triggers"]))
dump = json.dumps(w.status[1], default=str)
check("durable status has no order/payment ids or amounts",
      not any(k in dump for k in ("order_id", "payment_id", "amount", "tender", "user", "customer")))
view = open(os.path.join(ROOT, "migrations", "68_monitor_revel_financial_activity_view.sql")).read()
body = view.split("CREATE OR REPLACE VIEW", 1)[1].split("COMMENT ON VIEW", 1)[0]
import re  # noqa: E402
selected_cols = set()
for branch in body.split("UNION ALL"):
    cols = branch.split("SELECT", 1)[1].split("FROM", 1)[0]
    selected_cols |= {m.group(1) for m in re.finditer(r"AS (\w+)\s*(?:,|$)", cols, re.M)}
    selected_cols |= {"establishment_id"} if "establishment_id," in cols else set()
check("view exposes exactly: establishment, activity type, two business dates, three timestamps",
      selected_cols == {"establishment_id", "activity_type", "order_business_date",
                        "payment_business_date", "created_at", "updated_at", "ingested_at"},
      selected_cols)
check("view grant is to the monitor role only, SELECT only",
      "GRANT SELECT ON v_monitor_revel_financial_activity TO laynes_monitor" in view
      and "GRANT ALL" not in view and "payments_v2 TO" not in view)
base = os.environ.get("HISTRECHECK_BASE", "aeead3bb073e8d4aaeba5bdbe214520782fdddba")
try:
    changed = subprocess.run(["git", "-C", ROOT, "diff", "--name-only", base], capture_output=True,
                             text=True, check=True).stdout.split()
    changed += subprocess.run(["git", "-C", ROOT, "ls-files", "--others", "--exclude-standard"],
                              capture_output=True, text=True, check=True).stdout.split()
    forbidden = [f for f in changed if f in ("chat_sql.py", "pipeline.py", "revel_completeness.py",
                                             "hme_load.py", "migration_v2.py")
                 or f.startswith(("mcp_server/", "r365", "deploy/systemd", "frontend/"))
                 or (f.startswith("migrations/") and not f.startswith("migrations/68_"))]
    check("scope: chat_sql / MCP / sync / HME / R365 / timers / other migrations untouched",
          forbidden == [], forbidden)
except (subprocess.CalledProcessError, FileNotFoundError) as e:
    check("scope check (git available)", False, e)

# ═══════════════════════════════════════════════════════════════════════════
failed = [n for n, ok in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} passed" + (f"; FAILED: {failed}" if failed else ""))
sys.exit(1 if failed else 0)
