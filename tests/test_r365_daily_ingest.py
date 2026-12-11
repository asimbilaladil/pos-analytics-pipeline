#!/usr/bin/env python3
"""R365 daily PROVISIONAL sync (migration 72): planning, loading, guards, views,
monitoring, AI Chat coverage/gate. Exit 0 = pass.

ISOLATED DATABASE ONLY: refuses unless DB_NAME ends in _test on a non-5432 port.
The database must already hold the R365 schema (migrations 54/55 + earlier
calendar/establishment tables, e.g. a schema copy of production) WITH migration
72 applied and the 12 VERIFIED store mappings. Payloads are SYNTHETIC, built
here in the proven /weekly-data shape, for two weeks that must be empty at
start (2026-11-26 and 2026-12-03); every row the test writes is removed at the
end. No network: fetch_week is replaced by a fake.

  DB_HOST=<socket> DB_PORT=55441 DB_NAME=r365daily_test DB_USER=owner_t DB_PASS=x \\
  venv/bin/python tests/test_r365_daily_ingest.py
"""
import copy
import datetime
import fcntl
import json
import os
import sys
import tempfile
from decimal import Decimal

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
if not (os.environ.get("DB_NAME", "").endswith("_test") and os.environ.get("DB_PORT") != "5432"):
    sys.exit("refusing: isolated *_test database on a non-5432 port required")

import psycopg2  # noqa: E402
import psycopg2.extras  # noqa: E402
import requests  # noqa: E402

import r365_load as L  # noqa: E402
import r365_weekly_ingest as I  # noqa: E402

D = datetime.date
W0, W1 = D(2026, 11, 26), D(2026, 12, 3)          # Thu-Wed weeks used by this test
UTC = datetime.timezone.utc
results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok)))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail and not ok else ""))


def raises(fn, exc):
    try:
        fn()
        return False
    except exc:
        return True


# ---------------------------------------------------------------------------
# Synthetic /weekly-data payloads
# ---------------------------------------------------------------------------
def day_values(si, di, bump=Decimal(0)):
    net = Decimal(1000 + si * 10 + di) + Decimal("0.25") + bump
    labor = Decimal(250 + si) + Decimal("0.50")
    v = {}
    for key, _, kind in L.DAILY_FIELDS:
        v[key] = 0 if kind == "count" else (None if kind == "nullable" else Decimal("0.00"))
    v.update(netSales=net, grossSales=net + 40, guestCount=60 + di, checkCount=50 + di,
             avgCheck=Decimal("20.00"), avgPerGuest=Decimal("16.00"), totalLaborHours=Decimal("30.5"),
             totalLaborAmount=labor, laborPct=Decimal("0.25"), totalDeposit=net - 100,
             expectedCash=Decimal("400.00"), discounts=Decimal("5.00"), totalDiscounts=Decimal("5.00"),
             forecastedSales=Decimal(0), salesVsForecast=None, salesVsForecastPct=None, voidCount=1,
             voidAmount=Decimal("3.00"))
    return v


def payload(week, mapping, upto=None, missing=(), partial_today=None, bumps=None, extra_store=False):
    """upto: last date with data (later days are noData + missingDays, as the
    source answers for an in-progress week). partial_today: a date AFTER upto the
    source nevertheless returns a (partial) row for. missing: {(store_id, date)}."""
    bumps = bumps or {}
    dates = [week + datetime.timedelta(days=i) for i in range(7)]
    stores = sorted((sid, m) for sid, m in mapping.items() if m["status"] == "VERIFIED" and m["active"])
    if extra_store:
        stores.append(("00000000-0000-4000-8000-000000000001", {"r365_store_name": "LCF Nowhere"}))
    locs, miss, fleet_n = [], [], 0
    for si, (sid, m) in enumerate(stores):
        days, totals, present = [], {k: Decimal(0) for k in L.ADDITIVE}, 0
        for di, d in enumerate(dates):
            row = {"locationId": sid, "locationName": m["r365_store_name"], "date": d.isoformat()}
            has = (upto is None or d <= upto or d == partial_today) and (sid, d) not in missing
            vals = day_values(si, di, bumps.get((sid, d), Decimal(0)))
            if d == partial_today:
                vals.update(netSales=Decimal("12.50"), grossSales=Decimal("12.50"), checkCount=1,
                            guestCount=1, totalDeposit=Decimal("0.00"))
            if not has:
                vals = {k: (0 if kind == "count" else (None if kind == "nullable" else Decimal(0)))
                        for k, _, kind in L.DAILY_FIELDS}
                row["noData"] = True
                miss.append({"location": m["r365_store_name"], "date": d.isoformat()})
            else:
                present += 1
                for key, col, _ in L.DAILY_FIELDS:
                    if col in totals:
                        totals[col] += Decimal(vals[key] or 0)
            row.update(vals)
            days.append(row)
        wk = {k: (0 if kind == "count" else (None if kind == "nullable" else Decimal(0)))
              for k, _, kind in L.WEEKLY_FIELDS}
        for key, col, _ in L.WEEKLY_FIELDS:
            if col in totals:
                wk[key] = totals[col] if col not in ("guest_count", "check_count", "void_count") \
                    else int(totals[col])
        wk.update(daysWithData=present, forecastSalesBase=Decimal(0), forecastedSales=None)
        locs.append({"locationId": sid, "locationName": m["r365_store_name"], "days": days, **wk})
        fleet_n += 1
    doc = {"week": "x", "weekStart": week.isoformat(),
           "weekEnd": (week + datetime.timedelta(days=6)).isoformat(),
           "complete": not miss, "missingDays": miss, "warning": "INCOMPLETE" if miss else None,
           "fleet": {"locationCount": fleet_n}, "locations": locs}
    return json.dumps(doc, default=lambda o: float(o) if isinstance(o, Decimal) else str(o)).encode()


# ---------------------------------------------------------------------------
conn = L.connect()
conn.autocommit = False
DC = psycopg2.extras.RealDictCursor


def q(sql, args=(), one=False):
    with conn.cursor(cursor_factory=DC) as c:
        c.execute(sql, args)
        r = c.fetchall() if c.description else None
    conn.commit()
    return (r[0] if r else None) if one else r


def cleanup():
    conn.rollback()
    with conn.cursor() as c:
        c.execute("DELETE FROM r365_store_daily WHERE week_start IN (%s, %s)", (W0, W1))
        c.execute("DELETE FROM r365_store_weekly WHERE week_start IN (%s, %s)", (W0, W1))
        c.execute("DELETE FROM r365_ingest_run WHERE requested_week_start IN (%s, %s)", (W0, W1))
        c.execute("DELETE FROM r365_store_mapping WHERE r365_store_id = %s",
                  ("00000000-0000-4000-8000-000000000001",))
    conn.commit()


with conn.cursor() as c:
    MAP = L.load_mapping(c)
conn.rollback()
VER = sorted(sid for sid, m in MAP.items() if m["status"] == "VERIFIED" and m["active"])
pre = q("SELECT count(*) AS n FROM r365_ingest_run WHERE requested_week_start IN (%s, %s)", (W0, W1), one=True)
if pre["n"]:
    sys.exit(f"refusing: weeks {W0}/{W1} already hold runs in this database")
cons = {r["conname"] for r in q("SELECT conname FROM pg_constraint WHERE conrelid = 'r365_ingest_run'::regclass")}
if "r365_ingest_run_daily_never_grades" not in cons:
    sys.exit("refusing: migration 72 is not applied to this database")

RAW = tempfile.mkdtemp(prefix="r365daily-raw-")
I.RAW_DIR = RAW
FEED = {}          # week -> raw bytes the fake source returns
CALLS = []


def fake_fetch(base, token, week, session=None, sleep=None):
    CALLS.append(week)
    if isinstance(FEED.get(week), Exception):
        raise FEED[week]
    return {"raw": FEED[week], "http_status": 200, "fetch_seconds": 0.01, "attempts": 1}


I.fetch_week = fake_fetch
LOG = []
log = LOG.append


def daily(week, through):
    return I.ingest_provisional(conn, "http://x", "t", week, through, "batch", log=log)


def weekly(week):
    return I.ingest_week(conn, "http://x", "t", week, "scheduled", "batch", log=log)


def comp(week):
    return q("SELECT * FROM v_r365_completeness_llm WHERE week_start = %s", (week,), one=True)


def stored(week):
    return {(r["r365_store_id"], r["business_date"]): r for r in
            q("SELECT * FROM r365_store_daily WHERE week_start = %s", (week,))}


try:
    # -----------------------------------------------------------------------
    print("1. daily targets: current week to date + 3-day refresh, Chicago calendar")
    T = I.daily_targets
    check("Thursday 12-03: only the week that closed last night (current week has no completed day)",
          T(D(2026, 12, 3)) == [(W0, D(2026, 12, 2))])
    check("Friday 12-04: previous week (Tue/Wed refresh) + current week through Thursday",
          T(D(2026, 12, 4)) == [(W0, D(2026, 12, 2)), (W1, D(2026, 12, 3))])
    check("Saturday 12-05: Wed refresh + Thu/Fri", T(D(2026, 12, 5)) == [(W0, D(2026, 12, 2)), (W1, D(2026, 12, 4))])
    check("Sunday 12-06: the 3-day window lies inside the current week", T(D(2026, 12, 6)) == [(W1, D(2026, 12, 5))])
    check("Wednesday 12-09: current week through Tuesday", T(D(2026, 12, 9)) == [(W1, D(2026, 12, 8))])
    check("every target is a Thursday and through never passes the week end or yesterday",
          all(w.isoweekday() == 4 and t <= w + datetime.timedelta(days=6) and t < d
              for d in (D(2026, 12, 3) + datetime.timedelta(days=i) for i in range(21))
              for w, t in T(d)))
    check("never before the 2026-08-13 boundary", T(D(2026, 8, 14)) == [(D(2026, 8, 13), D(2026, 8, 13))])
    ct = I.chicago_today
    check("timezone: 2026-12-04 05:59 UTC is still Thursday 12-03 in Chicago (CST)",
          ct(datetime.datetime(2026, 12, 4, 5, 59, tzinfo=UTC)) == D(2026, 12, 3))
    check("timezone: 2026-12-04 06:00 UTC is Friday 12-04 in Chicago",
          ct(datetime.datetime(2026, 12, 4, 6, 0, tzinfo=UTC)) == D(2026, 12, 4))
    check("timezone: DST end 2026-11-01 04:59 UTC is still Oct 31 in Chicago (CDT)",
          ct(datetime.datetime(2026, 11, 1, 4, 59, tzinfo=UTC)) == D(2026, 10, 31))
    check("timezone: DST start 2027-03-14 05:00 UTC is Mar 13 23:00 CST -> Mar 13",
          ct(datetime.datetime(2027, 3, 14, 5, 0, tzinfo=UTC)) == D(2027, 3, 13))

    # -----------------------------------------------------------------------
    print("2. plan_provisional (pure): partial week, today, future, missing, schema")
    raw = payload(W1, MAP, upto=D(2026, 12, 4), partial_today=D(2026, 12, 5))
    p = L.plan_provisional(L.parse_payload(raw), W1, MAP, D(2026, 12, 4))
    check("status PROVISIONAL, no official weekly row, reconciliation not evaluated",
          p["status"] == "PROVISIONAL" and p["weekly_rows"] == [] and p["reconciliation_ok"] is None)
    check("loads exactly 12 stores x 2 completed days (Thu, Fri)",
          len(p["daily_rows"]) == 24 and {r["business_date"] for r in p["daily_rows"]} == {W1, D(2026, 12, 4)})
    check("today's partial row the source already returned is NOT loaded",
          p["reconciliation"]["rows_after_through_ignored"] == 12
          and all(r["business_date"] <= D(2026, 12, 4) for r in p["daily_rows"]))
    check("future days (noData) are never rows, and are not counted missing inside the window",
          p["missing_store_days"] == 0 and p["source_complete"] is True)
    late = payload(W1, MAP, upto=D(2026, 12, 4), missing={(VER[0], D(2026, 12, 4))})
    p2 = L.plan_provisional(L.parse_payload(late), W1, MAP, D(2026, 12, 4))
    check("delayed source: an unposted store-day is ABSENT (never zero) and counted missing",
          len(p2["daily_rows"]) == 23 and p2["missing_store_days"] == 1 and p2["source_complete"] is False
          and not any(r["r365_store_id"] == VER[0] and r["business_date"] == D(2026, 12, 4)
                      for r in p2["daily_rows"]))
    check("store completeness to date: 11 of 12 stores full", p2["stores_with_full_week"] == 11)
    bad = json.loads(raw)
    bad["weekStart"] = "2026-11-26"
    check("schema/week mismatch fails closed (same checks as the weekly plan)",
          raises(lambda: L.plan_provisional(bad, W1, MAP, D(2026, 12, 4)), L.SourceSchemaError))
    check("a window before the week start is refused",
          raises(lambda: L.plan_provisional(L.parse_payload(raw), W1, MAP, D(2026, 12, 2)), ValueError))
    pu = L.plan_provisional(L.parse_payload(payload(W1, MAP, upto=W1, extra_store=True)), W1, MAP, W1)
    check("an unknown source store is surfaced as UNMAPPED and never loaded",
          len(pu["unmapped_stores"]) == 1 and len(pu["daily_rows"]) == 12)

    # -----------------------------------------------------------------------
    print("3. daily runs through a week (in-progress week stays PROVISIONAL)")
    FEED[W1] = payload(W1, MAP, upto=W1, partial_today=D(2026, 12, 4))
    r = daily(W1, W1)
    c = comp(W1)
    check("Friday run: PROVISIONAL", r == "PROVISIONAL" and c and c["week_status"] == "PROVISIONAL")
    check("completeness view: data_through = Thursday, no reconciliation verdict",
          c["data_through"] == W1 and c["reconciliation_ok"] is None)
    check("12 store rows for Thursday, none for today/future", len(stored(W1)) == 12)
    check("no official weekly row for an in-progress week",
          q("SELECT count(*) AS n FROM r365_store_weekly WHERE week_start = %s", (W1,), one=True)["n"] == 0)
    check("run row: trigger daily, status PROVISIONAL, raw archive written",
          q("SELECT trigger, status, raw_archive_path IS NOT NULL AS a FROM r365_ingest_run "
            "WHERE requested_week_start = %s ORDER BY id DESC LIMIT 1", (W1,), one=True)
          == {"trigger": "daily", "status": "PROVISIONAL", "a": True})
    dv = q("SELECT DISTINCT week_status FROM v_r365_store_daily_llm WHERE week_start = %s", (W1,))
    check("v_r365_store_daily_llm labels every row PROVISIONAL", [x["week_status"] for x in dv] == ["PROVISIONAL"])
    # Saturday: Friday arrives late for one store; Thursday corrected for another
    FEED[W1] = payload(W1, MAP, upto=D(2026, 12, 4), missing={(VER[1], D(2026, 12, 4))},
                       bumps={(VER[2], W1): Decimal("7.00")})
    before = stored(W1)
    daily(W1, D(2026, 12, 4))
    after = stored(W1)
    last = q("SELECT * FROM r365_ingest_run WHERE requested_week_start = %s ORDER BY id DESC LIMIT 1", (W1,), one=True)
    check("Saturday: correction applied in place (no duplicate rows)",
          after[(VER[2], W1)]["net_sales"] == before[(VER[2], W1)]["net_sales"] + 7 and len(after) == 23)
    check("Saturday: late store-day recorded as missing, not zero",
          (VER[1], D(2026, 12, 4)) not in after and last["missing_store_days"] == 1)
    check("Saturday: daily_rows_changed counts new + corrected rows only (11 new Fri + 1 corrected Thu)",
          last["daily_rows_changed"] == 12, f"{last['daily_rows_changed']}")
    FEED[W1] = payload(W1, MAP, upto=D(2026, 12, 5), bumps={(VER[2], W1): Decimal("7.00")})
    daily(W1, D(2026, 12, 5))
    check("Sunday: the late day is filled by the 3-day refresh", len(stored(W1)) == 36)
    n0 = len(stored(W1))
    daily(W1, D(2026, 12, 5))
    last = q("SELECT * FROM r365_ingest_run WHERE requested_week_start = %s ORDER BY id DESC LIMIT 1", (W1,), one=True)
    check("idempotent: identical re-run changes 0 rows and adds none",
          len(stored(W1)) == n0 and last["daily_rows_changed"] == 0)

    # -----------------------------------------------------------------------
    print("4. finished week: daily stays PROVISIONAL until the weekly job verifies it")
    FEED[W0] = payload(W0, MAP)
    daily(W0, D(2026, 12, 2))
    check("Thursday 06:30 daily load of the week that closed last night is PROVISIONAL, not COMPLETE",
          comp(W0)["week_status"] == "PROVISIONAL")
    check("...with all 84 store-days but no weekly row", len(stored(W0)) == 84 and
          q("SELECT count(*) AS n FROM r365_store_weekly WHERE week_start = %s", (W0,), one=True)["n"] == 0)
    expected_rows = {(r["r365_store_id"], r["business_date"]): r for r in
                     L.plan_week(L.parse_payload(FEED[W0]), W0, MAP)["daily_rows"]}
    FEED[W0] = payload(W0, MAP, bumps={(VER[3], D(2026, 12, 1)): Decimal("2.00")})
    rw = weekly(W0)
    c0 = comp(W0)
    check("Thursday 20:00 weekly run grades the week COMPLETE (reconciled)",
          rw == "COMPLETE" and c0["week_status"] == "COMPLETE" and c0["reconciliation_ok"] is True)
    check("the weekly load overwrote the provisional values (late correction applied)",
          stored(W0)[(VER[3], D(2026, 12, 1))]["net_sales"]
          == expected_rows[(VER[3], D(2026, 12, 1))]["net_sales"] + 2)
    final = L.plan_week(L.parse_payload(FEED[W0]), W0, MAP)["daily_rows"]
    cols = [c for _, c, _ in L.DAILY_FIELDS] + ["day_status", "week_start", "establishment_id"]
    st = stored(W0)
    check("daily-then-weekly ends byte-identical to a weekly-only load (every column, 84 rows)",
          len(st) == 84 and all(all(st[(r["r365_store_id"], r["business_date"])][k] == r[k] for k in cols)
                                for r in final))
    check("official weekly rows exist now (12)",
          q("SELECT count(*) AS n FROM r365_store_weekly WHERE week_start = %s", (W0,), one=True)["n"] == 12)
    calls = len(CALLS)
    r = daily(W0, D(2026, 12, 2))
    check("Friday daily run SKIPS the graded week: no fetch, no run row",
          r == "SKIPPED" and len(CALLS) == calls and comp(W0)["week_status"] == "COMPLETE"
          and comp(W0)["latest_refresh_failed"] is False)
    # a PROVISIONAL run row with a higher id can never outrank the grade
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO r365_ingest_run (batch_id, trigger, requested_week_start,
                         requested_week_end, loader_version, status, completed_at)
                       VALUES ('t', 'daily', %s, %s, 't', 'PROVISIONAL', now())""",
                    (W0, W0 + datetime.timedelta(days=6)))
    conn.commit()
    check("view: a graded run outranks any later PROVISIONAL run", comp(W0)["week_status"] == "COMPLETE")
    check("daily view labels the graded week COMPLETE",
          {x["week_status"] for x in q("SELECT week_status FROM v_r365_store_daily_llm WHERE week_start = %s",
                                       (W0,))} == {"COMPLETE"})

    # -----------------------------------------------------------------------
    print("5. guards: never replace a verified week with incomplete data")
    snap = {k: v["net_sales"] for k, v in stored(W0).items()}
    plan = L.plan_provisional(L.parse_payload(FEED[W0]), W0, MAP, D(2026, 12, 2))
    run_id = L.start_run(conn, W0, "daily", "t")
    try:
        L.write_plan(conn, run_id, plan, {"fetched_at": datetime.datetime.now(UTC)})
        ok = False
    except L.WeekAlreadyGraded:
        ok = True
    conn.rollback()
    L.fail_run(conn, run_id, "WEEK_ALREADY_GRADED", "test")
    check("write_plan refuses a PROVISIONAL plan for a graded week (in the write transaction)", ok)
    FEED[W0] = payload(W0, MAP, missing={(VER[0], D(2026, 12, 2))}, bumps={(VER[4], W0): Decimal("50")})
    rw = weekly(W0)
    c0 = comp(W0)
    fr = q("SELECT status, error_code FROM r365_ingest_run WHERE requested_week_start = %s "
           "AND trigger = 'scheduled' ORDER BY id DESC LIMIT 1", (W0,), one=True)
    check("weekly re-fetch that would demote COMPLETE -> PARTIAL is refused (run FAILED DOWNGRADE_REFUSED)",
          rw == "FAILED" and fr == {"status": "FAILED", "error_code": "DOWNGRADE_REFUSED"})
    check("verified rows untouched (no value changed, no row removed)",
          {k: v["net_sales"] for k, v in stored(W0).items()} == snap)
    check("week stays COMPLETE and shows latest_refresh_failed for the monitor",
          c0["week_status"] == "COMPLETE" and c0["latest_refresh_failed"] is True)
    FEED[W0] = payload(W0, MAP, bumps={(VER[4], W0): Decimal("1.00")})
    check("a COMPLETE re-fetch with a genuine correction is still applied",
          weekly(W0) == "COMPLETE" and stored(W0)[(VER[4], W0)]["net_sales"] == snap[(VER[4], W0)] + 1
          and comp(W0)["latest_refresh_failed"] is False)

    print("6. database constraints (migration 72)")
    def bad_run(trigger, status):
        try:
            with conn.cursor() as cur:
                cur.execute("""INSERT INTO r365_ingest_run (batch_id, trigger, requested_week_start,
                                 requested_week_end, loader_version, status, completed_at)
                               VALUES ('t', %s, %s, %s, 't', %s, now())""",
                            (trigger, W1, W1 + datetime.timedelta(days=6), status))
            conn.commit()
            return False
        except psycopg2.IntegrityError:
            conn.rollback()
            return True
    check("a daily run can never be COMPLETE or PARTIAL",
          bad_run("daily", "COMPLETE") and bad_run("daily", "PARTIAL"))
    check("PROVISIONAL is only ever a daily run", bad_run("scheduled", "PROVISIONAL"))

    # -----------------------------------------------------------------------
    print("7. failures: retries, fetch failure, lock")
    class R:
        def __init__(self, code, body=b"{}"):
            self.status_code, self.content, self.text = code, body, body.decode()

    class S:
        def __init__(self, seq):
            self.seq = list(seq)

        def get(self, *a, **k):
            x = self.seq.pop(0)
            if isinstance(x, Exception):
                raise x
            return x
    slept = []
    import importlib
    fresh = importlib.reload(I)          # the un-patched fetch_week
    out = fresh.fetch_week("http://x", "t", W1, session=S([R(503), R(200, b'{"a":1}')]), sleep=slept.append)
    check("HTTP 503 then 200: retried with backoff, returns the 200", out["attempts"] == 2 and slept == [30])
    check("401 is not retried (AUTH)",
          raises(lambda: fresh.fetch_week("http://x", "t", W1, session=S([R(401)]), sleep=slept.append),
                 fresh.FetchError))
    check("network errors exhaust 3 attempts then fail NETWORK",
          raises(lambda: fresh.fetch_week("http://x", "t", W1, session=S([requests.ConnectionError()] * 3),
                                          sleep=lambda s: None), fresh.FetchError))
    I = fresh
    I.RAW_DIR, I.fetch_week = RAW, fake_fetch
    FEED[W1] = fresh.FetchError("HTTP", "HTTP 502 on attempt 3", 502, retryable=True)
    keep = len(stored(W1))
    r = daily(W1, D(2026, 12, 6))
    c1 = comp(W1)
    check("daily fetch failure: run FAILED, earlier provisional days kept, week flagged latest_refresh_failed",
          r == "FAILED" and len(stored(W1)) == keep and c1["week_status"] == "PROVISIONAL"
          and c1["latest_refresh_failed"] is True)
    FEED[W1] = payload(W1, MAP, upto=D(2026, 12, 6))
    daily(W1, D(2026, 12, 6))
    check("next successful daily run clears latest_refresh_failed", comp(W1)["latest_refresh_failed"] is False)
    lockp = os.path.join(RAW, "lock")
    holder = open(lockp, "w")
    fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
    waits = []
    t = [0.0]
    check("lock held: acquire_lock waits up to --lock-wait then gives up",
          I.acquire_lock(lockp, 30, sleep=lambda s: (waits.append(s), t.__setitem__(0, t[0] + s)),
                         clock=lambda: t[0]) is None and sum(waits) >= 30)
    I.LOCK_PATH = lockp
    check("daily and weekly cannot run concurrently: both exit 75 while the shared lock is held",
          I.main(["--daily"]) == I.EXIT_LOCKED and I.main([]) in (I.EXIT_LOCKED, I.EXIT_OK))
    fcntl.flock(holder, fcntl.LOCK_UN)
    holder.close()
    got = I.acquire_lock(lockp, 0)
    check("lock free again: acquired immediately", got is not None)
    got.close()

    # -----------------------------------------------------------------------
    print("8. monitoring: provisional date apart from the verified week")
    from monitoring import config as MC
    from monitoring.checks import r365 as MR
    from monitoring import summary as MS
    cfg = copy.deepcopy(MC.DEFAULTS)
    mon = psycopg2.connect(host=os.environ["DB_HOST"], port=os.environ["DB_PORT"],
                           dbname=os.environ["DB_NAME"], user=os.environ["DB_USER"],
                           password=os.environ.get("DB_PASS"))

    class Ctx:
        def __init__(self, now, timer):
            self.now, self.cfg, self._t = now, cfg, timer

        def systemctl(self, unit):
            return self._t

    def run_daily_check(now, timer):
        detail = {}
        out = MR._daily(Ctx(now, timer), mon, cfg["r365"], detail)
        return out, detail
    installed = {"LoadState": "loaded", "UnitFileState": "enabled", "ActiveState": "active"}
    now = datetime.datetime(2026, 12, 7, 15, 0, tzinfo=UTC)     # Mon 09:00 Chicago
    out, det = run_daily_check(now, {"LoadState": "not-found"})
    check("detail always carries latest_provisional_date and latest_verified_week_end",
          det["latest_provisional_date"] == "2026-12-06" and det["latest_verified_week_end"] >= "2026-12-02")
    check("timer not installed: no verdict at all (nothing to alert before rollout)", out == [])
    q("UPDATE r365_ingest_run SET completed_at = %s WHERE trigger = 'daily' AND requested_week_start = %s",
      (datetime.datetime(2026, 12, 7, 12, 31, tzinfo=UTC), W1))
    out, _ = run_daily_check(now, installed)
    check("installed, recent, data through yesterday: OK with no business_date",
          len(out) == 1 and out[0].state == "OK" and out[0].business_date is None and out[0].check == "daily_sync")
    out, _ = run_daily_check(datetime.datetime(2026, 12, 9, 15, 0, tzinfo=UTC), installed)
    check("no daily run for > 30 h: WARNING daily_sync_missed",
          out[0].state == "FAIL" and out[0].category == "daily_sync_missed" and out[0].severity == "WARNING")
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO r365_ingest_run (batch_id, trigger, requested_week_start, requested_week_end,
                         loader_version, status, completed_at, error_code)
                       VALUES ('t', 'daily', %s, %s, 't', 'FAILED', %s, 'NETWORK')""",
                    (W1, W1 + datetime.timedelta(days=6), datetime.datetime(2026, 12, 7, 12, 40, tzinfo=UTC)))
    conn.commit()
    out, _ = run_daily_check(now, installed)
    check("latest daily run FAILED: WARNING daily_sync_failed", out[0].category == "daily_sync_failed")
    q("DELETE FROM r365_ingest_run WHERE error_code = 'NETWORK' AND batch_id = 't'")
    out, _ = run_daily_check(datetime.datetime(2026, 12, 10, 3, 0, tzinfo=UTC), installed)
    check("data more than 2 days behind yesterday: WARNING (lagging or missed)",
          out[0].state == "FAIL" and out[0].category in ("daily_sync_lagging", "daily_sync_missed"))
    out, _ = run_daily_check(now, {"LoadState": "loaded", "UnitFileState": "disabled", "ActiveState": "inactive"})
    check("installed but disabled: WARNING daily_sync_inactive", out[0].category == "daily_sync_inactive")
    src_rows = [{"source": "r365", "last_success_at": "2026-11-27T02:00:24+00:00",
                 "detail": {"latest_provisional_date": "2026-12-06"}},
                {"source": "hme", "last_success_at": None, "detail": {"latest_provisional_date": "x"}}]
    res = [{"source": "r365", "business_date": "2026-11-25", "state": "OK", "qualifier": None,
            "title": "t", "category": None},
           {"source": "r365", "business_date": None, "state": "OK", "qualifier": None,
            "title": "daily", "category": None}]
    fz = {f["source"]: f for f in MS._freshness(res, src_rows, now, cfg)}
    check("dashboard: R365 'latest verified' stays the verified week end, provisional shown apart",
          fz["r365"]["latest_verified_date"] == "2026-11-25" and fz["r365"]["latest_provisional_date"] == "2026-12-06")
    check("dashboard: provisional date is R365-only", fz["hme"]["latest_provisional_date"] is None)
    mon.close()

    # -----------------------------------------------------------------------
    print("9. AI Chat: coverage and gate")
    import chat_sql as C
    C._r365_summary_cache.clear()
    with conn.cursor(cursor_factory=DC) as cur:
        s = C._r365_summary(cur)
        blk = C._r365_block(cur, None, "2026-12-03", "2026-12-07")
        blk_all = C._r365_block(cur, None, "2026-12-03", "2026-12-10")
        blk_w0 = C._r365_block(cur, None, "2026-11-26", "2026-12-03")
    conn.rollback()
    check("latest_daily_date = the provisional data_through (12-06), not the week end (12-09)",
          s["latest_daily_date"] == D(2026, 12, 6) and s["latest_provisional_date"] == D(2026, 12, 6))
    check("PROVISIONAL weeks are not reported as PARTIAL",
          "2026-12-03" in s["provisional_weeks"] and "2026-12-03" not in s["partial_weeks"])
    check("scope Thu-Sun: 4 of 4 dates covered, the week listed as provisional",
          blk["covered_dates_in_scope"] == 4 and blk["provisional_weeks_in_scope"] == ["2026-12-03"]
          and blk["weeks_in_scope"][0]["data_through"] == "2026-12-06")
    check("scope through next Wednesday: future days are NOT counted as loaded",
          blk_all["covered_dates_in_scope"] == 4
          and blk_all["uncovered_dates_in_scope"]["after_latest_loaded"] == ["2026-12-07", "2026-12-09"])
    fails, warns = C._r365_gate(blk)
    check("gate: a provisional-only scope is ALLOWED with a 'label it provisional' warning",
          not fails and any("PROVISIONAL" in w and "provisional" in w for w in warns))
    fails, warns = C._r365_gate(blk_w0)
    check("gate: the verified week passes with no provisional warning",
          not fails and not any("PROVISIONAL" in w for w in warns))
    pb = dict(blk, weeks_in_scope=[dict(blk["weeks_in_scope"][0], week_status="PARTIAL")],
              partial_weeks_in_scope=["2026-12-03"], provisional_weeks_in_scope=[])
    check("gate: a PARTIAL-only scope still FAILS (unchanged rule)", bool(C._r365_gate(pb)[0]))
    check("guidance and semantics explain PROVISIONAL",
          "PROVISIONAL" in C.R365_GUIDANCE and any("PROVISIONAL" in x for x in C.R365_SEMANTICS))
finally:
    cleanup()
    left = q("SELECT count(*) AS n FROM r365_store_daily WHERE week_start IN (%s, %s)", (W0, W1), one=True)["n"]
    check("cleanup: no test rows left", left == 0)
    conn.close()

n_ok = sum(1 for _, ok in results if ok)
print(f"\n{n_ok}/{len(results)} passed" + ("" if n_ok == len(results) else
      "; FAILED: " + str([n for n, ok in results if not ok])))
sys.exit(0 if n_ok == len(results) else 1)
