#!/usr/bin/env python3
"""R365 financial: the expense-row change counter and FINAL-period change alerts.

Run (isolated database ONLY -- refuses unless DB_NAME ends in _test on a non-production
port; it builds its own schema from migrations 49, 54, 56, 58, 60 and never reads .env):

  DB_HOST=<socket dir> DB_PORT=55434 DB_NAME=monitor_test DB_USER=<owner> DB_PASS=... \\
  venv/bin/python tests/test_r365_expense_change_counter.py

Defect (INC-20261130-5BA17B, FY2026 P10): every scheduled refresh of a FINAL period
reported all of its expense rows as "changed" although no figure changed, because
write_period compared two kinds of source metadata as if they were the period's figures:
  * source_updated_at  -- R365's sync time, new on every refresh, stamped on every row;
  * coverage_start / coverage_end / transaction_detail_start -- per-LOCATION data-coverage
    dates that move whenever the location posts anything in any period.
The monitor sums rows_changed into its "source changed a period after its correction
window" check, so P10's 25 rows raised a WARNING with zero financial change.

Fix: both are still WRITTEN (kept current) but no longer COMPARED. Everything that
describes the period's figures (amounts, counts, row kind, status, quality, period dates,
establishment mapping, store name) is still compared exactly (Decimal equality; NULL is
not zero), so a genuine change still raises the alert.

Every record is SYNTHETIC. Writes go only to the isolated database.
"""
import copy
import datetime
import os
import subprocess
import sys
from decimal import Decimal

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import isolated_db  # noqa: E402

isolated_db.require_isolated()
import psycopg2  # noqa: E402

import r365_financial_load as L  # noqa: E402

# write_period / write_history require a deletion-evidence writer (PR #59); tests keep it in memory.
EVIDENCE_SINK = lambda rows: f"test-evidence://{len(rows)}"  # noqa: E731
from monitoring import config as mcfg  # noqa: E402
from monitoring import engine  # noqa: E402
from monitoring.checks import r365  # noqa: E402
from monitoring.model import FAIL, OK  # noqa: E402
from monitoring.store import Store  # noqa: E402

D, UTC = datetime.date, datetime.timezone.utc
results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok)))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {str(detail)[:300]}" if not ok and detail else ""))


def connect():
    return psycopg2.connect(host=os.environ["DB_HOST"], port=os.environ["DB_PORT"],
                            dbname=os.environ["DB_NAME"], user=os.environ["DB_USER"],
                            password=os.environ.get("DB_PASS"))


# ── isolated schema from the repo's own migrations ────────────────────────────
owner = connect()
owner.autocommit = True
with owner.cursor() as k:
    k.execute("DROP SCHEMA IF EXISTS public CASCADE; CREATE SCHEMA public;")
    k.execute("CREATE TABLE establishments (id int PRIMARY KEY, name text, active bool DEFAULT true)")
    k.execute("INSERT INTO establishments SELECT g, 'Store ' || g, true FROM generate_series(1, 140) g")
    for m in ("49_ayg_business_periods.sql", "54_r365_canonical.sql", "56_r365_financial.sql",
              "58_r365_financial_transactions.sql", "60_r365_financial_local_category_mapping.sql"):
        k.execute(open(os.path.join(ROOT, "migrations", m)).read())
    k.execute("SELECT start_date, end_date FROM ayg_business_periods WHERE fiscal_year = 2026 AND period_number = 10")
    CAL = k.fetchone()
check("schema built from migrations 49, 54, 56, 58, 60; FY2026 P10 is the official 09-10..10-07",
      CAL == (D(2026, 9, 10), D(2026, 10, 7)), CAL)
FY, PN = 2026, 10

# ── synthetic source in the proven API shape ──────────────────────────────────
N_LOC = 13                                  # 13 locations x {ELECTRICITY, UNMAPPED} - 1 = 25 rows
LOCS = [(f"00000000-0000-4000-8000-{i:012d}", f"LCF Synthetic {i}", 100 + i) for i in range(1, N_LOC + 1)]
MAPPING = {loc: {"r365_store_name": name, "establishment_id": est, "status": "VERIFIED",
                 "active": True, "opening_date": None} for loc, name, est in LOCS}


def sync(at):
    return {"lastSuccessfulSyncAt": at, "lastSuccessfulSyncMode": "DAILY", "lastRunStatus": "SUCCESS",
            "lastRunMode": "DAILY", "lastRunAt": at, "stale": False}


def srow(loc, name, cat, amount, status, cov_end, det_start="2024-04-07", tx=1):
    a = Decimal(amount)
    return {"locationId": loc, "locationName": name, "fiscalYear": FY, "periodNumber": PN,
            "periodStart": CAL[0].isoformat(), "periodEnd": CAL[1].isoformat(),
            "analyticsCategory": cat, "expenseAmount": a, "approvedAmount": a,
            "sourceQuality": "TRANSACTION_DETAIL", "transactionDetailAmount": a,
            "migratedSummaryAmount": Decimal(0), "transactionCount": tx, "accountCount": 1,
            "dataStatus": status, "coverageStart": "2024-04-07", "coverageEnd": cov_end,
            "transactionDetailStart": det_start}


def summary(rows, at, category=None, status="COMPLETE", no_activity=()):
    f = {"fiscal_year": FY, "period_number": PN}
    if category:
        f["analytics_category"] = category
    return {"filters": f, "includeUnapproved": False, "dataStatus": status, "statusReasons": [],
            "sync": sync(at), "dataQuality": {},
            "locationsWithNoActivity": [{"locationId": loc, "locationName": n, "fiscalYear": FY,
                                         "periodNumber": PN} for loc, n in no_activity],
            "notes": [],
            "totals": {"expenseAmount": sum(r["expenseAmount"] for r in rows)},
            "data": rows, "pagination": {"limit": 5000, "offset": 0, "returned": len(rows)}}


def line(i, loc, name, acct_id, acct_no, cat, mstatus, amount):
    a = Decimal(amount)
    return {"detailId": f"d-{i}", "transactionId": f"t-{i}", "transactionNumber": str(i),
            "transactionType": "APInvoice", "status": "Approved", "locationId": loc,
            "locationName": name, "accountingDate": "2026-09-20", "fiscalYear": FY, "periodNumber": PN,
            "glAccountId": acct_id, "accountNumber": acct_no, "accountName": acct_no,
            "accountType": "Operating Expense", "analyticsCategory": cat, "mappingStatus": mstatus,
            "debitAmount": max(a, Decimal(0)), "creditAmount": max(-a, Decimal(0)), "expenseAmount": a,
            "sourceClass": "TRANSACTION_DETAIL"}


BASE_AMOUNTS = {loc: (f"{100 + i}.37", f"{500 + 7 * i}.10") for i, (loc, _, _) in enumerate(LOCS)}


def payloads(at="2026-11-25T06:00:09.911Z", cov_end=None, det_start=None, amounts=None, drop=(),
             extra_loc=None, est_override=None, status_override=None, all_status="PARTIAL",
             no_activity=()):
    """P10-shaped source: per location an ELECTRICITY (VERIFIED) and an UNMAPPED row,
    except the last location (no UNMAPPED row) -> 25 expense rows.
    drop        locations the source omits entirely (a VERIFIED store the source says
                nothing about stays 'unaccounted': nothing is deleted, by design)
    no_activity locations the source reports as having NO activity this period"""
    amounts = amounts or BASE_AMOUNTS
    elec, allr, lines, n = [], [], [], 0
    na = []
    for i, (loc, name, _) in enumerate(LOCS + ([extra_loc] if extra_loc else [])):
        if loc in drop:
            continue
        if loc in no_activity:
            na.append((loc, name))
            continue
        ce = (cov_end or {}).get(loc, "2026-11-24")
        ds = (det_start or {}).get(loc, "2024-04-07")
        e_amt, u_amt = amounts.get(loc, ("150.00", "600.00"))
        st = (status_override or {}).get(loc, "COMPLETE")
        r = srow(loc, name, "ELECTRICITY", e_amt, st, ce, ds)
        elec.append(r)
        allr.append(copy.deepcopy(r))
        n += 1
        lines.append(line(f"{i}e", loc, name, f"acc-elec-{i}", "6200-03", "ELECTRICITY", "VERIFIED", e_amt))
        if i < N_LOC - 1 or extra_loc and loc == extra_loc[0]:
            allr.append(srow(loc, name, "UNMAPPED", u_amt, "UNMAPPED_ACCOUNTS", ce, ds))
            n += 1
            lines.append(line(f"{i}u", loc, name, f"acc-rent-{i}", "7500-01", "UNMAPPED", "UNMAPPED", u_amt))
    mapping = copy.deepcopy(MAPPING)
    if extra_loc:
        mapping[extra_loc[0]] = {"r365_store_name": extra_loc[1], "establishment_id": extra_loc[2],
                                 "status": "VERIFIED", "active": True, "opening_date": None}
    for loc, est in (est_override or {}).items():
        mapping[loc]["establishment_id"] = est
    return ({"ELECTRICITY": summary(elec, at, "ELECTRICITY", no_activity=na)},
            summary(allr, at, status=all_status), lines, mapping)


def plan(**kw):
    cats, allp, lines, mapping = payloads(**kw)
    return L.plan_period(FY, PN, CAL, cats, allp, lines, mapping, ["ELECTRICITY"])


conn = connect()


def new_run(trigger="scheduled"):
    with conn.cursor() as k:
        k.execute("""INSERT INTO r365_financial_ingest_run (batch_id, trigger, target_kind,
                       requested_fiscal_year, requested_period_number, loader_version)
                     VALUES ('test', %s, 'PERIOD', %s, %s, 'test') RETURNING id""", (trigger, FY, PN))
        return k.fetchone()[0]


def write(p, trigger="scheduled"):
    rid = new_run(trigger)
    out = L.write_period(conn, rid, p, {"http_requests": 3, "fetch_seconds": 1}, evidence=EVIDENCE_SINK)
    conn.commit()
    with conn.cursor() as k:
        k.execute("""SELECT id, trigger, status, rows_changed, rows_deleted, transaction_rows_changed,
                            transaction_rows_deleted, reconciliation_ok, source_sync_stale, error_code
                       FROM r365_financial_ingest_run WHERE id = %s""", (rid,))
        cols = [c.name for c in k.description]
        run = dict(zip(cols, k.fetchone()))
    return out, run


def stored(cols="*", where=""):
    with conn.cursor() as k:
        k.execute(f"SELECT {cols} FROM r365_financial_period_expense WHERE fiscal_year = %s "
                  f"AND period_number = %s {where} ORDER BY r365_location_id, analytics_category", (FY, PN))
        return k.fetchall()


# ── the real monitor check, fed the run row the loader actually wrote ─────────
class _Cur:
    def __init__(self, routes): self.routes, self._r = routes, []
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def execute(self, sql, params=None):
        for key, rows in self.routes:
            if key in sql:
                self._r = [dict(x) for x in rows]
                return
        raise AssertionError(sql[:80])
    def fetchall(self): return self._r


class _PG:
    def __init__(self, routes): self.routes = routes
    def cursor(self, cursor_factory=None): return _Cur(self.routes)
    def rollback(self): pass
    def close(self): pass


MCFG = mcfg._merge(mcfg.DEFAULTS, {"monitor": {"state_db": ":memory:"}})
PERIODS = [{"fiscal_year": 2026, "period_number": n, "period_label": f"P{n}", "start_date": s, "end_date": e}
           for n, s, e in ((12, D(2026, 11, 5), D(2026, 12, 2)), (11, D(2026, 10, 8), D(2026, 11, 4)),
                           (10, D(2026, 9, 10), D(2026, 10, 7)))]
NOV30 = datetime.datetime(2026, 11, 30, 13, 1, tzinfo=UTC)          # P10 FINAL (window ended 11-18)
TIMER_ON = {"LoadState": "loaded", "ActiveState": "active", "UnitFileState": "enabled"}


def p10_verdict(run):
    r = {**run, "requested_fiscal_year": FY, "requested_period_number": PN, "completed_at": NOV30,
         "source_last_sync_at": NOV30, "status": "COMPLETE"}
    sched = [{"last_started": NOV30, "last_ok": NOV30, "failed_36h": 0}]
    ctx = engine.Context(MCFG, Store(":memory:"), NOV30 + datetime.timedelta(hours=3), "data",
                         pg_connect=lambda: _PG([("FROM ayg_business_periods", PERIODS),
                                                 ("r365_fin_last_attempt", [dict(r, started_at=NOV30)]),
                                                 ("r365_fin_scheduled", sched),
                                                 ("FROM r365_financial_ingest_run", [r])]),
                         systemctl=lambda u: TIMER_ON)
    return {x.qualifier: x for x in r365.financial(ctx) if x.check == "period_coverage"}["FY2026 P10"]


# ═════════════════════════════════════════════════════════════════════════════
print("1. P10 reproduction: 25 unchanged expense rows, refreshed with a new sync time")
p56 = plan(at="2026-11-25T06:00:09.911Z")
check("fixture has 25 expense rows (as P10)", len(p56["expense_rows"]) == 25, len(p56["expense_rows"]))
first, run1 = write(p56, trigger="manual")
check("first import inserts all 25 rows (25 'changed' = new)", first["expense"][:2] == (25, 25), first["expense"])
# run 81: same figures; R365 sync time moved; 15 rows' location coverage moved (as observed 11-25 -> 11-30)
moved_end = {loc: "2026-12-01" for loc, _, _ in LOCS[:8]}
moved_det = {LOCS[0][0]: "2026-02-15"}
p81 = plan(at="2026-11-30T06:00:08.404Z", cov_end=moved_end, det_start=moved_det)
legacy_cols = L._EXPENSE_VALS + L._EXPENSE_META + ["source_updated_at"]
with conn.cursor() as k:                     # the PRE-FIX comparison, on the same rows, rolled back
    legacy_rows = [dict(r, source_updated_at=p81["source_last_sync_at"]) for r in copy.deepcopy(p81["expense_rows"])]
    legacy = L._replace(k, "r365_financial_period_expense", L._EXPENSE_PK, legacy_cols, legacy_rows, run1["id"],
                        "fiscal_year = %s AND period_number = %s", (FY, PN), capture=[])
conn.rollback()
check("PRE-FIX comparison (sync time + coverage dates compared) reproduces the false positive: 25 changed",
      legacy[1] == 25, legacy)
second, run2 = write(p81)
check("FIXED: the same refresh reports 0 changed, 0 deleted expense rows", second["expense"][1:] == (0, 0), second["expense"])
check("run counters: rows_changed 0, rows_deleted 0, transactions 0/0",
      (run2["rows_changed"], run2["rows_deleted"], run2["transaction_rows_changed"],
       run2["transaction_rows_deleted"]) == (0, 0, 0, 0), run2)
check("metadata is still WRITTEN: source_updated_at = new sync time on all 25 rows",
      {r[0] for r in stored("source_updated_at")} == {p81["source_last_sync_at"]})
with conn.cursor() as k:
    k.execute("""SELECT DISTINCT coverage_end, transaction_detail_start FROM r365_financial_period_expense
                  WHERE fiscal_year = %s AND period_number = %s AND r365_location_id = %s""", (FY, PN, LOCS[0][0]))
    moved = k.fetchall()
check("metadata is still WRITTEN: moved coverage_end / transaction_detail_start stored",
      moved == [(D(2026, 12, 1), D(2026, 2, 15))], moved)
check("FINAL-period monitor on that refresh -> OK (no new source_changed_final_period alert)",
      p10_verdict(run2).state == OK, p10_verdict(run2))
check("...whereas the pre-fix counter (25) would have raised it",
      p10_verdict({**run2, "rows_changed": 25}).category == "source_changed_final_period")

print("2. genuine changes are still counted and still alert")
third, run3 = write(plan(at="2026-12-01T06:00:13.098Z", amounts={**BASE_AMOUNTS, LOCS[3][0]: ("104.38", BASE_AMOUNTS[LOCS[3][0]][1])}))
check("one amount +0.01 -> exactly 1 changed expense row", third["expense"][1] == 1, third["expense"])
check("FINAL-period refresh with a genuine change -> WARNING source_changed_final_period",
      p10_verdict(run3).state == FAIL and p10_verdict(run3).category == "source_changed_final_period", p10_verdict(run3))
amt = {**BASE_AMOUNTS, LOCS[3][0]: ("104.37", BASE_AMOUNTS[LOCS[3][0]][1])}
dec, _ = write(plan(amounts=amt))
check("decrease back by 0.01 -> 1 changed", dec["expense"][1] == 1, dec["expense"])
neg = {**amt, LOCS[4][0]: ("-12.50", amt[LOCS[4][0]][1])}
n1, _ = write(plan(amounts=neg))
n2, _ = write(plan(amounts=neg, at="2026-12-02T06:00:00Z"))
check("negative amount: counted when it appears, stable (0) when re-sent", (n1["expense"][1], n2["expense"][1]) == (1, 0),
      (n1["expense"], n2["expense"]))
zero = {**neg, LOCS[5][0]: ("0.00", neg[LOCS[5][0]][1])}
z1, _ = write(plan(amounts=zero))
z2, _ = write(plan(amounts={**zero, LOCS[5][0]: ("0", zero[LOCS[5][0]][1])}))
check("zero amount counted once; 0.00 vs 0 (different scale, equal value) -> not a change",
      (z1["expense"][1], z2["expense"][1]) == (1, 0), (z1["expense"], z2["expense"]))
sc, _ = write(plan(amounts={**zero, LOCS[6][0]: (BASE_AMOUNTS[LOCS[6][0]][0] + "000", zero[LOCS[6][0]][1])}))
check("different decimal scale for an equal value (106.37 vs 106.37000) -> not a change", sc["expense"][1] == 0, sc["expense"])
pr, _ = write(plan(amounts={**zero, LOCS[6][0]: ("106.371", zero[LOCS[6][0]][1])}))
check("precision-sensitive difference (106.37 -> 106.371) -> 1 change (no float tolerance)", pr["expense"][1] == 1, pr["expense"])
CUR = {**zero, LOCS[6][0]: ("106.371", zero[LOCS[6][0]][1])}
with conn.cursor() as k:
    k.execute("SELECT expense_amount FROM r365_financial_period_expense WHERE r365_location_id = %s "
              "AND analytics_category = 'ELECTRICITY'", (LOCS[6][0],))
    check("database preserves the exact value (no rounding)", k.fetchone()[0] == Decimal("106.371"))

print("3. NULL vs zero, mapping, period, status, deletions, new rows, mixed")
with conn.cursor() as k:
    rid = new_run()
    rows = copy.deepcopy(plan(amounts=CUR)["expense_rows"])
    rows[0]["approved_amount"] = None
    nz = L._replace(k, "r365_financial_period_expense", L._EXPENSE_PK, L._EXPENSE_VALS, rows, rid,
                    "fiscal_year = %s AND period_number = %s", (FY, PN), uncompared=L._EXPENSE_META, capture=[])
    rows[0]["approved_amount"] = Decimal(0)
    zn = L._replace(k, "r365_financial_period_expense", L._EXPENSE_PK, L._EXPENSE_VALS, rows, rid,
                    "fiscal_year = %s AND period_number = %s", (FY, PN), uncompared=L._EXPENSE_META, capture=[])
conn.rollback()
check("NULL -> value and value -> NULL/0 transitions are changes (NULL is not zero)",
      nz[1] == 1 and zn[1] == 1, (nz, zn))
mp, _ = write(plan(amounts=CUR, est_override={LOCS[7][0]: 140}))
check("changed establishment mapping -> its rows counted (2 rows for that location)", mp["expense"][1] == 2, mp["expense"])
mp2, _ = write(plan(amounts=CUR))
check("mapping restored -> counted again (2)", mp2["expense"][1] == 2, mp2["expense"])
with conn.cursor() as k:
    rid = new_run()
    rows = copy.deepcopy(plan(amounts=CUR)["expense_rows"])
    rows[1]["period_end"] = D(2026, 10, 8)
    per = L._replace(k, "r365_financial_period_expense", L._EXPENSE_PK, L._EXPENSE_VALS, rows, rid,
                     "fiscal_year = %s AND period_number = %s", (FY, PN), uncompared=L._EXPENSE_META, capture=[])
conn.rollback()
check("changed accounting-period dates on a row -> counted", per[1] == 1, per)
try:
    L.plan_period(FY, PN, (CAL[0], CAL[1] + datetime.timedelta(days=1)), *payloads()[:3], MAPPING, ["ELECTRICITY"])
    cal_closed = False
except L.SourceSchemaError:
    cal_closed = True
check("a source period that disagrees with the official calendar still fails closed (SourceSchemaError)",
      cal_closed)
stt, _ = write(plan(amounts=CUR, status_override={LOCS[8][0]: "PARTIAL"}))
check("changed data_status (COMPLETE -> PARTIAL) -> counted", stt["expense"][1] >= 1, stt["expense"])
write(plan(amounts=CUR))
held, hrun = write(plan(amounts=CUR, drop=(LOCS[9][0],), all_status="COMPLETE"))
check("a VERIFIED store the source says NOTHING about is not deleted (existing 'unaccounted' guard kept)",
      held["expense"][1:] == (0, 0) and hrun["status"] == "PARTIAL", (held["expense"], hrun["status"]))
write(plan(amounts=CUR, all_status="COMPLETE"))
gone, grun = write(plan(amounts=CUR, no_activity=(LOCS[9][0],), all_status="COMPLETE"))
check("COMPLETE response: store now reports NO activity -> its activity row changes (1) and its "
      "UNMAPPED bucket is deleted (1)", gone["expense"][1:] == (1, 1) and grun["status"] == "COMPLETE",
      (gone["expense"], grun["status"]))
check("...the store's 2 GL lines are removed and nothing else (transactions: 0 changed, 2 deleted)",
      gone["transactions"][1:] == (0, 2), gone["transactions"])
check("...run counters include the deletions (expense 1 + account-period buckets) and it alerts",
      grun["rows_deleted"] == 1 + gone["account_period"][2] and gone["account_period"][2] >= 1
      and p10_verdict(grun).category == "source_changed_final_period", (grun, gone["account_period"]))
back, _ = write(plan(amounts=CUR, all_status="COMPLETE"))
check("activity reported again -> exactly 2 rows counted (1 restored, 1 new), nothing deleted",
      back["expense"][1:] == (2, 0), back["expense"])
newloc = ("00000000-0000-4000-8000-000000000099", "LCF Synthetic 99", 139)
nw, _ = write(plan(amounts=CUR, extra_loc=newloc))
check("a new location -> exactly its 2 new rows counted", nw["expense"][1:] == (2, 0), nw["expense"])
mixed = {**CUR, LOCS[10][0]: ("1.11", CUR[LOCS[10][0]][1]), LOCS[11][0]: ("2.22", "3.33")}
mx, mrun = write(plan(amounts=mixed, extra_loc=newloc, at="2026-12-03T06:00:00Z",
                      cov_end={loc: "2026-12-03" for loc, _, _ in LOCS}))
check("mixed refresh: 3 genuine changes among moved coverage + new sync time -> exactly 3",
      mx["expense"][1] == 3, mx["expense"])
check("...and it alerts for a FINAL period", p10_verdict(mrun).category == "source_changed_final_period")

print("4. duplicates, idempotence, other counters")
cats, allp, lines, mapping = payloads(amounts=mixed, extra_loc=newloc)
allp["data"].append(copy.deepcopy(allp["data"][0]))
allp["pagination"]["returned"] = len(allp["data"])
try:
    dp = L.plan_period(FY, PN, CAL, cats, allp, lines, mapping, ["ELECTRICITY"])
    dup_rows = len(dp["expense_rows"]); dup_keys = len({tuple(r[c] for c in L._EXPENSE_PK) for r in dp["expense_rows"]})
    dup_ok = dup_rows == dup_keys
    dup_how = f"deduplicated to {dup_keys} keys"
except (L.SourceSchemaError, L.ReconciliationError if hasattr(L, "ReconciliationError") else L.SourceSchemaError) as e:
    dup_ok, dup_how = True, f"rejected: {type(e).__name__}"
except Exception as e:  # noqa: BLE001
    dup_ok, dup_how = False, f"{type(e).__name__}: {e}"
check(f"duplicate source record is not double-counted ({dup_how})", dup_ok, dup_how)
idem = [write(plan(amounts=mixed, extra_loc=newloc, at=f"2026-12-0{d}T06:00:00Z"))[1] for d in (4, 5, 6)]
check("three idempotent refreshes with new sync times -> rows_changed 0 each",
      [r["rows_changed"] for r in idem] == [0, 0, 0], [r["rows_changed"] for r in idem])
check("...and none alerts", all(p10_verdict(r).state == OK for r in idem))
tx, trun = write(plan(amounts=mixed, extra_loc=newloc))
check("transaction counter unchanged for identical lines (0 changed, 0 deleted)",
      tx["transactions"][1:] == (0, 0), tx["transactions"])
check("account-period counter unchanged for identical data (0 changed)", tx["account_period"][1] == 0, tx["account_period"])
cats, allp, lines, mapping = payloads(amounts=mixed, extra_loc=newloc)
lines[0]["accountingDate"] = "2026-09-21"
t2 = L.write_period(conn, new_run(), L.plan_period(FY, PN, CAL, cats, allp, lines, mapping, ["ELECTRICITY"]),
                    {"http_requests": 3, "fetch_seconds": 1}, evidence=EVIDENCE_SINK)
conn.commit()
check("a genuinely changed transaction line is still counted (transaction counter untouched by the fix)",
      t2["transactions"][1] == 1, t2["transactions"])

print("5. scope and safety")
# PR-scope guard: only meaningful on this PR's own branch (a guard pinned to a base commit would
# otherwise fail every later, legitimate change to these files).
base = os.environ.get("R365_FIX_BASE", "1aad30c87786ede0c77c1e1235d7d2912227a45d")
try:
    branch = subprocess.run(["git", "-C", ROOT, "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True,
                            text=True, check=True).stdout.strip()
    if branch == "fix/r365-expense-change-counter":
        changed = subprocess.run(["git", "-C", ROOT, "diff", "--name-only", base], capture_output=True,
                                 text=True, check=True).stdout.split()
        changed += subprocess.run(["git", "-C", ROOT, "ls-files", "--others", "--exclude-standard"],
                                  capture_output=True, text=True, check=True).stdout.split()
        check("PR scope: only the loader and its tests changed (chat_sql, MCP, monitoring rules, migrations untouched)",
              set(changed) <= {"r365_financial_load.py", "tests/test_r365_expense_change_counter.py",
                               "tests/test_r365_financial_sync.py"}, changed)
    else:
        print(f"  [SKIP] PR-scope guard (not on the PR branch: {branch})")
except (subprocess.CalledProcessError, FileNotFoundError) as e:
    check("scope check (git available)", False, e)
check("monitor rule unchanged: FINAL alert still sums rows_changed + deletions + transaction changes",
      '"rows_changed", "rows_deleted", "transaction_rows_changed", "transaction_rows_deleted"'
      in open(os.path.join(ROOT, "monitoring", "checks", "r365.py")).read())
check("ran against an isolated database only", os.environ["DB_NAME"].endswith("_test")
      and str(os.environ["DB_PORT"]) != "5432")
conn.close()
owner.close()

failed = [n for n, ok in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} passed" + (f"; FAILED: {failed}" if failed else ""))
sys.exit(1 if failed else 0)
