#!/usr/bin/env python3
"""R365 financial: re-issued journal entries (new line ids, same transaction id).

Run (isolated database ONLY -- refuses unless DB_NAME ends in _test on a non-production
port; it builds its own schema from migrations 49, 54, 56, 58, 60 and never reads .env):

  DB_HOST=<socket dir> DB_PORT=55441 DB_NAME=r365txn_test DB_USER=<owner> DB_PASS=... \\
  venv/bin/python tests/test_r365_transaction_reissue.py

Defect (2026-12-03, FY2026 P12, scheduled run 92): R365 gives a journal entry NEW line
ids each time it is edited or re-saved. The source replaces the lines of that
transaction; this loader kept the old ones while the period was open (deletions are
deferred on a PARTIAL source), so superseded lines piled up (752 -> 5,271 over seven
daily refreshes, all approved COGS journal entries). On the first COMPLETE pull after
the period closed, the accumulated removal exceeded the deletion bound and the refresh
failed (fail-closed, nothing written) -- and meanwhile the line-level drill-down for the
open period counted every re-issued line several times.

Fix: a stored line whose source TRANSACTION id is in the validated response but whose
line id is not is superseded and is removed on every refresh, open or closed; lines of
transactions ABSENT from the response keep the existing policy (deferred on PARTIAL,
bounded on COMPLETE, explicit override only). Every deleted line is archived in full.

Every record is SYNTHETIC. Writes go only to the isolated database.
"""
import datetime
import glob
import gzip
import json
import os
import stat
import sys
import tempfile
from decimal import Decimal

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import isolated_db  # noqa: E402

isolated_db.require_isolated()
import psycopg2  # noqa: E402
import psycopg2.extras  # noqa: E402

import r365_financial_ingest as ING  # noqa: E402
import r365_financial_load as L  # noqa: E402
from monitoring.checks import r365 as MON  # noqa: E402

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
    k.execute("SELECT period_number, start_date, end_date FROM ayg_business_periods "
              "WHERE fiscal_year = 2026 AND period_number IN (11, 12)")
    CAL = {pn: (s, e) for pn, s, e in k.fetchall()}
check("schema built from migrations; FY2026 P11 10-08..11-04 and P12 11-05..12-02",
      CAL == {11: (D(2026, 10, 8), D(2026, 11, 4)), 12: (D(2026, 11, 5), D(2026, 12, 2))}, CAL)
FY = 2026

LOCS = [("00000000-0000-4000-8000-000000000001", "LCF Synthetic A", 101),
        ("00000000-0000-4000-8000-000000000002", "LCF Synthetic B", 102)]
MAPPING = {loc: {"r365_store_name": name, "establishment_id": est, "status": "VERIFIED",
                 "active": True, "opening_date": None} for loc, name, est in LOCS}
with owner.cursor() as k:
    for loc, name, est in LOCS:
        k.execute("""INSERT INTO r365_store_mapping (r365_store_id, r365_store_name, establishment_id,
                       status, active, verified_by, verified_at)
                     VALUES (%s, %s, %s, 'VERIFIED', true, 'test', now())""", (loc, name, est))
ACCT = {"ELEC": ("acc-elec", "6200-03", "Electric", "ELECTRICITY", "VERIFIED"),
        "COGS": ("acc-cogs", "5500-30", "Food Cost", "UNMAPPED", "UNMAPPED"),
        "PAPER": ("acc-paper", "5500-70", "Paper Cost", "UNMAPPED", "UNMAPPED")}


def ln(detail, txn, loc_i, acct, amount, status="Approved", pn=12, day=None, ttype="JournalEntry"):
    loc, name, _ = LOCS[loc_i]
    aid, ano, aname, cat, ms = ACCT[acct]
    a = Decimal(amount)
    return {"detailId": detail, "transactionId": txn, "transactionNumber": f"JE-{txn}",
            "transactionType": ttype, "status": status, "locationId": loc, "locationName": name,
            "accountingDate": (day or CAL[pn][0] + datetime.timedelta(days=3)).isoformat(),
            "fiscalYear": FY, "periodNumber": pn, "glAccountId": aid, "accountNumber": ano,
            "accountName": aname, "accountType": "Expense", "analyticsCategory": cat,
            "mappingStatus": ms, "debitAmount": max(a, Decimal(0)),
            "creditAmount": max(-a, Decimal(0)), "expenseAmount": a,
            "sourceClass": "TRANSACTION_DETAIL"}


def srow(loc, name, pn, cat, amount, status):
    a = Decimal(amount)
    return {"locationId": loc, "locationName": name, "fiscalYear": FY, "periodNumber": pn,
            "periodStart": CAL[pn][0].isoformat(), "periodEnd": CAL[pn][1].isoformat(),
            "analyticsCategory": cat, "expenseAmount": a, "approvedAmount": a,
            "sourceQuality": "TRANSACTION_DETAIL", "transactionDetailAmount": a,
            "migratedSummaryAmount": Decimal(0), "transactionCount": 1, "accountCount": 1,
            "dataStatus": status, "coverageStart": "2024-04-07", "coverageEnd": "2026-12-01",
            "transactionDetailStart": "2024-04-07"}


def summary(rows, pn, status, category=None, no_activity=()):
    f = {"fiscal_year": FY, "period_number": pn}
    if category:
        f["analytics_category"] = category
    at = "2026-12-03T06:00:09.911Z"
    return {"filters": f, "includeUnapproved": False, "dataStatus": status, "statusReasons": [],
            "sync": {"lastSuccessfulSyncAt": at, "stale": False}, "dataQuality": {},
            "locationsWithNoActivity": [{"locationId": loc, "locationName": n, "fiscalYear": FY,
                                         "periodNumber": pn} for loc, n in no_activity],
            "notes": [], "data": rows,
            "pagination": {"limit": 5000, "offset": 0, "returned": len(rows)}}


def plan(lines, pn=12, status="PARTIAL"):
    """Source payloads consistent with `lines` (summaries = sums of approved detail)."""
    sums = {}
    for x in lines:
        if x["status"] != "Approved":
            continue
        cat = x["analyticsCategory"] if x["mappingStatus"] == "VERIFIED" else "UNMAPPED"
        k = (x["locationId"], x["locationName"], cat)
        sums[k] = sums.get(k, Decimal(0)) + x["expenseAmount"]
    elec = [srow(loc, n, pn, "ELECTRICITY", a, status) for (loc, n, c), a in sorted(sums.items())
            if c == "ELECTRICITY"]
    na = [(loc, n) for loc, n, _ in LOCS if not any(r["locationId"] == loc for r in elec)]
    allr = [dict(r) for r in elec] + [srow(loc, n, pn, "UNMAPPED", a, "UNMAPPED_ACCOUNTS")
                                      for (loc, n, c), a in sorted(sums.items()) if c == "UNMAPPED"]
    return L.plan_period(FY, pn, CAL[pn], {"ELECTRICITY": summary(elec, pn, status, "ELECTRICITY", na)},
                         summary(allr, pn, status), lines, MAPPING, ["ELECTRICITY"])


conn = connect()
EVIDENCE = []


def evidence(rows):
    """Evidence writer: each row is exact JSON text {"table": ..., "row": {...}}."""
    EVIDENCE.append([json.loads(r, parse_float=Decimal) for r in rows])
    return f"mem://{len(EVIDENCE)}"


def write(p, allow_mass_delete=False, trigger="scheduled", batch="test"):
    """-> (result | exception, run row). A failure rolls back like _run_target does."""
    with conn.cursor() as k:
        k.execute("""INSERT INTO r365_financial_ingest_run (batch_id, trigger, target_kind,
                       requested_fiscal_year, requested_period_number, requested_start, requested_end,
                       loader_version)
                     VALUES (%s, %s, 'PERIOD', %s, %s, %s, %s, 'test') RETURNING id""",
                  (batch, trigger, FY, p["period_number"], *CAL[p["period_number"]]))
        rid = k.fetchone()[0]
    conn.commit()
    try:
        out = L.write_period(conn, rid, p, {"http_requests": 3, "fetch_seconds": 1},
                             allow_mass_delete=allow_mass_delete, evidence=evidence)
        conn.commit()
    except L.ReconciliationError as e:
        L.fail_run(conn, rid, "RECONCILIATION", str(e))
        out = e
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as k:
        k.execute("SELECT * FROM r365_financial_ingest_run WHERE id = %s", (rid,))
        return out, k.fetchone()


def stored(pn=12):
    with conn.cursor() as k:
        k.execute("""SELECT source_transaction_detail_id, source_transaction_id, transaction_status,
                            gl_account_number, expense_amount
                       FROM r365_financial_transaction WHERE fiscal_year = %s AND period_number = %s
                      ORDER BY 1""", (FY, pn))
        return k.fetchall()


def ids(pn=12):
    return {r[0] for r in stored(pn)}


def reset():
    with conn.cursor() as k:
        for t in ("r365_financial_transaction", "r365_financial_account_period",
                  "r365_financial_period_expense", "r365_financial_candidate_expense",
                  "r365_financial_ingest_run"):
            k.execute(f"DELETE FROM {t}")
    conn.commit()
    EVIDENCE.clear()


def category_totals(pn=12):
    """What AI Chat sees: the source category summary and approved lines by category."""
    with conn.cursor() as k:
        k.execute("""SELECT analytics_category, sum(expense_amount) FROM r365_financial_period_expense
                      WHERE fiscal_year = %s AND period_number = %s AND row_kind = 'ACTIVITY'
                      GROUP BY 1 ORDER BY 1""", (FY, pn))
        summ = k.fetchall()
        k.execute("""SELECT gl_account_number, count(*), sum(expense_amount)
                       FROM v_r365_financial_transaction_llm WHERE fiscal_year = %s AND period_number = %s
                      GROUP BY 1 ORDER BY 1""", (FY, pn))
        return summ, k.fetchall()


# A small "day" of source data: an electricity bill and two COGS journal entries.
def base_lines():
    return [ln("e1", "T-ELEC", 0, "ELEC", "812.40", ttype="APInvoice"),
            ln("c1", "T-JE1", 0, "COGS", "1500.00"), ln("c2", "T-JE1", 0, "PAPER", "210.50"),
            ln("c3", "T-JE2", 1, "COGS", "990.10")]


print("1. pure: split_superseded identifies by transaction id only")
st = {"a": "T1", "b": "T1", "c": "T2", "d": "T3"}
inc = [{"source_transaction_detail_id": "a2", "source_transaction_id": "T1"},
       {"source_transaction_detail_id": "c", "source_transaction_id": "T2"}]
lines_, txns_ = L.split_superseded(st, inc)
check("T1 re-issued (a,b -> a2, all ids new): a and b superseded; T2 unchanged; T3 absent is NOT superseded",
      lines_ == ["a", "b"] and txns_ == ["T1"], (lines_, txns_))
sub = [{"source_transaction_detail_id": "a", "source_transaction_id": "T1"}]
check("SUBSET of an existing transaction (a of a,b; no new id) supersedes NOTHING",
      L.split_superseded(st, sub) == ([], []))
mix = [{"source_transaction_detail_id": "a", "source_transaction_id": "T1"},
       {"source_transaction_detail_id": "a9", "source_transaction_id": "T1"}]
check("MIX of a kept id and a new id (b missing) supersedes NOTHING (b stays under the ordinary policy)",
      L.split_superseded(st, mix) == ([], []))
check("empty response supersedes nothing (an outage never deletes through this path)",
      L.split_superseded(st, []) == ([], []))
same_amount = [{"source_transaction_detail_id": "z", "source_transaction_id": "T9"}]
check("a new transaction with identical amounts/accounts does not supersede another transaction",
      L.split_superseded(st, same_amount) == ([], []))

print("2. open period (PARTIAL source): journal re-issue")
reset()
out, run = write(plan(base_lines()))
check("first load: 4 lines, PARTIAL, nothing deleted", ids() == {"e1", "c1", "c2", "c3"}
      and run["status"] == "PARTIAL" and run["transaction_rows_deleted"] == 0, (ids(), run["status"]))
before_cat = category_totals()
reissued = [ln("e1", "T-ELEC", 0, "ELEC", "812.40", ttype="APInvoice"),
            ln("c1b", "T-JE1", 0, "COGS", "1500.00"), ln("c2b", "T-JE1", 0, "PAPER", "210.50"),
            ln("c3", "T-JE2", 1, "COGS", "990.10")]
out, run = write(plan(reissued))
check("T-JE1 re-saved with new line ids -> old c1,c2 removed while the period is OPEN",
      ids() == {"e1", "c1b", "c2b", "c3"}, ids())
ri = run["reconciliation"]["deletion_policy"]["transaction_reissue"]
check("run records 2 superseded lines in 1 re-issued transaction, 0 missing-transaction removals",
      ri["superseded_lines_removed"] == 2 and ri["superseded_transactions"] == 1
      and ri["missing_transaction_lines_removed"] == 0 and run["transaction_rows_deleted"] == 2, ri)
check("deferred deletions stay empty (nothing was missing)",
      run["reconciliation"]["deletion_policy"]["deferred_deletions"] == {})
check("evidence holds both removed lines in full (ids, transaction, amount exact)",
      sorted(r["row"]["source_transaction_detail_id"] for r in EVIDENCE[-1]) == ["c1", "c2"]
      and {r["table"] for r in EVIDENCE[-1]} == {"r365_financial_transaction"}
      and {r["row"]["expense_amount"] for r in EVIDENCE[-1]} == {Decimal("1500.00"), Decimal("210.50")}
      and ri["deleted_lines_evidence"] == f"mem://{len(EVIDENCE)}", EVIDENCE[-1:])
check("category summary and approved line totals unchanged by an identical re-issue",
      category_totals() == before_cat, (before_cat, category_totals()))

print("3. repeated imports are idempotent")
out, run = write(plan(reissued))
check("same payload again: 0 changed, 0 deleted, no evidence written",
      out["transactions"][1:] == (0, 0) and len(EVIDENCE) == 1, out["transactions"])

print("4. multiple new line ids for one transaction (2 lines -> 5 lines)")
split = [ln("e1", "T-ELEC", 0, "ELEC", "812.40", ttype="APInvoice"), ln("c3", "T-JE2", 1, "COGS", "990.10")] + \
        [ln(f"c1-{i}", "T-JE1", 0, "COGS", "300.00") for i in range(5)]
out, run = write(plan(split))
check("T-JE1 now has exactly its 5 new lines; c1b,c2b removed; other transactions untouched",
      ids() == {"e1", "c3", "c1-0", "c1-1", "c1-2", "c1-3", "c1-4"}, ids())

print("5. no duplicate accumulation over daily re-issues (the P12 pattern)")
reset()
day_lines = base_lines()
write(plan(day_lines))
for day in range(1, 8):
    day_lines = [ln("e1", "T-ELEC", 0, "ELEC", "812.40", ttype="APInvoice"),
                 ln(f"c1-d{day}", "T-JE1", 0, "COGS", "1500.00"),
                 ln(f"c2-d{day}", "T-JE1", 0, "PAPER", "210.50"),
                 ln(f"c3-d{day}", "T-JE2", 1, "COGS", "990.10")]
    out, run = write(plan(day_lines))
check("after 7 daily re-issues the open period holds exactly the source's 4 lines",
      len(stored()) == 4 and ids() == {x["detailId"] for x in day_lines}, len(stored()))
with conn.cursor() as k:
    k.execute("SELECT count(*), count(DISTINCT source_transaction_detail_id) FROM r365_financial_transaction")
    n, nd = k.fetchone()
check("no duplicate line ids anywhere", n == nd == 4, (n, nd))
out, run = write(plan(day_lines, status="COMPLETE"))
check("first COMPLETE pull after close succeeds with nothing left to delete (P12 failure mode gone)",
      run["status"] == "COMPLETE" and run["transaction_rows_deleted"] == 0, run["error_message"])

print("6. closed period (COMPLETE source): journal re-issue")
closed = [ln("e1", "T-ELEC", 0, "ELEC", "812.40", ttype="APInvoice"),
          ln("c1-x", "T-JE1", 0, "COGS", "1500.00"), ln("c2-x", "T-JE1", 0, "PAPER", "210.50"),
          ln("c3-x", "T-JE2", 1, "COGS", "990.10")]
out, run = write(plan(closed, status="COMPLETE"))
check("closed period: superseded lines of both re-issued transactions replaced, COMPLETE",
      ids() == {"e1", "c1-x", "c2-x", "c3-x"} and run["status"] == "COMPLETE"
      and run["reconciliation"]["deletion_policy"]["transaction_reissue"]["superseded_lines_removed"] == 3,
      (ids(), run["reconciliation"]))

print("7. partial source response: absent transactions are KEPT, re-issued ones replaced")
reset()
many = [ln(f"m{i}", f"T-M{i}", i % 2, "COGS", "10.00") for i in range(12)] + base_lines()
write(plan(many))
partial = [ln(f"m{i}", f"T-M{i}", i % 2, "COGS", "10.00") for i in range(4)] + \
          [ln("e1", "T-ELEC", 0, "ELEC", "812.40", ttype="APInvoice"),
           ln("c1n", "T-JE1", 0, "COGS", "1500.00"), ln("c2n", "T-JE1", 0, "PAPER", "210.50")]
out, run = write(plan(partial, status="PARTIAL"))
kept = {f"m{i}" for i in range(4, 12)} | {"c3"}
check("PARTIAL: lines of the 9 transactions absent from the response stay (deferred), not deleted",
      kept <= ids() and run["reconciliation"]["deletion_policy"]["deferred_deletions"]
      == {"r365_financial_transaction": 9}, (sorted(ids()), run["reconciliation"]["deletion_policy"]))
check("PARTIAL: the re-issued transaction present in the response was still corrected",
      "c1" not in ids() and "c2" not in ids() and {"c1n", "c2n"} <= ids())

print("8. empty source response")
reset()
write(plan(many))
before = ids()
out, run = write(plan([], status="PARTIAL"))
check("empty PARTIAL response: nothing deleted (all deferred)", ids() == before
      and run["status"] == "PARTIAL", run["reconciliation"])
out, run = write(plan([], status="COMPLETE"))
check("empty COMPLETE response: refused ('would EMPTY'), run FAILED, nothing deleted",
      isinstance(out, L.ReconciliationError) and "EMPTY" in str(out) and ids() == before
      and run["status"] == "FAILED", out)

print("9. genuine deleted transaction (COMPLETE)")
reset()
write(plan(many, status="COMPLETE"))
gone_one = [x for x in many if x["transactionId"] != "T-M3"]
out, run = write(plan(gone_one, status="COMPLETE"))
ri = run["reconciliation"]["deletion_policy"]["transaction_reissue"]
check("a transaction the source no longer reports is removed under the ordinary bound",
      "m3" not in ids() and ri["missing_transaction_lines_removed"] == 1
      and ri["superseded_lines_removed"] == 0, ri)
check("its full row is archived as evidence",
      [r["row"]["source_transaction_detail_id"] for r in EVIDENCE[-1]
       if r["table"] == "r365_financial_transaction"] == ["m3"], EVIDENCE[-1:])

print("10. existing mass-deletion safeguard is unchanged for missing transactions")
reset()
write(plan(many, status="COMPLETE"))
snapshot = stored()
# re-issue T-JE1 AND drop 9 of 16 transactions: superseded removal must not carry the
# genuinely missing ones past the bound
mass = [ln(f"m{i}", f"T-M{i}", i % 2, "COGS", "10.00") for i in range(3)] + \
       [ln("e1", "T-ELEC", 0, "ELEC", "812.40", ttype="APInvoice"),
        ln("c1r", "T-JE1", 0, "COGS", "1500.00"), ln("c2r", "T-JE1", 0, "PAPER", "210.50"),
        ln("c3", "T-JE2", 1, "COGS", "990.10")]
out, run = write(plan(mass, status="COMPLETE"))
check("9 missing of 14 remaining lines -> refused by the bound, the whole period rolls back "
      "(including the superseded removal)", isinstance(out, L.ReconciliationError)
      and stored() == snapshot and run["status"] == "FAILED", out)
out, run = write(plan(mass, status="COMPLETE"), allow_mass_delete=True, trigger="manual")
check("explicit --allow-mass-delete on a COMPLETE source still works and is recorded",
      run["status"] == "COMPLETE" and run["reconciliation"]["deletion_policy"]["mass_delete_override"]
      and ids() == {x["detailId"] for x in mass}, run["reconciliation"])

print("11. unchanged transaction")
reset()
write(plan(base_lines(), status="COMPLETE"))
out, run = write(plan(base_lines(), status="COMPLETE"))
check("identical COMPLETE refresh: 0 changed, 0 deleted, no evidence",
      out["transactions"][1:] == (0, 0) and not EVIDENCE[1:], out)

print("12. unapproved journal entry")
reset()
unap = base_lines() + [ln("u1", "T-UNAP", 1, "COGS", "75.00", status="Unapproved"),
                       ln("u2", "T-UNAP", 1, "PAPER", "5.25", status="Unapproved")]
write(plan(unap))
approved_view = category_totals()[1]
approved_now = [ln("u1a", "T-UNAP", 1, "COGS", "75.00"), ln("u2a", "T-UNAP", 1, "PAPER", "5.25")]
out, run = write(plan(base_lines() + approved_now))
st_ = {r[0]: r[2] for r in stored()}
check("unapproved lines re-issued on approval: old Unapproved lines removed, new ones stored as Approved",
      "u1" not in st_ and "u2" not in st_ and st_.get("u1a") == "Approved" and st_.get("u2a") == "Approved", st_)
unap2 = base_lines() + [ln("u3", "T-UNAP2", 1, "COGS", "40.00", status="Unapproved")]
write(plan(unap2 + approved_now))
unap2b = base_lines() + approved_now + [ln("u3b", "T-UNAP2", 1, "COGS", "41.00", status="Unapproved")]
write(plan(unap2b))
st_ = {r[0]: r[2] for r in stored()}
check("an unapproved entry edited while still unapproved keeps its Unapproved status",
      "u3" not in st_ and st_.get("u3b") == "Unapproved", st_)
check("the approved-only view never showed unapproved lines (before approval)",
      not any(r[0] == "5500-70" and r[2] == Decimal("215.75") for r in approved_view), approved_view)

print("13. period boundary")
reset()
p11 = [ln("b1", "T-MOVE", 0, "COGS", "50.00", pn=11), ln("b2", "T-STAY", 0, "COGS", "60.00", pn=11)]
write(plan(p11, pn=11, status="PARTIAL"))
write(plan(base_lines()))
moved = base_lines() + [ln("b1n", "T-MOVE", 0, "COGS", "50.00", pn=12)]
out, run = write(plan(moved))
check("a transaction re-dated from P11 into P12 is added to P12 ...", "b1n" in ids())
check("... and a P12 refresh never touches P11's lines (scope is the period)", ids(11) == {"b1", "b2"})
out, run = write(plan([p11[1]], pn=11, status="PARTIAL"))
check("P11 PARTIAL refresh without T-MOVE: its old line is kept (transaction absent -> deferred)",
      ids(11) == {"b1", "b2"} and run["reconciliation"]["deletion_policy"]["deferred_deletions"]
      == {"r365_financial_transaction": 1}, run["reconciliation"]["deletion_policy"])
out, run = write(plan([p11[1]], pn=11, status="COMPLETE"))
check("P11 COMPLETE refresh: T-MOVE's old line removed under the ordinary bound",
      ids(11) == {"b2"} and run["reconciliation"]["deletion_policy"]["transaction_reissue"]
      ["missing_transaction_lines_removed"] == 1, run["reconciliation"])
same_id = base_lines() + [ln("b1n", "T-MOVE", 0, "COGS", "50.00", pn=12),
                          ln("b2", "T-STAY", 0, "COGS", "60.00", pn=12)]
out, run = write(plan(same_id))
check("a line that moves periods with the SAME line id is moved by the upsert (one row, no duplicate)",
      "b2" in ids() and "b2" not in ids(11))

print("14. expense-category totals unchanged when only unmapped COGS lines are corrected")
reset()
write(plan(base_lines()))
for day in range(1, 4):
    write(plan([ln("e1", "T-ELEC", 0, "ELEC", "812.40", ttype="APInvoice"),
                ln(f"c1-{day}", "T-JE1", 0, "COGS", "1500.00"), ln(f"c2-{day}", "T-JE1", 0, "PAPER", "210.50"),
                ln("c3", "T-JE2", 1, "COGS", "990.10")]))
summ, by_acct = category_totals()
check("ELECTRICITY summary unchanged (812.40) and no UNMAPPED summary drift",
      dict(summ) == {"ELECTRICITY": Decimal("812.40"), "UNMAPPED": Decimal("2700.60")}, summ)
check("approved line totals per account equal the source (no re-issued line counted twice)",
      {a: (n, s) for a, n, s in by_acct} == {"5500-30": (2, Decimal("2490.10")),
                                              "5500-70": (1, Decimal("210.50")),
                                              "6200-03": (1, Decimal("812.40"))}, by_acct)

print("15. deletion evidence file (orchestrator writer)")
with tempfile.TemporaryDirectory() as td:
    old = ING.RAW_DIR
    ING.RAW_DIR = td
    try:
        rows = ['{"source_transaction_detail_id": "x", "expense_amount": 1234567.890123}']
        path = ING.deletion_evidence("FY2026-P12", 999)(rows)
    finally:
        ING.RAW_DIR = old
    mode = stat.S_IMODE(os.stat(path).st_mode)
    doc = json.loads(gzip.open(path).read(), parse_float=Decimal)
    check("written 0600 under RAW_DIR/<target>/run-<id>-...-deleted-lines.json.gz",
          mode == 0o600 and "/FY2026-P12/run-999-" in path and path.endswith("-deleted-lines.json.gz"),
          (oct(mode), path))
    check("rows kept as exact JSON (numeric not rounded) with run metadata",
          doc["rows"][0]["expense_amount"] == Decimal("1234567.890123") and doc["meta"]["run_id"] == 999
          and doc["meta"]["deleted_rows"] == 1, doc)
reset()
write(plan(base_lines()))
calls = []


def failing(rows):
    calls.append(len(rows))
    raise OSError("disk full")


with conn.cursor() as k:
    k.execute("""INSERT INTO r365_financial_ingest_run (batch_id, trigger, target_kind, requested_fiscal_year,
                   requested_period_number, loader_version) VALUES ('t', 'scheduled', 'PERIOD', 2026, 12, 't')
                 RETURNING id""")
    rid = k.fetchone()[0]
conn.commit()
before = ids()
try:
    L.write_period(conn, rid, plan(reissued), {}, evidence=failing)
    conn.commit()
    raised = False
except OSError:
    conn.rollback()
    raised = True
check("if the evidence cannot be written the target fails and NOTHING is deleted",
      raised and calls == [2] and ids() == before, (raised, calls))

print("16. monitor: scheduled refresh judged per BATCH (run against this database)")
reset()
T0 = datetime.datetime(2026, 12, 2, 13, 1, tzinfo=UTC)


def run_row(batch, kind, status, at, pn=None, end=None, recon=True, err=None):
    with conn.cursor() as k:
        k.execute("""INSERT INTO r365_financial_ingest_run (batch_id, trigger, target_kind,
                       requested_fiscal_year, requested_period_number, requested_end, started_at,
                       completed_at, status, reconciliation_ok, error_code, loader_version)
                     VALUES (%s, 'scheduled', %s, %s, %s, %s, %s, %s, %s, %s, %s, 't')""",
                  (batch, kind, FY if pn else None, pn, end, at, None if status == "RUNNING" else at,
                   status, recon if kind == "PERIOD" and status != "FAILED" else None, err))
    conn.commit()


def sched():
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as k:
        k.execute(MON._SCHEDULED_SQL)
        return k.fetchone()


# 12-02: accounts + P11 COMPLETE + P12 PARTIAL while open -> complete and verified
run_row("b1", "ACCOUNTS", "COMPLETE", T0)
run_row("b1", "PERIOD", "COMPLETE", T0 + datetime.timedelta(seconds=2), 11, D(2026, 11, 4))
run_row("b1", "PERIOD", "PARTIAL", T0 + datetime.timedelta(seconds=5), 12, D(2026, 12, 2))
# 12-03: P12 FAILED while accounts / P11 / P13 succeeded (the production shape)
T1 = T0 + datetime.timedelta(days=1)
run_row("b2", "ACCOUNTS", "COMPLETE", T1)
run_row("b2", "PERIOD", "COMPLETE", T1 + datetime.timedelta(seconds=2), 11, D(2026, 11, 4))
run_row("b2", "PERIOD", "FAILED", T1 + datetime.timedelta(seconds=5), 12, D(2026, 12, 2), err="RECONCILIATION")
run_row("b2", "PERIOD", "PARTIAL", T1 + datetime.timedelta(seconds=9), 13, D(2026, 12, 30))
s = sched()
check("a batch with one FAILED target is NOT the last successful refresh (was: 12-03 13:01)",
      s["last_ok"] == T0 + datetime.timedelta(seconds=5), s)
check("last attempted refresh = 12-03 batch, outcome FAILED, failed target named",
      s["latest_outcome"] == "FAILED" and s["latest_failed_targets"] == ["FY2026-P12 RECONCILIATION"]
      and s["last_started"] == T1 + datetime.timedelta(seconds=9), s)
check("last complete and verified refresh = 12-02 (open P12 PARTIAL was expected then)",
      s["last_verified"] == T0 + datetime.timedelta(seconds=5), s)
# 12-04: everything succeeds, but closed P12 is still PARTIAL at the source
T2 = T1 + datetime.timedelta(days=1)
run_row("b3", "ACCOUNTS", "COMPLETE", T2)
run_row("b3", "PERIOD", "PARTIAL", T2 + datetime.timedelta(seconds=3), 12, D(2026, 12, 2))
run_row("b3", "PERIOD", "PARTIAL", T2 + datetime.timedelta(seconds=6), 13, D(2026, 12, 30))
s = sched()
check("all targets succeeded but a CLOSED period is PARTIAL -> successful, not complete+verified",
      s["last_ok"] == T2 + datetime.timedelta(seconds=6) and s["last_verified"] == T0 + datetime.timedelta(seconds=5)
      and s["latest_outcome"] == "SUCCEEDED_INCOMPLETE", s)
run_row("b4", "ACCOUNTS", "COMPLETE", T2 + datetime.timedelta(days=1))
run_row("b4", "PERIOD", "COMPLETE", T2 + datetime.timedelta(days=1, seconds=3), 12, D(2026, 12, 2), recon=False)
s = sched()
check("a COMPLETE period without confirmed reconciliation is never 'verified'",
      s["last_verified"] == T0 + datetime.timedelta(seconds=5) and s["latest_outcome"] == "SUCCEEDED_INCOMPLETE", s)
run_row("b5", "ACCOUNTS", "RUNNING", T2 + datetime.timedelta(days=2))
s = sched()
check("a batch still RUNNING is the latest attempt but never a success",
      s["latest_outcome"] == "RUNNING" and s["last_ok"] == T2 + datetime.timedelta(days=1, seconds=3), s)


print("18. response with only SOME lines of an existing transaction (partial transaction)")
reset()
three = [ln("p1", "T-P", 0, "COGS", "100.00"), ln("p2", "T-P", 0, "COGS", "200.00"),
         ln("p3", "T-P", 0, "PAPER", "30.00", status="Unapproved")] + base_lines()
write(plan(three, status="COMPLETE"))
snap = stored()
subset = [ln("p1", "T-P", 0, "COGS", "100.00")] + base_lines()       # p2 (approved) and p3 (unapproved) missing
out, run = write(plan(subset, status="PARTIAL"))
check("PARTIAL source, subset of T-P: no line deleted (p2, p3 deferred as missing, not superseded)",
      stored() == snap and run["reconciliation"]["deletion_policy"]["transaction_reissue"]
      ["superseded_lines_removed"] == 0 and run["reconciliation"]["deletion_policy"]["deferred_deletions"]
      .get("r365_financial_transaction") == 2, run["reconciliation"]["deletion_policy"])
subset_unap = [ln("p1", "T-P", 0, "COGS", "100.00"), ln("p2", "T-P", 0, "COGS", "200.00")] + base_lines()
out, run = write(plan(subset_unap, status="PARTIAL"))
check("PARTIAL source, only the UNAPPROVED line missing (not covered by the summary reconciliation): kept",
      "p3" in ids(), sorted(ids()))
big = [ln(f"q{i}", "T-Q", 0, "COGS", "1.00") for i in range(40)] + base_lines()
reset()
write(plan(big, status="COMPLETE"))
snap = stored()
half = [ln(f"q{i}", "T-Q", 0, "COGS", "1.00") for i in range(20)] + base_lines()
out, run = write(plan(half, status="COMPLETE"))
check("COMPLETE source, half of a 40-line transaction missing: refused by the EXISTING bound, nothing deleted",
      isinstance(out, L.ReconciliationError) and stored() == snap and run["status"] == "FAILED", out)
mixed = [ln(f"q{i}", "T-Q", 0, "COGS", "1.00") for i in range(38)] + [ln("q-new", "T-Q", 0, "COGS", "2.00")] + base_lines()
out, run = write(plan(mixed, status="PARTIAL"))
check("PARTIAL source, kept ids + a new id with 2 old ids absent: nothing deleted (not a whole re-issue)",
      {f"q{i}" for i in range(40)} <= ids() and "q-new" in ids(), run["reconciliation"]["deletion_policy"])
reset()
write(plan([ln("w1", "T-W", 0, "COGS", "10.00"), ln("w2", "T-W", 0, "COGS", "20.00")] + base_lines()))
out, run = write(plan([ln("w1n", "T-W", 0, "COGS", "10.00")] + base_lines()))
check("whole re-issue read only in part (w1n of w1n,w2n): old w1,w2 removed -- every stored line of T-W "
      "was an old version, so no CURRENT line is deleted; w2n arrives on the next refresh",
      ids() >= {"w1n"} and not ({"w1", "w2"} & ids()))

print("19. deletion evidence is mandatory on every deletion path")
import inspect  # noqa: E402
for fn in (L.write_period, L.write_history):
    prm = inspect.signature(fn).parameters["evidence"]
    check(f"{fn.__name__}: 'evidence' is a REQUIRED keyword-only argument (cannot be omitted)",
          prm.kind is inspect.Parameter.KEYWORD_ONLY and prm.default is inspect.Parameter.empty)
check("_replace: 'capture' is REQUIRED keyword-only",
      inspect.signature(L._replace).parameters["capture"].default is inspect.Parameter.empty)
reset()
write(plan(base_lines()))
before = stored()
with conn.cursor() as k:
    k.execute("""INSERT INTO r365_financial_ingest_run (batch_id, trigger, target_kind, requested_fiscal_year,
                   requested_period_number, loader_version) VALUES ('t', 'manual', 'PERIOD', 2026, 12, 't')
                 RETURNING id""")
    rid = k.fetchone()[0]
conn.commit()
for label, ev in (("evidence=None", None), ("writer returning no path", lambda rows: None)):
    try:
        L.write_period(conn, rid, plan(reissued), {}, evidence=ev)
        conn.commit()
        ok = False
    except L.ReconciliationError:
        conn.rollback()
        ok = True
    check(f"{label} with deletions due -> refused, rolled back, nothing deleted", ok and stored() == before)
try:
    L.write_period(conn, rid, plan(reissued), {})
    ok = False
except TypeError:
    conn.rollback()
    ok = True
check("omitting evidence entirely -> TypeError before anything runs", ok and stored() == before)
out = L.write_period(conn, rid, plan(base_lines()), {}, evidence=None)
conn.commit()
check("no deletion due -> no evidence needed (an unchanged refresh never fails)",
      out["transaction_reissue"]["deleted_lines_evidence"] is None)
# a COMPLETE refresh that drops a whole location also deletes period-expense / account-period rows
reset()
two_locs = base_lines()
write(plan(two_locs, status="COMPLETE"))
one_loc = [x for x in two_locs if x["locationId"] == LOCS[0][0]]
out, run = write(plan(one_loc, status="COMPLETE"))
tabs = {r["table"] for r in EVIDENCE[-1]}
check("rows deleted from EVERY period table are archived (transaction, period_expense, account_period)",
      {"r365_financial_transaction", "r365_financial_period_expense", "r365_financial_account_period"} <= tabs
      and run["reconciliation"]["deletion_policy"]["transaction_reissue"]["deleted_rows_archived"]
      == len(EVIDENCE[-1]), (tabs, len(EVIDENCE[-1])))

print("20. history path (pre-calendar lines) needs the evidence too")
H0, H1 = D(2025, 1, 1), D(2025, 12, 31)


def hln(detail, txn, amount):
    x = ln(detail, txn, 0, "COGS", amount)
    x.update(accountingDate="2025-06-10", fiscalYear=None, periodNumber=None)
    return x


def write_hist(lines, ev=evidence):
    with conn.cursor() as k:
        k.execute("""INSERT INTO r365_financial_ingest_run (batch_id, trigger, target_kind, requested_start,
                       requested_end, loader_version) VALUES ('t', 'manual', 'HISTORY', %s, %s, 't') RETURNING id""",
                  (H0, H1))
        rid_ = k.fetchone()[0]
    conn.commit()
    p = L.plan_history(lines, MAPPING, H0, H1)
    try:
        o = L.write_history(conn, rid_, p, {}, evidence=ev)
        conn.commit()
        return o
    except L.ReconciliationError as e:
        conn.rollback()
        return e


def hist_ids():
    with conn.cursor() as k:
        k.execute("SELECT source_transaction_detail_id FROM r365_financial_transaction WHERE fiscal_year IS NULL")
        return {r[0] for r in k.fetchall()}


reset()
write_hist([hln("h1", "T-H", "5.00"), hln("h2", "T-H", "6.00")])
o = write_hist([hln("h1n", "T-H", "5.00"), hln("h2n", "T-H", "6.00")], ev=None)
check("history re-issue with evidence=None -> refused, nothing deleted",
      isinstance(o, L.ReconciliationError) and hist_ids() == {"h1", "h2"}, o)
o = write_hist([hln("h1n", "T-H", "5.00"), hln("h2n", "T-H", "6.00")])
check("history re-issue with the writer -> old lines replaced and archived",
      hist_ids() == {"h1n", "h2n"} and o["transaction_reissue"]["superseded_lines_removed"] == 2
      and sorted(r["row"]["source_transaction_detail_id"] for r in EVIDENCE[-1]
                 if r["table"] == "r365_financial_transaction") == ["h1", "h2"], o)

print("21. stable-read proof: the source must not write while a target is read")
SYNC = {"lastSuccessfulSyncAt": "2026-12-03T12:00:11.888Z", "lastSuccessfulSyncMode": "DAILY",
        "lastRunStatus": "SUCCESS", "lastRunMode": "DAILY", "lastRunAt": "2026-12-03T12:00:01.000Z", "stale": False}


def busy(before, after):
    try:
        L.check_source_quiescent({"sync": before}, {"sync": after}, "FY2026-P12")
        return None
    except L.SourceBusyError as e:
        return str(e)


check("identical sync, last run finished -> stable", busy(SYNC, dict(SYNC)) is None)
check("a source run started during the read -> SourceBusyError",
      busy(SYNC, dict(SYNC, lastRunAt="2026-12-03T13:01:30.000Z", lastRunStatus="RUNNING")) is not None)
check("a source run started AND finished during the read -> SourceBusyError",
      busy(SYNC, dict(SYNC, lastRunAt="2026-12-03T13:01:30.000Z")) is not None)
check("a source run in progress for the whole read -> SourceBusyError",
      busy(dict(SYNC, lastRunStatus="RUNNING"), dict(SYNC, lastRunStatus="RUNNING")) is not None)
check("sync block missing -> SourceBusyError (cannot prove)", busy(None, SYNC) is not None)
check("SourceBusyError is a SourceSchemaError (every existing fail-closed path catches it)",
      issubclass(L.SourceBusyError, L.SourceSchemaError))


class FakeSource:
    """The source API as the orchestrator sees it. `writes_during_scan` simulates a source
    sync committing between our first summary and the end of the detail scan."""
    def __init__(self, lines, status, writes_during_scan=False):
        self.lines, self.status, self.writes = lines, status, writes_during_scan
        self.scanned, self.requests_made, self.seconds = False, 0, 0.0

    def _summary(self, params):
        sync = dict(SYNC, lastRunAt="2026-12-03T13:01:30.000Z") if self.scanned and self.writes else SYNC
        p = plan_payloads(self.lines, 12, self.status, params.get("analytics_category"))
        p["sync"] = sync
        return json.dumps(p, default=float).encode()

    def get(self, path, params=None):
        self.requests_made += 1
        assert path == ING.SUMMARY_PATH, path
        return self._summary(params or {})

    def detail(self, params):
        self.requests_made += 1
        self.scanned = True
        return [dict(x) for x in self.lines]


def plan_payloads(lines, pn, status, category):
    sums = {}
    for x in lines:
        if x["status"] != "Approved":
            continue
        cat = x["analyticsCategory"] if x["mappingStatus"] == "VERIFIED" else "UNMAPPED"
        k = (x["locationId"], x["locationName"], cat)
        sums[k] = sums.get(k, Decimal(0)) + x["expenseAmount"]
    elec = [srow(loc, n, pn, "ELECTRICITY", a, status) for (loc, n, c), a in sorted(sums.items()) if c == "ELECTRICITY"]
    if category:
        na = [(loc, n) for loc, n, _ in LOCS if not any(r["locationId"] == loc for r in elec)]
        return summary(elec, pn, status, category, na)
    return summary([dict(r) for r in elec] + [srow(loc, n, pn, "UNMAPPED", a, "UNMAPPED_ACCOUNTS")
                                              for (loc, n, c), a in sorted(sums.items()) if c == "UNMAPPED"],
                   pn, status)


reset()
cal_all = {(FY, pn_): CAL[pn_] for pn_ in CAL}
with tempfile.TemporaryDirectory() as td:
    ING.RAW_DIR, old_raw = td, ING.RAW_DIR
    try:
        logs = []
        st1 = ING.ingest_period(conn, FakeSource(base_lines(), "PARTIAL"), FY, 12, cal_all, ["ELECTRICITY"],
                                "b-t1", "manual", False, logs.append)
        snap = stored()
        st2 = ING.ingest_period(conn, FakeSource(reissued, "PARTIAL", writes_during_scan=True), FY, 12, cal_all,
                                ["ELECTRICITY"], "b-t2", "manual", False, logs.append)
        with conn.cursor() as k:
            k.execute("SELECT status, error_code FROM r365_financial_ingest_run ORDER BY id DESC LIMIT 1")
            last = k.fetchone()
        check("orchestrator: source wrote during the scan -> target FAILED SOURCE_SYNCING, nothing written",
              st1 == "PARTIAL" and st2 == "FAILED" and last == ("FAILED", "SOURCE_SYNCING") and stored() == snap,
              (st1, st2, last, logs[-1:]))
        st3 = ING.ingest_period(conn, FakeSource(reissued, "PARTIAL"), FY, 12, cal_all, ["ELECTRICITY"],
                                "b-t3", "manual", False, logs.append)
        files = glob.glob(os.path.join(td, "FY2026-P12", "run-*-deleted-lines.json.gz"))
        check("orchestrator: stable read -> re-issue applied AND its 0600 evidence file written by the real writer",
              st3 == "PARTIAL" and ids() == {"e1", "c1b", "c2b", "c3"} and len(files) == 1
              and stat.S_IMODE(os.stat(files[0]).st_mode) == 0o600
              and sorted(r["row"]["source_transaction_detail_id"] for r in
                         json.loads(gzip.open(files[0]).read())["rows"]) == ["c1", "c2"], (st3, files, logs[-1:]))
    finally:
        ING.RAW_DIR = old_raw

print("22. guard")
check("ran against an isolated database only", os.environ["DB_NAME"].endswith("_test")
      and str(os.environ["DB_PORT"]) != "5432")
conn.close()
owner.close()

failed = [n for n, ok in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} passed" + (f"; FAILED: {failed}" if failed else ""))
sys.exit(1 if failed else 0)
