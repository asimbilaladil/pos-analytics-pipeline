#!/usr/bin/env python3
"""HME store-level validation, automatic recovery and monitoring (migration 73).

Run ONLY against an isolated, disposable database with migration 73 applied
(tests/isolated_db.require_isolated refuses anything else), with the
downloader branch that writes store_validation:

    HME_DOWNLOADER_DIR=<hme-report-downloader checkout >= 1.9.0> \\
    DB_HOST=... DB_PORT=<not 5432> DB_NAME=<..._test> DB_USER=... DB_PASS=... \\
    venv/bin/python tests/test_hme_store_level_recovery.py

Fixtures are the REAL stored extracts for 2026-12-03..05 and the known
wrong-range captures, re-validated by the new downloader exactly as
hme_querydata 1.9.0 would have written them (replay(); counts only, nothing is
re-fetched). No network, no HME login, no production database.

Covers: normal day; Shepherd 12-04 and 12-05; one store failing while 10 pass;
wrong-range captures; wrong tenant; empty report; failed authentication and
the lockout guard; partially settled data; corrections arriving later;
VERIFIED data protected; duplicate retries; missing historical dates; gap-sweep
limits and escalation; concurrency; store-mapping / validation errors;
PARTIAL/UNVERIFIED reporting; AI Chat never serving unverified data as final;
incident creation, grouping and resolution; migration identity and rollback.
"""
import copy
import datetime
import importlib.util
import json
import os
import sys
import tempfile
import time

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
import isolated_db  # noqa: E402

isolated_db.require_isolated()
for k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
    os.environ.pop(k, None)
DOWNLOADER = os.environ.get("HME_DOWNLOADER_DIR", "/opt/hme-report-downloader")
sys.path.insert(0, DOWNLOADER)
from hme import facts  # noqa: E402

if not hasattr(facts, "assess_goal_validation"):
    sys.exit(f"REFUSING: {DOWNLOADER} predates store-level validation (hme_querydata 1.9.0)")

import psycopg2  # noqa: E402
import psycopg2.extras  # noqa: E402

import chat_sql as C  # noqa: E402
import hme_daily_ingest as I  # noqa: E402
import hme_gap_sweep as G  # noqa: E402
import hme_load as L  # noqa: E402
import hme_reconciliation_retry as RT  # noqa: E402
import hme_recovery as R  # noqa: E402
import hme_trust_sql  # noqa: E402
from monitoring import config as mcfg  # noqa: E402
from monitoring import engine  # noqa: E402
from monitoring.checks import hme as mon_hme  # noqa: E402
from monitoring.model import FAIL, OK, PENDING  # noqa: E402
from monitoring.store import Store  # noqa: E402

RAW = "/var/lib/laynes/hme/raw"
UTC = datetime.timezone.utc
SHEPHERD, ELLA = 15, 7                 # establishments of HME 115 and HME 109
results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok)))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {str(detail)[:400]}" if not ok and detail else ""))


def section(t):
    print(f"\n== {t}")


def replay(rel):
    """The stored extract as hme_querydata 1.9.0 would have written it from the
    SAME capture: goal validation re-run by the downloader's own code."""
    d = json.load(open(os.path.join(RAW, rel)))
    built = {k: {"rows": copy.deepcopy(v)} for k, v in d["facts"].items()}
    built["goal_observations"]["dated"] = (d.get("goal_consistency") or {}).get("dated") is True
    gc, cls, flags, after, q, sv = facts.assess_goal_validation(built)
    fresh = {k: v for k, v in (d.get("freshness_detail") or {}).items()
             if k not in ("ok", "goal_buckets_within_day_totals")}
    fresh.update(flags)
    fresh["ok"] = all(fresh.values())
    d["facts"] = {k: (after[k]["rows"] if after.get(k) else []) for k in d["facts"]}
    d.update(goal_consistency=gc, freshness_detail=fresh, freshness_ok=fresh["ok"],
             store_validation=sv, quarantined_facts={"goal_observations": q},
             validation_schema=2, extractor_version="hme_querydata/1.9.0+replay")
    return d


def conn_rw():
    return isolated_db.rw()


def q(sql, args=(), db=None):
    c = conn_rw() if db is None else psycopg2.connect(
        host=os.environ["DB_HOST"], port=os.environ["DB_PORT"], dbname=db,
        user=os.environ["DB_USER"], password=os.environ["DB_PASS"])
    try:
        cur = c.cursor()
        cur.execute(sql, args)
        out = cur.fetchall() if cur.description else None
        c.commit()
        return out
    finally:
        c.close()


def load(doc, **kw):
    c = conn_rw()
    try:
        return L.load(copy.deepcopy(doc), c, allow_partial_stores=True, **kw)
    finally:
        c.close()


def trust(d):
    return {e: (t, r) for e, t, r in q(
        "SELECT establishment_id, trust_status, store_result_reason "
        "FROM v_hme_store_day_trust_llm WHERE business_date = %s", (d,))}


def by_est(res):
    return {r["revel_establishment_id"]: r for r in res["store_results"]}


def plan(d, now=None):
    c = conn_rw()
    try:
        return R.plan_date(d, R.read_date_state(c, d), now=now)
    finally:
        c.close()


# ---------------------------------------------------------------------------
section("migration 73: existing data and views unchanged")
TRUST_HASH = ("SELECT md5(string_agg(t::text, '|' ORDER BY establishment_id, business_date)) "
              "FROM v_hme_store_day_trust_llm t")
STATUS_HASH = ("SELECT md5(string_agg(t::text, '|' ORDER BY establishment_id)) "
               "FROM v_hme_store_status_llm t")
check("v_hme_store_day_trust_llm output byte-identical to the pre-73 template",
      q(TRUST_HASH) == q(TRUST_HASH, db="hme_tmpl_test"))
check("v_hme_store_status_llm output byte-identical to the pre-73 template",
      q(STATUS_HASH) == q(STATUS_HASH, db="hme_tmpl_test"))
check("no existing store result changed (row hash identical)",
      q("SELECT md5(string_agg(x::text,'|' ORDER BY run_id, revel_establishment_id, hme_store_number)) "
        "FROM hme_store_ingest_result x")
      == q("SELECT md5(string_agg(x::text,'|' ORDER BY run_id, revel_establishment_id, hme_store_number)) "
           "FROM hme_store_ingest_result x", db="hme_tmpl_test"))
check("hme_extract_attempt exists, empty, readable by laynes_monitor",
      q("SELECT count(*), has_table_privilege('laynes_monitor','hme_extract_attempt','SELECT') "
        "FROM hme_extract_attempt") == [(0, True)])
check("laynes_ro has NO access to the attempt audit",
      q("SELECT has_table_privilege('laynes_ro','hme_extract_attempt','SELECT')") == [(False,)])
try:
    q("INSERT INTO hme_store_ingest_result (run_id, business_date, revel_establishment_id, "
      "hme_store_number, status, reason_code) SELECT run_id, business_date, 15, '115', "
      "'SUCCESS', 'GOAL_UNVERIFIED' FROM hme_ingest_run ORDER BY run_id LIMIT 1")
    check("CHECK: GOAL_UNVERIFIED can only be PARTIAL", False)
except psycopg2.errors.CheckViolation:
    check("CHECK: GOAL_UNVERIFIED can only be PARTIAL", True)

# ---------------------------------------------------------------------------
section("14. missing / failed historical dates are classified before any load")
p4 = plan("2026-12-04")
check("2026-12-04 (run 636 'extractor rc=3', no rows): NETWORK, recoverable",
      p4["action"] == R.NETWORK and len(p4["unverified"]) == 11, p4)
p5 = plan("2026-12-05")
check("2026-12-05 (run 637): NETWORK, recoverable", p5["action"] == R.NETWORK, p5)
p1007 = plan("2026-10-07")
check("2026-10-07 (TenantScopeError, rc=1, no facts): MANUAL, never automatic",
      p1007["action"] == R.MANUAL, p1007)
p1002 = plan("2026-10-02")
check("2026-10-02 (rc=3, empty PA facts): classified recoverable (outside the 14-day sweep window)",
      p1002["action"] == R.NETWORK, p1002)
check("2026-12-03 (all 11 VERIFIED): NONE -- nothing is downloaded",
      plan("2026-12-03")["action"] == R.NONE)
check("sweep window = the 14 previous Chicago dates, oldest first",
      G.window(datetime.date(2026, 12, 7)) == [datetime.date(2026, 11, 23) + datetime.timedelta(days=i)
                                               for i in range(14)])

# ---------------------------------------------------------------------------
section("20a. monitoring: a whole-day failure is ONE day incident, not 11 store incidents")
MON_NOW = datetime.datetime(2026, 12, 6, 23, 0, tzinfo=UTC)
cfg = mcfg._merge(mcfg.DEFAULTS, {"hme": {"lookback_days": 4}})


def mon_conn():
    return psycopg2.connect(host=os.environ["DB_HOST"], port=os.environ["DB_PORT"],
                            dbname=os.environ["DB_NAME"], user="laynes_monitor",
                            password="hmerec-mon-test-only",
                            options="-c default_transaction_read_only=on")


ST = Store(":memory:")


def monitor_pass(now=MON_NOW, store=None):
    st = ST if store is None else store
    ctx = engine.Context(cfg, st, now, "data", pg_connect=mon_conn)
    try:
        res = mon_hme.days(ctx)
    finally:
        ctx.close()
    engine.apply_results(st, cfg, res, now)
    return res


# A store incident opened by the OLD code for 12-05 (the 11-duplicate pattern).
from monitoring.model import CheckResult, HIGH  # noqa: E402
old = CheckResult(source="hme", check="store_day_trust", state=FAIL, severity=HIGH,
                  store_id=6, store_name="LCF Katy", business_date="2026-12-05",
                  title="No HME data for the store-day (no ingestion run)", category="missing_ingestion")
ST.open_incident(old, MON_NOW - datetime.timedelta(hours=3))
r1 = monitor_pass()
day5 = [r for r in r1 if r.check == "day_reconciliation" and r.business_date == "2026-12-05"][0]
st5 = [r for r in r1 if r.check == "store_day_trust" and r.business_date == "2026-12-05"]
day4f = [r for r in r1 if r.check == "day_reconciliation" and r.business_date == "2026-12-04"][0]
check("12-04 day: FAIL 'extract refused by validation' (run 636: rc=3), all 11 stores named",
      day4f.state == FAIL and day4f.category == "extract_refused"
      and day4f.title == "HME extract refused by validation for the day"
      and "all 11 mapped stores" in (day4f.actual or ""), (day4f.category, day4f.actual))
# The isolated copy is whichever nightly backup was restored: run 637 (12-05)
# exists from the 2026-12-07 backup on, and is then refused like 12-04.
if q("SELECT count(*) FROM hme_ingest_run WHERE business_date='2026-12-05'")[0][0]:
    check("12-05 day (run 637 in this copy): FAIL 'extract refused by validation'",
          day5.state == FAIL and day5.category == "extract_refused", (day5.category, day5.actual))
else:
    check("12-05 day (no run in this copy): FAIL 'No HME ingestion run for the day'",
          day5.state == FAIL and day5.category == "missing_ingestion", (day5.category, day5.actual))
# 2026-12-06..08: the Outliers report change (extractor rc=1, mandatory report
# failed, no facts) -- one day incident each, classified as an ingestion failure.
# Evaluated "as of" 2026-12-10 in a separate incident store, so the incident
# counts asserted below for the 12-06 pass are unaffected.
r_dec10 = monitor_pass(datetime.datetime(2026, 12, 10, 15, 0, tzinfo=UTC), store=Store(":memory:"))
for dd in ("2026-12-06", "2026-12-07", "2026-12-08"):
    if not q("SELECT count(*) FROM hme_ingest_run WHERE business_date=%s", (dd,))[0][0]:
        continue
    dr = [r for r in r_dec10 if r.check == "day_reconciliation" and r.business_date == dd]
    check(f"{dd} day (rc=1, Outliers report refused): one FAIL 'ingestion_failed' day incident",
          len(dr) == 1 and dr[0].state == FAIL and dr[0].category == "ingestion_failed",
          [(r.category, r.actual) for r in dr])
    st = [r for r in r_dec10 if r.check != "day_reconciliation" and r.business_date == dd
          and r.state == FAIL]
    check(f"{dd}: no per-store incidents (every store covered by the day incident)", not st,
          [(r.check, r.store_id) for r in st][:5])
d9 = [r for r in r_dec10 if r.check == "day_reconciliation" and r.business_date == "2026-12-09"]
if not q("SELECT count(*) FROM hme_ingest_run WHERE business_date='2026-12-09'")[0][0]:
    check("2026-12-09 (attempt 3 hung; no run row): one FAIL 'missing_ingestion' day incident",
          len(d9) == 1 and d9[0].state == FAIL and d9[0].category == "missing_ingestion",
          [(r.category, r.actual) for r in d9])
cat, title, actual = mon_hme._day_failure([{"warnings": [
    "extractor rc=1; no facts file produced [EXTRACT_ERROR: MANDATORY REPORT FAILED: "
    "outliers-client: ambiguous structure: both old and new naming present]"]}], [])
check("new-style rc=1 run: the day incident names the extractor's failed rule",
      cat == "ingestion_failed" and "MANDATORY REPORT FAILED: outliers-client" in actual, actual)
check("failure_rule() extracts the extractor's own refusal line",
      R.failure_rule("login: ok\n  [extract] MANDATORY REPORT FAILED: outliers-client: ambiguous "
                     "structure\nTraceback ...\nhme.guard.TenantScopeError: 1 mandatory report(s)")
      == "MANDATORY REPORT FAILED: outliers-client: ambiguous structure")
cat, title, actual = mon_hme._day_failure(
    [{"warnings": ["extractor rc=3 [NOT_FRESH: not fresh: goal_buckets_no_wrong_range_pattern]"]}], [])
check("new-style failed run: the incident names the exact failed rule",
      cat == "extract_refused" and "goal_buckets_no_wrong_range_pattern" in actual, actual)
cat, title, _ = mon_hme._day_failure([{"warnings": ["extractor rc=6 [LOGIN_REJECTED]"]}],
                                     [{"outcome": "LOGIN_REJECTED", "detail": {}}])
check("a login failure is its own incident category ('automatic retries stopped')",
      cat == "login_rejected" and "automatic retries stopped" in title)
check("12-05 day evidence lists every affected store",
      len(day5.evidence.get("affected_stores") or []) == 11)
check("12-05 stores: PENDING 'covered by the day-level incident' (no store incident raised)",
      len(st5) == 11 and all(r.state == PENDING and r.category == "covered_by_day" for r in st5))
open_hme = [i for i in ST.active_incidents("hme")]
check("only day-level incidents were opened for the two failed days (+ the pre-existing one)",
      sorted((i["check_name"], i["business_date"], i["store_id"]) for i in open_hme)
      == [("day_reconciliation", "2026-12-04", None), ("day_reconciliation", "2026-12-05", None),
          ("store_day_trust", "2026-12-05", 6)], [(i["check_name"], i["business_date"]) for i in open_hme])
check("the pre-existing store incident is NOT closed by PENDING (no premature closure)",
      ST.active_incident("hme:store_day_trust:6:2026-12-05") is not None)

# ---------------------------------------------------------------------------
section("1. normal ingestion: all 11 stores (2026-12-03)")
d3 = replay("2026-12-03/querydata-facts.json")
check("12-03 replay: fresh, nothing quarantined", d3["freshness_ok"] and d3["store_validation"] == [])
r3 = load(d3)
b3 = by_est(r3)
check("12-03: 11 VERIFIED stores SUCCESS, reconciled",
      r3["reconciliation_ok"] and sum(1 for r in b3.values() if r["status"] == "SUCCESS") == 11, L.summarise_results(r3["store_results"]))
check("12-03: trust view 11 VERIFIED", sum(1 for t in trust("2026-12-03").values() if t[0] == "VERIFIED") == 11)

# ---------------------------------------------------------------------------
section("2/4. Shepherd 2026-12-04 via the gap sweep (fake extractor = stored capture)")
goal_hist_before = q("SELECT count(*), md5(string_agg(h::text,'|' ORDER BY effective_from_date)) "
                     "FROM hme_goal_history h WHERE hme_store_number = '115'")
conf_before = q("SELECT count(*) FROM hme_goal_conflict WHERE hme_store_number = '115'")
td = tempfile.mkdtemp(prefix="hmerec-")
ENVF = os.path.join(td, "hme.env")
open(ENVF, "w").write("HME_USERNAME=x\nHME_PASSWORD=y\n")
I.ENV_FILE = ENVF


def fake_extractor(docs):
    paths = {}
    for d, doc in docs.items():
        p = os.path.join(td, f"{d}-{len(paths)}.json")
        json.dump(doc, open(p, "w"))
        paths[d] = p
    calls = []

    def fn(date, env, fh):
        calls.append(date)
        I.LAST_EXTRACTOR_OUTPUT["stdout"] = "login: ok (no MFA step)"
        return 0, paths[date]
    fn.calls = calls
    return fn


# The 06:08 Chicago capture (attempt 3): Trend had caught up (PA = Outliers =
# Trend at every store); only Shepherd's goal visual still counted 15 more cars.
d4 = replay("2026-12-04/querydata-facts.dup-060817.json")
check("12-04 replay: fresh (day no longer refused); only Shepherd quarantined, with exact counts",
      d4["freshness_ok"] and [(v["hme_store_number"], v["goal_bucket_cars"], v["pa_total_orders"])
                              for v in d4["store_validation"]] == [("115", 387, 372)], d4["store_validation"])
_re = I.run_extractor
I.run_extractor = fake_extractor({"2026-12-04": d4})
code, summ = G.run([p4], trigger="sweep", env={}, fh=None, pause=0)
calls4 = I.run_extractor.calls
I.run_extractor = _re
b4 = by_est(load(d4, dry_run=True))       # same grading, rolled back: for inspection
t4 = trust("2026-12-04")
check("sweep recovered 12-04 with ONE extraction; exit 4 (a store still PARTIAL: red, not green)",
      calls4 == ["2026-12-04"] and code == G.EXIT_STILL, (calls4, code, summ))
check("12-04: 10 stores VERIFIED, Shepherd PARTIAL (goal unverified) -- one store no longer blocks 11",
      sorted(e for e, t in t4.items() if t[0] == "VERIFIED") == [6, 7, 14, 20, 25, 26, 32, 36, 40, 54]
      and t4.get(SHEPHERD) == ("PARTIAL", "GOAL_UNVERIFIED"), t4)
check("Shepherd result: PARTIAL / GOAL_UNVERIFIED with reason, rule and counts 387 vs 372 (+15)",
      b4[SHEPHERD]["status"] == "PARTIAL" and b4[SHEPHERD]["reason_code"] == "GOAL_UNVERIFIED"
      and b4[SHEPHERD]["detail"]["unverified_datasets"][0]["goal_bucket_cars"] == 387
      and b4[SHEPHERD]["detail"]["unverified_datasets"][0]["pa_total_orders"] == 372
      and b4[SHEPHERD]["detail"]["unverified_datasets"][0]["difference"] == 15
      and b4[SHEPHERD]["detail"]["metrics_checks_passed"] is True, b4[SHEPHERD])
check("Shepherd's Performance Analysis figures are PRESERVED (372 orders stored)",
      q("SELECT total_orders FROM hme_store_daily WHERE hme_store_number='115' "
        "AND business_date='2026-12-04'") == [(372,)])
check("the questionable goal observation never touched Shepherd's goal history or conflicts",
      q("SELECT count(*), md5(string_agg(h::text,'|' ORDER BY effective_from_date)) "
        "FROM hme_goal_history h WHERE hme_store_number = '115'") == goal_hist_before
      and q("SELECT count(*) FROM hme_goal_conflict WHERE hme_store_number = '115'") == conf_before)
run4 = q("SELECT status, reconciliation_ok, store_scope FROM hme_ingest_run WHERE business_date='2026-12-04' "
         "ORDER BY run_id DESC LIMIT 1")[0]
check("12-04 network run: status 'partial' (never a misleading 'succeeded'), reconciled",
      run4 == ("partial", True, None), run4)
att4 = q("SELECT trigger, outcome, run_id IS NOT NULL, login_failed FROM hme_extract_attempt "
         "WHERE business_date='2026-12-04'")
check("the sweep attempt is audited (trigger sweep, LOADED, run id)",
      att4 == [("sweep", "LOADED", True, False)], att4)

# ---------------------------------------------------------------------------
section("3/10/11. Shepherd 2026-12-05: partially settled, then corrected later")
# Every stored 12-05 capture is from 05:37-06:09 Chicago, while Trend still
# lagged PA at 7 stores (the usual morning settling the 10:15 retry exists for).
d5a = replay("2026-12-05/querydata-facts.json")
r5a = load(d5a)
b5a = by_est(r5a)
lag = sorted(e for e, r in b5a.items() if r["reason_code"] == "RECONCILIATION_MISMATCH")
check("12-05 05:37 capture (partially settled): the 7 Trend-lagging stores PARTIAL / RECONCILIATION_MISMATCH, 4 SUCCESS",
      lag == [7, 15, 20, 25, 32, 36, 40]
      and sum(1 for r in b5a.values() if r["status"] == "SUCCESS") == 4, L.summarise_results(r5a["store_results"]))
check("a settling failure outranks the goal flag, which is still recorded (Ella +2, Shepherd +43)",
      [v["difference"] for v in b5a[ELLA]["detail"]["unverified_datasets"]] == [2]
      and [v["difference"] for v in b5a[SHEPHERD]["detail"]["unverified_datasets"]] == [43])
check("exit 2 (unreconciled: the delayed retry owns the verdict) -- never 0",
      I.classify_store_results(r5a) == I.EXIT_RECONCILIATION_FAILED)
# Corrected data arriving later: the 06:09 capture with Trend caught up to PA
# (SYNTHETIC settle: Trend total_cars := PA total_orders, the documented catch-up).
d5c = replay("2026-12-05/querydata-facts.dup-060924.json")
pa5 = {r["hme_store_number"]: r["total_orders"] for r in d5c["facts"]["store_daily"]}
for r in d5c["facts"]["trend_store_daily"]:
    r["total_cars"] = pa5.get(r["hme_store_number"], r["total_cars"])
r5c = load(d5c)
b5c = by_est(r5c)
t5 = trust("2026-12-05")
check("settled capture: 10 stores VERIFIED incl. Ella (109 goal now 361 = PA 361), Shepherd PARTIAL",
      b5c[ELLA]["status"] == "SUCCESS" and t5[ELLA][0] == "VERIFIED"
      and sum(1 for t in t5.values() if t[0] == "VERIFIED") == 10
      and t5[SHEPHERD] == ("PARTIAL", "GOAL_UNVERIFIED"), t5)
check("Shepherd's PARTIAL figures follow the later capture (316 -> 344 orders)",
      q("SELECT total_orders FROM hme_store_daily WHERE hme_store_number='115' "
        "AND business_date='2026-12-05'") == [(344,)])

section("12. previously VERIFIED data stays protected")
ella_before = q("SELECT total_orders, run_id FROM hme_store_daily WHERE hme_store_number='109' "
                "AND business_date='2026-12-05'")
r5x = load(d5a)                                  # the EARLIER capture arrives again
b5x = by_est(r5x)
kept = sorted(e for e, r in b5x.items() if r["reason_code"] == "VERIFIED_KEPT")
check("re-load of the older, unsettled capture: the 6 VERIFIED lagging stores are KEPT (SKIPPED / VERIFIED_KEPT)",
      kept == [7, 20, 25, 32, 36, 40]
      and b5x[ELLA]["detail"]["this_run_grade"]["reason_code"] == "RECONCILIATION_MISMATCH", kept)
check("Ella's VERIFIED figures and run untouched",
      q("SELECT total_orders, run_id FROM hme_store_daily WHERE hme_store_number='109' "
        "AND business_date='2026-12-05'") == ella_before and trust("2026-12-05")[ELLA][0] == "VERIFIED")
check("store status view never reports VERIFIED_KEPT as a store's latest result",
      q("SELECT latest_result_reason FROM v_hme_store_status_llm WHERE establishment_id = 7")[0][0]
      != "VERIFIED_KEPT")
check("warning names the kept stores", any("kept previously VERIFIED" in w
                                           for w in r5x["reconciliation"]["warnings"]))
check("12-05 trust after the stale re-load: still 10 VERIFIED",
      sum(1 for t in trust("2026-12-05").values() if t[0] == "VERIFIED") == 10)

section("13. duplicate retries")
n_before = q("SELECT count(*) FROM hme_store_daily WHERE business_date='2026-12-05'")
ra, rb = load(d5c), load(d5c)
check("same capture loaded twice: no duplicate rows, separate audited runs",
      q("SELECT count(*) FROM hme_store_daily WHERE business_date='2026-12-05'") == n_before
      and ra["run_id"] != rb["run_id"]
      and q("SELECT count(*) FROM (SELECT hme_store_number FROM hme_store_daily "
            "WHERE business_date='2026-12-05' GROUP BY 1 HAVING count(*) > 1) x") == [(0,)])

# ---------------------------------------------------------------------------
section("14/15. recovery plans after loading: store-level, spacing, limits, escalation")
p4b = plan("2026-12-04")
check("12-04: Shepherd only, but WAIT -- the sweep attempted the date minutes ago",
      p4b["action"] == R.WAIT and p4b["unverified"] == {"115": "GOAL_UNVERIFIED"}, p4b)
later = datetime.datetime.now(UTC) + datetime.timedelta(hours=21)
p4c = plan("2026-12-04", now=later)
check("12-04 after 21 h: STORES ['115'] (re-extract, load ONLY Shepherd)",
      p4c["action"] == R.STORES and p4c["stores"] == ["115"], p4c)
st = {"mapped": {"115": 15}, "runs": [{"run_id": 1, "status": "partial", "reconciliation_ok": True,
                                         "reconciliation_detail": {"checks": []}, "warnings": [],
                                         "finished_at": None}],
      "trust": {15: ("PARTIAL", "GOAL_UNVERIFIED")}, "results": {},
      "attempts": [{"trigger": "sweep", "outcome": "LOADED", "recoverable": False,
                    "finished_at": datetime.datetime(2026, 12, d, 18, tzinfo=UTC), "store_scope": ["115"]}
                   for d in (1, 2, 3, 4)]}
pe = R.plan_date("2026-11-30", st, now=datetime.datetime(2026, 12, 6, tzinfo=UTC))
check(f"after {R.MAX_AUTO_ATTEMPTS_PER_DATE} automatic attempts: ESCALATE (stop retrying, needs review)",
      pe["action"] == R.ESCALATE and "exhausted" in pe["reason"], pe)
check("escalation is recorded once: already_escalated() after an ESCALATED row",
      not R.already_escalated(st)
      and R.already_escalated(dict(st, attempts=st["attempts"] + [
          {"trigger": "sweep", "outcome": "ESCALATED", "recoverable": False,
           "finished_at": datetime.datetime(2026, 12, 5, tzinfo=UTC), "store_scope": None}])))
st_day = dict(st, runs=[dict(st["runs"][0], reconciliation_ok=False, reconciliation_detail={
    "checks": [{"check": "store_rows_sum_vs_source_total", "ok": False}]})],
    trust={15: ("UNVERIFIED", "RECONCILIATION_MISMATCH")}, attempts=[])
check("a day-level (network total) failure is never repaired store-scoped: NETWORK",
      R.plan_date("2026-11-30", st_day)["action"] == R.NETWORK)
st_man = dict(st, trust={}, results={15: ("SKIPPED", "UNMAPPED")}, attempts=[])
check("a non-recoverable store reason is MANUAL", R.plan_date("2026-11-30", st_man)["action"] == R.MANUAL)
st_login = {"mapped": {"115": 15}, "runs": [{"run_id": 2, "status": "failed", "reconciliation_ok": None,
                                             "reconciliation_detail": None, "warnings": ["extractor rc=6"],
                                             "finished_at": None}],
            "trust": {}, "results": {}, "attempts": []}
pl = R.plan_date("2026-11-30", st_login)
check("a day lost to a login failure is planned ONLY behind the login guard",
      pl["action"] == R.NETWORK and "login guard" in pl["reason"], pl)
st_rej = dict(st_login, runs=[dict(st_login["runs"][0], warnings=["x"])],
              attempts=[{"trigger": "daily", "outcome": "LOGIN_REJECTED", "recoverable": False,
                         "finished_at": datetime.datetime(2026, 11, 30, 12, tzinfo=UTC), "store_scope": None}])
check("...also when the audit says LOGIN_REJECTED", "login guard" in R.plan_date("2026-11-30", st_rej)["reason"])

recs, calls = [], []


def fake_ingest(code):
    def fn(d, **kw):
        calls.append((d, kw.get("only_stores"), kw.get("max_attempts"), kw.get("trigger")))
        return code, None, "x"
    return fn


plans = [{"date": "2026-11-28", "action": R.NETWORK, "stores": [], "reason": "a"},
         {"date": "2026-11-29", "action": R.STORES, "stores": ["115"], "reason": "b"},
         {"date": "2026-11-30", "action": R.ESCALATE, "stores": ["115"], "reason": "c"},
         {"date": "2026-12-01", "action": R.NETWORK, "stores": [], "reason": "d"}]
code, summ = G.run(plans, trigger="sweep", env={}, fh=None, ingest_fn=fake_ingest(0), pause=0,
                   max_dates=2, record=lambda **kw: recs.append(kw))
check("per-run limit: 2 extractions, the 3rd recoverable date DEFERRED",
      [c[0] for c in calls] == ["2026-11-28", "2026-11-29"]
      and [s[1] for s in summ if s[0] == "2026-12-01"] == ["DEFERRED"], summ)
check("each recovery is ONE attempt; STORES passes only the listed stores",
      calls[1] == ("2026-11-29", ["115"], 1, "sweep") and calls[0][1] is None and calls[0][2] == 1)
check("ESCALATE is recorded (once) and never extracted",
      [r["business_date"] for r in recs] == ["2026-11-30"] and "2026-11-30" not in [c[0] for c in calls])
calls.clear()
code, _ = G.run([{"date": "2026-11-28", "action": R.NETWORK, "stores": [], "reason": "a"},
                 {"date": "2026-11-29", "action": R.NETWORK, "stores": [], "reason": "b"}],
                trigger="sweep", env={}, fh=None, pause=0,
                ingest_fn=lambda d, **kw: (calls.append(d), (1, None, "LOGIN GUARD: x"))[1])
check("a login failure stops the sweep: no further date is attempted",
      calls == ["2026-11-28"] and code == G.EXIT_HARD)

# ---------------------------------------------------------------------------
section("20b. monitoring after recovery: precise store incidents, verified resolution")
r2 = monitor_pass()
day4 = [r for r in r2 if r.check == "day_reconciliation" and r.business_date == "2026-12-04"][0]
sh4 = [r for r in r2 if r.check == "store_day_trust" and r.business_date == "2026-12-04"
       and r.store_id == SHEPHERD][0]
check("12-04 day: OK (network reconciled) -> its day incident auto-resolves",
      day4.state == OK and ST.active_incident("hme:day_reconciliation:-:2026-12-04") is None)
check("Shepherd 12-04: FAIL 'HME goal counts do not match Performance Analysis' with the counts",
      sh4.state == FAIL and sh4.category == "goal_unverified"
      and sh4.title.startswith("HME goal counts do not match Performance Analysis")
      and sh4.actual == "goal buckets 387 cars vs Performance Analysis 372 orders (+15)", (sh4.title, sh4.actual))
check("Shepherd evidence: rule, data state and retry status (last attempt by the sweep)",
      "goal buckets A..E" in sh4.evidence.get("validation_rule", "")
      and (sh4.evidence.get("recovery") or {}).get("last_attempt_trigger") == "sweep",
      sh4.evidence)
others4 = [r for r in r2 if r.check == "store_day_trust" and r.business_date == "2026-12-04"
           and r.store_id != SHEPHERD]
check("the other 10 stores on 12-04: OK (no incident)", len(others4) == 10 and all(r.state == OK for r in others4))
check("the pre-existing 12-05 Katy incident resolves only now that Katy is VERIFIED",
      ST.active_incident("hme:store_day_trust:6:2026-12-05") is None
      and trust("2026-12-05")[6][0] == "VERIFIED")
open_now = sorted((i["check_name"], i["business_date"], i["store_id"]) for i in ST.active_incidents("hme"))
check("open HME incidents are exactly Shepherd 12-04 and 12-05",
      open_now == [("store_day_trust", "2026-12-04", SHEPHERD), ("store_day_trust", "2026-12-05", SHEPHERD)],
      open_now)

# ---------------------------------------------------------------------------
section("5/6/7/17. protections that must not weaken")
for rel, why in (("2026-11-23/querydata-facts.dup-102300.json", "11/11 stores, >=178x"),
                 ("2026-11-26/querydata-facts.json", "PA wide range, <=0.005x")):
    dw = replay(rel)
    try:
        load(dw)
        check(f"wrong-range capture {rel[:10]} ({why}) refused by the loader", False)
    except L.LoadAborted as e:
        check(f"wrong-range capture {rel[:10]} ({why}): extractor marks it not fresh, loader refuses",
              not dw["freshness_ok"] and "not fresh" in str(e) and dw["store_validation"] == [])


def expect_abort(name, doc, *needles):
    n = q("SELECT count(*) FROM hme_ingest_run")
    try:
        load(doc)
        check(name, False, "loaded")
    except L.LoadAborted as e:
        check(name, any(x in str(e) for x in needles)
              and q("SELECT count(*) FROM hme_ingest_run") == n, str(e))


bad = copy.deepcopy(d4)
bad["quarantined_facts"]["goal_observations"][0]["hme_store_number"] = "9999999"
bad["store_validation"][0]["hme_store_number"] = "9999999"
expect_abort("6. a foreign store in QUARANTINED rows is still a tenant failure (nothing written)",
             bad, "not in hme_store_mapping")
bad = copy.deepcopy(d4)
bad["facts"]["store_daily"].append(dict(bad["facts"]["store_daily"][0], hme_store_number="8888888"))
expect_abort("6. a foreign store in facts: tenant failure", bad, "not in hme_store_mapping")
bad = copy.deepcopy(d4)
bad["store_validation"] = []
expect_abort("17. quarantined row without its validation record: refused", bad, "store_validation names")
bad = copy.deepcopy(d4)
bad["facts"]["goal_observations"].append(bad["quarantined_facts"]["goal_observations"][0])
expect_abort("17. a store both quarantined and present in goals: refused", bad, "both quarantined")
bad = copy.deepcopy(d4)
bad["store_validation"][0]["dataset"] = "store_daily"
expect_abort("17. unsupported validation dataset: refused", bad, "unsupported store_validation")
bad = copy.deepcopy(d4)
bad["facts"]["store_daily"] = [r for r in bad["facts"]["store_daily"] if r["hme_store_number"] != "115"]
bad["facts"]["outliers_daily"] = [r for r in bad["facts"]["outliers_daily"] if r["hme_store_number"] != "115"]
bad["facts"]["trend_store_daily"] = [r for r in bad["facts"]["trend_store_daily"] if r["hme_store_number"] != "115"]
expect_abort("17. quarantined store without a PA row: refused", bad, "no Performance",
             "VERIFIED store(s) absent")
bad = copy.deepcopy(d4)
bad["tenant_scope_ok"] = False
expect_abort("6. tenant_scope_ok false: refused", bad, "tenant_scope_ok")
emp = copy.deepcopy(d4)
for k in emp["facts"]:
    emp["facts"][k] = []
emp["quarantined_facts"] = {"goal_observations": []}
emp["store_validation"] = []
emp["completeness"] = dict(emp.get("completeness") or {}, missing_verified_detail=[
    {"hme_store_number": n, "hme_store_name": "x", "reason": "NO_DATA"}
    for n in ("108", "109", "00111", "115", "16", "1158614", "15", "26", "1163022", "1", "1171670")])
expect_abort("7. empty HME report: no VERIFIED store -> account-wide failure, never a partial day",
             emp, "no VERIFIED store present")

# ---------------------------------------------------------------------------
section("8/9. failed authentication and lockout protection")
cls = R.classify_extractor_result
check("rc 6 -> LOGIN_REJECTED, not recoverable, counts as a failed login",
      cls(6, "LOGIN FAILED")[:3] == ("LOGIN_REJECTED", False, True))
check("rc 7 -> LOGIN_UNAVAILABLE, recoverable, no login consumed", cls(7, "")[:3] == ("LOGIN_UNAVAILABLE", True, False))
check("rc 3 -> NOT_FRESH, recoverable, names the failed flags",
      cls(3, "login: ok", {"freshness_detail": {"a": True, "goal_buckets_no_wrong_range_pattern": False, "ok": False}})
      == ("NOT_FRESH", True, False, {"login_ok": True,
                                     "failed_freshness_flags": ["goal_buckets_no_wrong_range_pattern"]}))
check("old extractor post-submit login timeout (rc 1, wait_for_url) -> LOGIN_REJECTED",
      cls(1, "Traceback ... page.wait_for_url(\"**/welcome\")")[0] == "LOGIN_REJECTED")
check("rc 1 after a successful login -> EXTRACT_ERROR, not a login failure",
      cls(1, "login: ok (no MFA step)\nTenantScopeError")[:3] == ("EXTRACT_ERROR", False, False))
q("DELETE FROM hme_extract_attempt WHERE business_date = '2026-07-01'")
ext_calls = []
_re = I.run_extractor


def rejecting(date, env, fh):
    ext_calls.append(date)
    I.LAST_EXTRACTOR_OUTPUT["stdout"] = "LOGIN FAILED: LoginRejected: HME rejected the login"
    return 6, None


I.run_extractor = rejecting
try:
    code, res, why = I.ingest_date("2026-07-01", env={}, fh=None, max_attempts=3, backoff=[0, 0, 0])
finally:
    I.run_extractor = _re
check("a rejected login is submitted ONCE per run (no 3x backoff loop)",
      ext_calls == ["2026-07-01"] and code == I.EXIT_HARD_FAILURE, (ext_calls, code, why))
check("the attempt is audited as LOGIN_REJECTED / login_failed",
      q("SELECT outcome, login_failed, trigger FROM hme_extract_attempt WHERE business_date='2026-07-01'")
      == [("LOGIN_REJECTED", True, "daily")])
c = conn_rw()
os.utime(ENVF, (time.time() - 3600, time.time() - 3600))
for trig in ("daily", "retry", "sweep"):
    ok, why = R.login_guard(c, trigger=trig, env_file=ENVF)
    check(f"after a rejection, the login guard blocks the {trig} job", not ok and "rejected" in why, why)
ext_calls.clear()
I.run_extractor = rejecting
try:
    code, _, why = I.ingest_date("2026-07-01", env={}, fh=None, max_attempts=3, backoff=[0, 0, 0])
finally:
    I.run_extractor = _re
check("the next scheduled run does not even try to log in (guard skip recorded)",
      ext_calls == [] and "LOGIN GUARD" in why
      and q("SELECT count(*) FROM hme_extract_attempt WHERE outcome='SKIPPED_LOGIN_GUARD'") == [(1,)], why)
os.utime(ENVF, None)                       # credentials updated after the rejection
ok, why = R.login_guard(c, trigger="sweep", env_file=ENVF)
check("updating the credentials file re-enables automatic logins", ok, why)
q("INSERT INTO hme_extract_attempt (business_date, trigger, started_at, outcome, recoverable, "
  "login_failed) VALUES ('2026-07-02','sweep',now(),'EXTRACT_ERROR',false,true)")
ok, why = R.login_guard(c, trigger="sweep", env_file=ENVF)
check(f"{R.MAX_FAILED_LOGINS_24H} failed logins in 24 h block every job (far below HME's 5)",
      not ok and "24 h" in why, why)
q("DELETE FROM hme_extract_attempt WHERE business_date IN ('2026-07-01','2026-07-02')")
ok, _ = R.login_guard(c, trigger="sweep", env_file=ENVF)
check("guard open again once the failures are gone", ok)
c.close()

section("8b. extractor timeout (2026-12-09 attempt 3 hung 30 min, no run row was written)")
check("timeout after a confirmed login -> EXTRACT_ERROR, recoverable, not a login failure",
      cls(R.RC_EXTRACTOR_TIMEOUT, "login: ok (no MFA step)")[:3] == ("EXTRACT_ERROR", True, False)
      and cls(R.RC_EXTRACTOR_TIMEOUT, "login: ok")[3].get("timed_out") is True)
check("timeout with no confirmed login -> counted against the login guard, not recoverable",
      cls(R.RC_EXTRACTOR_TIMEOUT, "")[:3] == ("EXTRACT_ERROR", False, True))
check("a failed run recorded for a post-login timeout is recoverable from its warning text",
      R._failure_class_from_run({"warnings": ["extractor rc=124 (timed out after 1800s, login ok); "
                                              "no facts file produced [EXTRACT_ERROR]"]})[0] is True)
check("... and one without a confirmed login is treated as a LOGIN failure: retried only "
      "through the login guard",
      R._failure_class_from_run({"warnings": ["extractor rc=124 (timed out after 1800s, login not "
                                              "confirmed); no facts file produced [EXTRACT_ERROR]"]})
      == (True, R.LOGIN_BEHIND_GUARD))
import subprocess as _sp  # noqa: E402
_run = _sp.run


def _hang(cmd, **kw):
    raise _sp.TimeoutExpired(cmd, kw.get("timeout"), output=b"login: ok (no MFA step)\n", stderr=b"")


_sp.run = _hang
try:
    rc_t, path_t = I.run_extractor("2026-12-09", {}, None)
finally:
    _sp.run = _run
check("run_extractor survives TimeoutExpired: returns the timeout code, no facts, keeps partial output",
      rc_t == R.RC_EXTRACTOR_TIMEOUT and path_t is None
      and "login: ok" in I.LAST_EXTRACTOR_OUTPUT["stdout"], (rc_t, path_t))
q("DELETE FROM hme_extract_attempt WHERE business_date = '2026-07-03'")
q("DELETE FROM hme_ingest_run WHERE business_date = '2026-07-03'")
ext_calls.clear()


def _timing_out(date, env, fh):
    ext_calls.append(date)
    I.LAST_EXTRACTOR_OUTPUT["stdout"] = "login: ok (no MFA step)"
    return R.RC_EXTRACTOR_TIMEOUT, None


I.run_extractor = _timing_out
try:
    code, _, why = I.ingest_date("2026-07-03", env={}, fh=None, max_attempts=2, backoff=[0, 0])
finally:
    I.run_extractor = _re
runs_t = q("SELECT status, warnings FROM hme_ingest_run WHERE business_date='2026-07-03'")
check("an all-timeout day ends with a RECORDED failed run (not a crash with no row)",
      code == I.EXIT_HARD_FAILURE and len(runs_t) == 1 and runs_t[0][0] == "failed"
      and "timed out" in " ".join(runs_t[0][1]), (code, runs_t, why))
check("post-login timeouts are retried by the backoff loop and audited each time",
      ext_calls == ["2026-07-03", "2026-07-03"]
      and q("SELECT count(*), bool_and(recoverable), bool_or(login_failed) FROM hme_extract_attempt "
            "WHERE business_date='2026-07-03'") == [(2, True, False)])
q("DELETE FROM hme_extract_attempt WHERE business_date = '2026-07-03'")
q("DELETE FROM hme_ingest_run WHERE business_date = '2026-07-03'")

# ---------------------------------------------------------------------------
section("16. concurrency: one HME job at a time")
lk = I.acquire_lock(None)
check("first job takes the shared lock", lk is not None)
check("a second HME job cannot (daily / retry / sweep share it)", I.acquire_lock(None) is None)
_argv = sys.argv
sys.argv = ["hme_gap_sweep.py", "--today", "2026-12-07"]
try:
    check("the gap sweep exits 75 while another HME job holds the lock", G.main() == G.EXIT_NOOP)
finally:
    sys.argv = _argv
import fcntl  # noqa: E402
fcntl.flock(lk, fcntl.LOCK_UN)
lk.close()
sys.argv = ["hme_gap_sweep.py", "--today", "2026-12-07", "--plan"]
try:
    check("--plan is read-only: no lock, no login, no attempt rows",
          G.main() == G.EXIT_OK and q("SELECT count(*) FROM hme_extract_attempt WHERE trigger='sweep'") == [(1,)])
finally:
    sys.argv = _argv

src_sw = open("hme_gap_sweep.py").read()
check("the sweep leaves YESTERDAY to the 05:30 ingest and 10:15 retry until 11:00 Chicago",
      G.YESTERDAY_OWNED_UNTIL == datetime.time(11, 0)
      and "dates = dates[:-1]" in src_sw and src_sw.index("YESTERDAY_OWNED_UNTIL:") < src_sw.index("acquire_lock"))
check("the gap sweep timer is NOT enabled by this change (unit files only, Persistent=false)",
      "Persistent=false" in open("systemd/hme-gap-sweep.timer").read()
      and "SuccessExitStatus=0 75" in open("systemd/hme-gap-sweep.service").read())

section("retry 1.2.0: recovers store-level gaps of yesterday (check-only)")
c = conn_rw()
rp = RT.recovery_plan(c, "2026-12-05")
c.close()
check("12-05 after loading: the retry's recovery plan is STORES ['115'] (Shepherd only)",
      rp["action"] in (R.STORES, R.WAIT) and rp["unverified"] == {"115": "GOAL_UNVERIFIED"}, rp)
check("assess_retry_eligibility itself is unchanged: a failed day is still not a reconciliation retry",
      RT.assess_retry_eligibility({"status": "failed"})[0] is False)
check("staged activation: the retry's recovery path is OFF by default (HME_RETRY_RECOVERY)",
      RT.RETRY_RECOVERY is False and "HME_RETRY_RECOVERY" in open("hme_reconciliation_retry.py").read())
_re = I.run_extractor
I.run_extractor = lambda *a, **k: (_ for _ in ()).throw(AssertionError("extractor must not run"))
sys.argv = ["hme_reconciliation_retry.py", "--date", "2026-12-04"]
try:
    rc = RT.main()
    check("with the flag off, the retry only logs its recovery plan: exit 75, no extraction",
          rc == RT.EXIT_NOOP, rc)
finally:
    I.run_extractor, sys.argv = _re, _argv

# ---------------------------------------------------------------------------
section("18/19. reporting and AI Chat: PARTIAL / UNVERIFIED are never final")
cur = conn_rw().cursor(cursor_factory=psycopg2.extras.RealDictCursor)
tr = C._hme_store_day_trust(cur, {"start": "2026-12-04", "end": "2026-12-06", "est": None})
check("chat trust lookup: 22 store-days, 20 VERIFIED, Shepherd x2 not",
      tr["store_days"] == 22 and tr["verified_store_days"] == 20
      and sorted((u["establishment_id"], u["trust_status"]) for u in tr["unverified_store_days"])
      == [(SHEPHERD, "PARTIAL"), (SHEPHERD, "PARTIAL")], tr)
fails, warns = C._hme_store_trust_gate({"store_day_trust": tr, "scope_establishment_id": None}, [])
check("network scope: warns that Shepherd's goal counts differ and those days are excluded",
      not fails and warns and "GOAL_UNVERIFIED" in warns[0] and "goal report" in warns[0]
      and "provisional, not final" in warns[0], warns)
fails, warns = C._hme_store_trust_gate({"store_day_trust": tr, "scope_establishment_id": SHEPHERD}, [])
check("Shepherd-only scope: FAIL -- never presented as verified", fails and "must not be presented as verified" in fails[0])
sql = ("SELECT establishment_id FROM v_hme_store_daily_llm "
       "WHERE business_date BETWEEN '2026-12-04' AND '2026-12-05'")
cur.execute(hme_trust_sql.confine_to_verified(sql))
served = [r["establishment_id"] for r in cur.fetchall()]
check("the server-side rewrite serves 20 store-days and NEVER Shepherd's PARTIAL rows",
      len(served) == 20 and SHEPHERD not in served, served)
cur.connection.close()
check("guidance text documents PARTIAL and GOAL_UNVERIFIED",
      "PARTIAL = figures loaded but this store's HME goal counts" in open("chat_sql.py").read())

# ---------------------------------------------------------------------------
section("21. rollback, and an OLD loader fed by the NEW downloader")
rb = open("migrations/73_hme_store_level_validation_rollback.sql").read()
c = conn_rw()
c.cursor().execute(rb)
c.commit()
c.close()
check("rollback: no GOAL_UNVERIFIED / VERIFIED_KEPT result remains; rows kept, relabelled",
      q("SELECT count(*) FROM hme_store_ingest_result WHERE reason_code IN ('GOAL_UNVERIFIED','VERIFIED_KEPT')") == [(0,)]
      and q("SELECT count(*) FROM hme_store_ingest_result WHERE detail ? 'rolled_back_from'")[0][0] > 0)
t4r = trust("2026-12-04")
check("rollback: trust view binary again -- Shepherd UNVERIFIED (still never served), others VERIFIED",
      t4r[SHEPHERD][0] == "UNVERIFIED" and sum(1 for t in t4r.values() if t[0] == "VERIFIED") == 10, t4r)
check("rollback: views identical in shape (status view old definition restored)",
      q(STATUS_HASH) != [] and q("SELECT count(*) FROM v_hme_store_status_llm")
      == q("SELECT count(*) FROM v_hme_store_status_llm", db="hme_tmpl_test"))
BASE = os.environ.get("HME_BASE_TREE", "/var/tmp/hmerec-base")
if os.path.exists(os.path.join(BASE, "hme_load.py")):
    spec = importlib.util.spec_from_file_location("hme_load_base", os.path.join(BASE, "hme_load.py"))
    LB = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(LB)
    c = conn_rw()
    rold = LB.load(copy.deepcopy(d4), c, allow_partial_stores=True)
    c.close()
    bo = {r["revel_establishment_id"]: r for r in rold["store_results"]}
    check(f"OLD loader ({LB.LOADER_VERSION}) + NEW extract: Shepherd PARTIAL / FACT_SET_MISSING, never SUCCESS",
          (bo[SHEPHERD]["status"], bo[SHEPHERD]["reason_code"]) == ("PARTIAL", "FACT_SET_MISSING")
          and sum(1 for r in bo.values() if r["status"] == "SUCCESS") == 10, bo[SHEPHERD])
    check("...and the quarantined goal never reached goal history",
          q("SELECT count(*), md5(string_agg(h::text,'|' ORDER BY effective_from_date)) "
            "FROM hme_goal_history h WHERE hme_store_number = '115'") == goal_hist_before)
else:
    check(f"base tree for the old-loader check present at {BASE}", False)
c = conn_rw()
c.cursor().execute(open("migrations/73_hme_store_level_validation.sql").read())
c.commit()
c.close()
check("migration 73 re-applies cleanly after a rollback (idempotent)",
      q("SELECT count(*) FROM hme_extract_attempt") [0][0] >= 0)

failed = [n for n, ok in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} passed" + (f"; FAILED: {failed}" if failed else ""))
sys.exit(1 if failed else 0)
