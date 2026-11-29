#!/usr/bin/env python3
"""PR #52 Revel status axes: technical sync, completeness, financial, business.

Pure tests (no database, no network). The incident fixture mirrors the
production Revel/HME incidents open on 2026-11-29 (synthetic ids, no business
figures): Nederland open ticket + Thanksgiving no-data, Pasadena HME no-data +
payment timing, Downtown Houston no-data, Missouri City and Shepherd payment
timing, Cypress and Katy payment timing.

Numbered cases follow the brief (1-16, 18-20); 17 (responsive UI) is in
tests/test_monitoring_dashboard_frontend.py and 18 also in
tests/test_monitoring_revel_completeness_db.py (real grants).
Run: venv/bin/python tests/test_monitoring_revel_axes.py
"""
import copy
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
os.chdir(ROOT)
from monitoring import axes as A  # noqa: E402
from monitoring import config as mcfg  # noqa: E402
from monitoring.checks import revel as R  # noqa: E402
from monitoring.checks import registry  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok)))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if not ok and detail != "" else ""))


NOW = datetime(2026, 11, 29, 18, 30, tzinfo=timezone.utc)
CFG = mcfg.DEFAULTS
STORES = {6: "LCF Katy", 7: "LCF Ella", 14: "LCF Beaumont", 15: "LCF Shepherd", 20: "LCF Pasadena",
          25: "LCF Mission Bend", 26: "LCF Nederland", 32: "LCF Airtex", 36: "LCF Missouri City",
          40: "LCF Rosenberg", 48: "LCF Downtown Houston", 54: "LCF Cypress"}
iso = lambda d: d.isoformat()  # noqa: E731


def sync_ok(hours=0.5, status="success"):
    t = iso(NOW - timedelta(hours=hours))
    return {r: {"status": status, "last_success_at": t, "window_end": t, "last_attempt_at": t}
            for r in ("orders_v2", "payments_v2")}


def comp(status="VERIFIED", hours=0.5, **kw):
    t = iso(NOW - timedelta(hours=hours))
    return {"status": status, "reason": kw.pop("reason", None), "raw_status": kw.pop("raw", status),
            "run_id": "20261129T174018Z", "started_at": t, "finished_at": t, "last_verified_at": t,
            "window_start": iso(NOW - timedelta(days=7)), "window_end": t,
            "orders_repaired": kw.pop("orders_repaired", 0), "payments_repaired": kw.pop("payments_repaired", 0),
            "pending_repairs": kw.pop("pending", 0), **kw}


def inc(i, source, check_name, store_id, d, sev, cat, status="OPEN"):
    return {"id": i, "source": source, "check_name": check_name, "store_id": store_id,
            "store_name": STORES.get(store_id), "business_date": d, "severity": sev, "category": cat,
            "status": status}


PROD_INCIDENTS = [
    inc("4BD84D", "hme", "store_day_trust", 20, "2026-11-26", "HIGH", "no_data"),
    inc("DC79D1", "hme", "store_day_trust", 26, "2026-11-26", "HIGH", "no_data"),
    inc("ABBB20", "revel", "sales_reconciliation", 36, "2026-11-22", "WARNING", "payment_timing"),
    inc("3B93B0", "revel", "sales_reconciliation", 6, "2026-11-23", "WARNING", "payment_timing"),
    inc("472550", "revel", "sales_reconciliation", 15, "2026-11-25", "WARNING", "payment_timing"),
    inc("FB0B41", "revel", "sales_reconciliation", 36, "2026-11-25", "WARNING", "payment_timing"),
    inc("660130", "revel", "sales_reconciliation", 26, "2026-11-26", "HIGH", "no_data"),
    inc("41C1E5", "revel", "sales_reconciliation", 48, "2026-11-26", "HIGH", "no_data"),
    inc("363342", "revel", "sales_reconciliation", 15, "2026-11-26", "WARNING", "payment_timing"),
    inc("07F7D8", "revel", "sales_reconciliation", 20, "2026-11-27", "WARNING", "payment_timing"),
    inc("F17F42", "revel", "sales_reconciliation", 26, "2026-11-27", "WARNING", "open_unpaid_tickets"),
    inc("FE7B57", "revel", "sales_reconciliation", 36, "2026-11-27", "WARNING", "payment_timing"),
    inc("F7414C", "revel", "sales_reconciliation", 54, "2026-11-27", "WARNING", "payment_timing"),
    inc("P28PAS", "revel", "sales_reconciliation", 20, "2026-11-28", "WARNING", "payment_timing"),
    inc("P28MOC", "revel", "sales_reconciliation", 36, "2026-11-28", "WARNING", "payment_timing"),
]


def results_ok(stores=STORES, state="OK"):
    out = []
    for est in stores:
        out.append({"source": "revel", "check_name": "sync_freshness", "store_id": est, "business_date": None,
                    "state": state})
        out.append({"source": "revel", "check_name": "sales_reconciliation", "store_id": est,
                    "business_date": "2026-11-28", "state": "OK"})
    return out


def src(sync=None, comp_stores=None, available=True):
    return {"revel": {"detail": {"covered_stores": [{"id": k, "name": v} for k, v in STORES.items()],
                                 "stores_sync": {str(k): (sync or {}).get(k, sync_ok()) for k in STORES}}},
            "revel_completeness": {"detail": {"available": available,
                                              "stores": {str(k): (comp_stores or {}).get(k, comp()) for k in STORES}}}}


CHECKS = [{"check": "revel.freshness", "state": "HEALTHY"}, {"check": "revel.completeness", "state": "HEALTHY"}]


def run(incidents=PROD_INCIDENTS, res=None, ss=None, checks=CHECKS):
    return A.revel_axes(res if res is not None else results_ok(), incidents, ss or src(), checks, NOW, CFG)


print("Production mix (2026-11-29)")
ax = run()
s = ax["stores"]
check("all 12 stores: SYNC HEALTHY (technical axis ignores reconciliation incidents)",
      all(v["technical"] == "HEALTHY" for v in s.values()), {k: v["technical"] for k, v in s.items()})
check("all 12 stores: completeness VERIFIED from sweep evidence",
      all(v["completeness"]["status"] == "VERIFIED" for v in s.values()))
check("Nederland: healthy sync, but 2 open issues (open ticket + holiday no-data), financial NO DATA",
      s[26]["technical"] == "HEALTHY" and s[26]["exceptions"]["total"] == 2 and s[26]["exceptions"]["business"] == 2
      and s[26]["financial"] == "NO_DATA", s[26]["exceptions"])
check("Downtown Houston: no-data incident stays visible (1 business, HIGH)",
      s[48]["exceptions"]["business"] == 1 and s[48]["exceptions"]["worst_severity"] == "HIGH")
check("Missouri City: 4 financial incidents, PAYMENT TIMING REVIEW (never RECONCILED)",
      s[36]["exceptions"]["financial"] == 4 and s[36]["financial"] == "PAYMENT_TIMING_REVIEW")
check("Shepherd: 2 payment-timing incidents remain visible", s[15]["exceptions"]["financial"] == 2)
check("Pasadena: Revel payment timing counted; its HME Thanksgiving no-data is not hidden (business summary)",
      s[20]["exceptions"]["financial"] == 2 and ax["summary"]["business_by_source"]["hme"] == 2)
check("Cypress and Katy keep their existing exceptions",
      s[54]["exceptions"]["financial"] == 1 and s[6]["exceptions"]["financial"] == 1)
check("Ella: VERIFIED and RECONCILED with no exceptions",
      s[7]["completeness"]["status"] == "VERIFIED" and s[7]["financial"] == "RECONCILED"
      and s[7]["exceptions"]["total"] == 0)
sm = ax["summary"]
check("summary: 12/12 sync healthy, 12/12 verified, 10 financial + 5 business exceptions (3 Revel, 2 HME)",
      (sm["sync_healthy"], sm["completeness_verified"], sm["financial_exceptions"], sm["business_exceptions"])
      == (12, 12, 10, 5) and sm["business_by_source"] == {"revel": 3, "hme": 2}, sm)

print("Scenarios")
# 1. API healthy + financial incident open
check("1 API healthy + open financial incident: technical HEALTHY, incident counted",
      s[36]["connectivity"] == "HEALTHY" and s[36]["exceptions"]["total"] == 4)
# 2. API failed + no financial incident
a2 = run([], ss=src(sync={7: sync_ok(status="failed")}))["stores"][7]
check("2 API failed (both resources) + no financial incident: SYNC FAILED, 0 exceptions",
      a2["technical"] == "FAILED" and a2["connectivity"] == "FAILED" and a2["exceptions"]["total"] == 0, a2)
half = sync_ok(); half["payments_v2"]["status"] = "failed"
a2b = run([], ss=src(sync={7: half}))["stores"][7]
check("2b one resource's last attempt failed (still fresh): SYNC DEGRADED", a2b["technical"] == "DEGRADED", a2b)
a2c = run([], ss=src(sync={7: sync_ok(hours=50)}))["stores"][7]
check("2c last success 50 h ago: freshness STALE -> SYNC FAILED (matches the HIGH stale_data incident)",
      a2c["freshness"] == "STALE" and a2c["technical"] == "FAILED", a2c)
# 3/4
check("3 sync healthy + completeness VERIFIED", s[14]["technical"] == "HEALTHY"
      and s[14]["completeness"]["status"] == "VERIFIED")
a4 = run(ss=src(comp_stores={7: comp("PARTIAL", reason="items: HTTP 502")}))["stores"][7]
check("4 sync healthy + completeness PARTIAL (not merged into the technical badge)",
      a4["technical"] == "HEALTHY" and a4["completeness"]["status"] == "PARTIAL", a4["completeness"])
# 5/6/7
a5 = run(ss=src(comp_stores={k: {"status": "NOT_VERIFIED", "reason": "no completeness sweep recorded"}
                             for k in STORES}))
check("5/6 sweep disabled / no sweep record: NOT VERIFIED for every store, 0 verified",
      all(v["completeness"]["status"] == "NOT_VERIFIED" for v in a5["stores"].values())
      and a5["summary"]["completeness_verified"] == 0)
a5b = run(ss=src(available=False))
check("5b evidence unavailable (no view/grant): NOT VERIFIED, summary says unavailable",
      all(v["completeness"]["status"] == "NOT_VERIFIED" for v in a5b["stores"].values())
      and a5b["summary"]["completeness_available"] is False)
a7 = run(ss=src(comp_stores={k: comp(hours=40) for k in STORES}))
check("7 sweep record stale (40 h): NOT VERIFIED, the 11-29 result is not shown as today's",
      all(v["completeness"]["status"] == "NOT_VERIFIED" for v in a7["stores"].values())
      and "stale" in a7["stores"][7]["completeness"]["reason"])
a7b = run(checks=[{"check": "revel.freshness", "state": "HEALTHY"}, {"check": "revel.completeness", "state": "STALE"}])
check("7b completeness check itself stale (monitor not running it): NOT VERIFIED",
      all(v["completeness"]["status"] == "NOT_VERIFIED" for v in a7b["stores"].values()))
# 8
a8 = run(ss=src(comp_stores={40: comp("REPAIRED_VERIFIED", orders_repaired=5, payments_repaired=1)}))["stores"][40]
check("8 repaired records subsequently VERIFIED: REPAIRED_VERIFIED with counts",
      a8["completeness"]["status"] == "REPAIRED_VERIFIED" and a8["completeness"]["orders_repaired"] == 5)
# 9
a9 = run(ss=src(comp_stores={15: comp("RETRY_EXHAUSTED", reason="earlier sweep x: still unverified")}))
check("9 retry exhaustion visible, counted as needing attention",
      a9["stores"][15]["completeness"]["status"] == "RETRY_EXHAUSTED" and a9["summary"]["completeness_attention"] == 1)
# 10
check("10 multiple simultaneous incidents: worst status wins (NO_DATA over OPEN_TICKET), all counted",
      s[26]["financial"] == "NO_DATA" and sorted(s[26]["exceptions"]["incident_ids"]) == ["660130", "F17F42"])
mm = PROD_INCIDENTS + [inc("MM1", "revel", "sales_reconciliation", 26, "2026-11-28", "HIGH", "reconciliation_mismatch")]
check("10b an unexplained mismatch outranks everything: MISMATCH", run(mm)["stores"][26]["financial"] == "MISMATCH")
# 11/12
check("11 unconfirmed holiday closure stays a HIGH business exception (not auto-accepted)",
      s[48]["exceptions"]["worst_severity"] == "HIGH" and s[48]["financial"] == "NO_DATA")
a12 = run([inc("N1", "revel", "sales_reconciliation", 7, "2026-11-28", "HIGH", "no_data")],
          ss=src(sync={7: sync_ok(hours=60)}))["stores"][7]
check("12 genuine no-data ingestion failure: SYNC FAILED (stale) AND the no-data exception, both visible",
      a12["technical"] == "FAILED" and a12["exceptions"]["business"] == 1, a12)
# 13
check("13 HME healthy and Revel financially degraded: HME incidents never counted as Revel financial",
      all(i["source"] == "revel" for i in PROD_INCIDENTS if i["id"] in s[36]["exceptions"]["incident_ids"]))
# 14
r365 = PROD_INCIDENTS + [inc("R1", "r365_financial", "financial_period", None, "2026-11-30", "WARNING", "provisional")]
check("14 R365 (provisional / financial period) never counted as a Revel financial exception",
      run(r365)["summary"]["financial_exceptions"] == 10)
# 16
old = PROD_INCIDENTS + [inc("OLD", "revel", "sales_reconciliation", 15, "2026-11-09", "WARNING", "payment_timing")]
check("16 historical incident dates are kept (11-09 still listed for Shepherd)",
      "2026-11-09" in run(old)["stores"][15]["financial_dates"])
ack = [dict(i, status="ACKNOWLEDGED") if i["id"] == "ABBB20" else i for i in PROD_INCIDENTS]
check("acknowledged (unresolved) incidents still count", run(ack)["stores"][36]["exceptions"]["financial"] == 4)
check("no reconciliation results at all -> financial UNKNOWN (never RECONCILED by default)",
      run([], res=[r for r in results_ok() if r["check_name"] == "sync_freshness"])["stores"][7]["financial"] == "UNKNOWN")
check("pending reconciliation day -> PENDING", run([], res=[dict(r, state="PENDING") if r["check_name"] ==
      "sales_reconciliation" else r for r in results_ok()])["stores"][7]["financial"] == "PENDING")
ax_nosync = A.revel_axes(results_ok(), [], {"revel": {"detail": {"covered_stores": []}}}, CHECKS, NOW, CFG)
check("older monitor data without per-store sync evidence: falls back to the store's sync_freshness verdict",
      ax_nosync["stores"][7]["technical"] == "HEALTHY")
check("monitor's own freshness check stale -> technical UNKNOWN (never HEALTHY without evidence)",
      run(checks=[{"check": "revel.freshness", "state": "STALE"}, {"check": "revel.completeness", "state": "HEALTHY"}])
      ["stores"][7]["technical"] == "UNKNOWN")

print("Sweep-row classification (monitoring/checks/revel.py)")


def row(status, hours=1, **kw):
    t = NOW - timedelta(hours=hours)
    base = dict(sweep_id=kw.pop("sweep_id", 1), run_id=kw.pop("run_id", "r1"), establishment_id=7, window_start=t,
                window_end=t, status=status, started_at=t, finished_at=t, updated_at=t, attempts=0,
                source_orders=10, local_orders=10, source_payments=5, local_payments=5, orders_missing=0,
                orders_stale=0, payments_missing=0, payments_stale=0, orders_repaired=0, payments_repaired=0,
                pending_dependents=0, unresolved_payments=0, local_only_rows=0,
                has_verification_evidence=False)
    base["reason_code"] = VIEW_REASON.get(status, "NOT_VERIFIED")   # exactly what migration 67 derives
    base.update(kw)
    return base


# migration 67's CASE: reason_code comes from the persisted status only
VIEW_REASON = {"VERIFIED": "VERIFIED", "PARTIAL": "REPAIR_NOT_VERIFIED", "REPAIRING": "REPAIR_NOT_VERIFIED",
               "SOURCE_INCOMPLETE": "SOURCE_INCOMPLETE", "NEEDS_REVIEW": "NEEDS_REVIEW",
               "BLOCKED_MASS_DIFFERENCE": "MASS_DIFFERENCE", "RETRY_EXHAUSTED": "RETRY_EXHAUSTED",
               "SKIPPED_PRIMARY_FAILED": "SYNC_SKIPPED", "SKIPPED_LOCKED": "SWEEP_LOCKED",
               "ABANDONED": "SWEEP_INTERRUPTED", "RUNNING": "IN_PROGRESS"}
mig67 = open("migrations/67_monitor_revel_completeness_view.sql").read()
check("migration 67 has no `error` column and derives reason_code from status (same map as this test)",
      "s.error" not in mig67 and "AS reason_code" in mig67
      and all(f"WHEN '{k}'" in mig67 and f"THEN '{v}'" in mig67 for k, v in VIEW_REASON.items()))
check("every reason_code the view can emit has a static explanation in the monitor",
      set(VIEW_REASON.values()) | {"NOT_VERIFIED"} <= R.REASON_CODES)
mx = timedelta(hours=26)
sc = lambda h: R._store_completeness(h, NOW, mx, True, None)  # noqa: E731
check("VERIFIED, nothing repaired -> VERIFIED", sc([row("VERIFIED")])["status"] == "VERIFIED")
check("VERIFIED with repairs and verification evidence -> REPAIRED_VERIFIED",
      sc([row("VERIFIED", orders_repaired=2, has_verification_evidence=True)])["status"] == "REPAIRED_VERIFIED")
check("VERIFIED with repairs but NO verification evidence -> NOT VERIFIED (never claimed)",
      sc([row("VERIFIED", orders_repaired=2)])["status"] == "NOT_VERIFIED")
for st, want in (("PARTIAL", "PARTIAL"), ("NEEDS_REVIEW", "NEEDS_REVIEW"), ("RETRY_EXHAUSTED", "RETRY_EXHAUSTED"),
                 ("SOURCE_INCOMPLETE", "SOURCE_INCOMPLETE"), ("BLOCKED_MASS_DIFFERENCE", "NEEDS_REVIEW"),
                 ("SKIPPED_PRIMARY_FAILED", "NOT_VERIFIED"), ("SKIPPED_LOCKED", "NOT_VERIFIED"),
                 ("ABANDONED", "NOT_VERIFIED")):
    check(f"{st} -> {want}", sc([row(st)])["status"] == want)
check("REPAIRING older than 2 h (process died) -> PARTIAL", sc([row("REPAIRING", hours=3)])["status"] == "PARTIAL")
check("REPAIRING / RUNNING during a live run -> NOT VERIFIED (in progress), no alert flapping",
      sc([row("REPAIRING", hours=0.1)])["status"] == "NOT_VERIFIED" and
      sc([row("RUNNING", hours=0.1)])["reason"] == "Sweep in progress.")
check("no rows -> NOT VERIFIED (no completeness sweep recorded)", sc([])["status"] == "NOT_VERIFIED")
check("latest VERIFIED but 30 h old -> NOT VERIFIED (stale)", sc([row("VERIFIED", hours=30)])["status"] == "NOT_VERIFIED")
check("an old PARTIAL stays PARTIAL (failures never age into 'not verified')",
      sc([row("PARTIAL", hours=60)])["status"] == "PARTIAL")
both = sc([row("VERIFIED", sweep_id=2, run_id="r2"), row("PARTIAL", hours=25, sweep_id=1, run_id="r1")])
check("a newer VERIFIED run does not verify an earlier PARTIAL repair -> PARTIAL, earlier sweep listed",
      both["status"] == "PARTIAL" and both["older_unresolved"][0]["run_id"] == "r1", both)
ex = sc([row("VERIFIED", sweep_id=2), row("RETRY_EXHAUSTED", hours=48, sweep_id=1)])
check("an earlier RETRY_EXHAUSTED inside the lookback stays visible", ex["status"] == "RETRY_EXHAUSTED")
check("unavailable evidence -> NOT VERIFIED with the reason",
      R._store_completeness([], NOW, mx, False, "Completeness evidence unavailable (view or monitor grant missing).")["reason"]
      .startswith("Completeness evidence unavailable"))

print("revel.completeness check (fake database)")


class Ctx:
    def __init__(self, sweeps, fail=None):
        self.cfg, self.now, self.updates, self.sweeps, self.fail = CFG, NOW, {}, sweeps, fail
        self._pg = self

    def pg(self):
        return self

    def rollback(self):
        pass

    def source_status(self, s, ts, d):
        self.updates[s] = (ts, d)


def fake_rows(conn, sql, params=None):
    if "FROM establishments" in sql:
        return [{"id": k, "name": v} for k, v in STORES.items()]
    if "v_monitor_revel_completeness" in sql:
        if conn.fail:
            import psycopg2
            raise conn.fail("relation does not exist")
        return conn.sweeps
    raise AssertionError(sql)


R.rows = fake_rows
c = Ctx([dict(row("VERIFIED"), establishment_id=k) for k in STORES if k != 15] +
        [dict(row("PARTIAL"), establishment_id=15)])
out = {r.store_id: r for r in R.completeness(c)}
check("12 results, one per active store", len(out) == 12)
check("VERIFIED -> OK (resolves an earlier completeness incident)", out[7].state == "OK")
check("PARTIAL -> FAIL WARNING completeness_partial (visible incident, never green)",
      out[15].state == "FAIL" and out[15].severity == "WARNING" and out[15].category == "completeness_partial")
check("source_status records per-store detail for the dashboard", "15" in c.updates["revel_completeness"][1]["stores"])
import psycopg2  # noqa: E402
c2 = Ctx([], fail=psycopg2.errors.UndefinedTable)
out2 = R.completeness(c2)
check("view missing: no crash, every store PENDING (no verdict, no incident), marked unavailable",
      all(r.state == "PENDING" for r in out2) and c2.updates["revel_completeness"][1]["available"] is False)
c3 = Ctx([dict(row("NEEDS_REVIEW", local_only_rows=2), establishment_id=k) for k in STORES])
check("NEEDS_REVIEW -> HIGH incident", all(r.severity == "HIGH" and r.state == "FAIL" for r in R.completeness(c3)))
# Security: even if a row carried raw error text (it cannot: the view has no such column),
# the monitor never reads it -- only the allowlisted reason_code and integer counts.
LEAK = "payment 11433668 order 19498515 psycopg2.errors.UniqueViolation password=FAKE-pw Authorization: Bearer FAKE-tok"
c4 = Ctx([dict(row(st), establishment_id=k, error=LEAK, details=LEAK, unresolved_payments=1)
          for k, st in zip(STORES, ["PARTIAL", "SOURCE_INCOMPLETE", "NEEDS_REVIEW", "RETRY_EXHAUSTED",
                                    "BLOCKED_MASS_DIFFERENCE", "VERIFIED"] * 2)])
out4 = R.completeness(c4)
blob = json.dumps([r.__dict__ for r in out4], default=str) + json.dumps(c4.updates, default=str)
check("raw error/details text in a row never reaches results, incidents or source_status",
      not any(x in blob for x in ("11433668", "19498515", "UniqueViolation", "FAKE-pw", "FAKE-tok")), blob[:200])
check("unknown reason_code -> the generic NOT VERIFIED sentence (no free text)",
      R._reason({"reason_code": "SOMETHING_NEW"}) == R.REASON_TEXT["NOT_VERIFIED"])
check("PARTIAL / SOURCE_INCOMPLETE explanations are useful", "not fully verified" in R._reason(row("PARTIAL"))
      and "could not be proven complete" in R._reason(row("SOURCE_INCOMPLETE")))
check("NEEDS_REVIEW and RETRY_EXHAUSTED stay HIGH, BLOCKED HIGH with its own category",
      {r.store_id: (r.severity, r.category) for r in out4 if r.state == "FAIL"}
      == {6: ("WARNING", "completeness_partial"), 7: ("WARNING", "completeness_source_incomplete"),
          14: ("HIGH", "completeness_needs_review"), 15: ("HIGH", "completeness_retry_exhausted"),
          20: ("HIGH", "completeness_blocked"), 26: ("WARNING", "completeness_partial"),
          32: ("WARNING", "completeness_source_incomplete"), 36: ("HIGH", "completeness_needs_review"),
          40: ("HIGH", "completeness_retry_exhausted"), 48: ("HIGH", "completeness_blocked")},
      {r.store_id: (r.severity, r.category) for r in out4 if r.state == "FAIL"})
check("revel.completeness registered in the data tier, source revel, reads PostgreSQL",
      any(s_.name == "revel.completeness" and s_.tiers == ("data",) and s_.needs_pg and s_.source == "revel"
          for s_ in registry()))

print("Regression: overview legacy fields and incidents unchanged (20, 'old incidents preserved')")
from monitoring.store import Store  # noqa: E402
from monitoring import summary  # noqa: E402
st = Store(":memory:")
db = st.db
for i in PROD_INCIDENTS:
    db.execute("INSERT INTO incidents (id, dedup_key, source, check_name, store_id, store_name, business_date, "
               "severity, status, title, category, fingerprint, first_detected_at, last_checked_at, last_changed_at) "
               "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (i["id"], f"k-{i['id']}", i["source"], i["check_name"], i["store_id"], i["store_name"],
                i["business_date"], i["severity"], "OPEN", "t", i["category"], "f", iso(NOW), iso(NOW), iso(NOW)))
before = [tuple(r) for r in db.execute("SELECT * FROM incidents ORDER BY id")]
ov = summary.overview(st, NOW, CFG)
after = [tuple(r) for r in db.execute("SELECT * FROM incidents ORDER BY id")]
check("building the overview changes no incident row (ids, severities, statuses, evidence)", before == after)
check("every open incident is still listed with its original severity",
      sorted((i["id"], i["severity"]) for i in ov["open_incidents"]) ==
      sorted((i["id"], i["severity"]) for i in PROD_INCIDENTS))
check("legacy Revel source state unchanged (FAILED from the HIGH no-data incidents)",
      next(x for x in ov["sources"] if x["source"] == "revel")["state"] == "FAILED")
check("open_counts unchanged (4 HIGH, 11 WARNING)", ov["open_counts"] == {"HIGH": 4, "WARNING": 11}, ov["open_counts"])
check("revel_axes is an additive key", "revel_axes" in ov and {"sources", "stores", "open_incidents", "freshness",
      "coverage", "checks", "monitor"} <= set(ov))
check("overview JSON-serialisable (API contract)", bool(json.dumps(ov, default=str)))
text = summary.daily_summary_text(st, NOW, None, CFG)
check("daily summary text still reports Revel FAILED and every incident count", "Revel POS: FAILED" in text
      and "Open incidents: 15" in text, text[:300])

print("Trust rules and scope (19, 20)")
BASE = "9a698136289d97ca2de284262ff4b52874a80fea"
changed = set(subprocess.run(["git", "diff", "--name-only", BASE], capture_output=True, text=True).stdout.split())
changed |= set(subprocess.run(["git", "ls-files", "--others", "--exclude-standard"], capture_output=True,
                              text=True).stdout.split())
forbidden = [p for p in changed if p == "chat_sql.py" or p.startswith(("backend/chat", "mcp", "hme_", "r365_"))
             or p in ("backend/api.py", "hme_trust_sql.py", "financial_guard.py", "pipeline.py", "sync_updated.py",
                      "revel_completeness.py")]
check("no AI Chat, MCP, chat_sql, trust-gate, HME/R365 or Revel sync file is changed", not forbidden, forbidden)
base_chat = subprocess.run(["git", "show", f"{BASE}:chat_sql.py"], capture_output=True, text=True).stdout
check("chat_sql (reconciliation + trust rules) byte-identical; ±0.5% tolerance unchanged",
      base_chat == open("chat_sql.py").read() and "RECON_TOLERANCE_PCT = 0.5" in base_chat)
check("existing incident severities config unchanged (payment timing WARNING)",
      CFG["revel"]["payment_timing_severity"] == "WARNING")
src_axes = open("monitoring/axes.py").read()
check("axes module never writes, resolves or creates incidents",
      not any(w in src_axes for w in ("INSERT", "UPDATE ", "DELETE", "resolve(", "acknowledge(", "CheckResult(")))

passed = sum(1 for _, ok in results if ok)
print(f"\n{passed}/{len(results)} passed")
sys.exit(0 if passed == len(results) else 1)
