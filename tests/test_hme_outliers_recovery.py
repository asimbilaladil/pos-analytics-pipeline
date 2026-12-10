#!/usr/bin/env python3
"""HME 2026-12-04..09 recovery from REAL captures (Outliers report change).

HME changed its Outliers report on 2026-12-06 and every daily run since was
refused (mandatory report failed: ambiguous old/new structure). The companion
downloader (hme-report-downloader#4, extractor >= 1.10.0) reads the new format;
its fixtures are real captures of 2026-12-04..09 taken with ONE supervised
read-only login on 2026-12-10. This suite replays them through the downloader's
own post-capture logic and then through THIS loader, in an isolated database.

Run ONLY against an isolated, disposable database with migration 73 applied:

    HME_DOWNLOADER_DIR=<downloader checkout with tools/fixtures/captures> \\
    DB_HOST=... DB_PORT=<not 5432> DB_NAME=<..._test> ... \\
    venv/bin/python tests/test_hme_outliers_recovery.py

Covers: plans before recovery; old loader + new extract; new loader; per-date
trust; reload idempotence (no duplicate rows, verified values unchanged); no
overwrite of VERIFIED by an incomplete re-extract; a wrong-range Outliers
capture refused; AI Chat serving only VERIFIED; monitoring resolving the
recovered days; plans after recovery.
"""
import copy
import datetime
import glob
import gzip
import importlib.util
import json
import os
import sys

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
import isolated_db  # noqa: E402

isolated_db.require_isolated()
for k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
    os.environ.pop(k, None)
DL = os.environ.get("HME_DOWNLOADER_DIR", "/opt/hme-report-downloader")
CAPS = sorted(glob.glob(os.path.join(DL, "tools", "fixtures", "captures", "capture-*.json.gz")))
if not CAPS:
    sys.exit(f"REFUSING: {DL} has no real-capture fixtures (needs hme_querydata >= 1.10.0)")
sys.path.insert(0, DL)
sys.path.insert(0, os.path.join(DL, "tools"))
os.environ["HME_TENANT_INVENTORY"] = os.path.join(DL, "tools", "fixtures", "tenant_inventory_test.json")
import hme_querydata as HQ  # noqa: E402
from replay_capture import replay  # noqa: E402

import psycopg2  # noqa: E402
import psycopg2.extras  # noqa: E402

import chat_sql as C  # noqa: E402
import hme_load as L  # noqa: E402
import hme_recovery as R  # noqa: E402
import hme_trust_sql  # noqa: E402
from monitoring import config as mcfg  # noqa: E402
from monitoring import engine  # noqa: E402
from monitoring.checks import hme as mon_hme  # noqa: E402
from monitoring.model import FAIL, OK  # noqa: E402
from monitoring.store import Store  # noqa: E402

UTC = datetime.timezone.utc
results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok)))
    print(("  [PASS] " if ok else "  [FAIL] ") + name + ("" if ok else f" -- {str(detail)[:500]}"))


def section(t):
    print(f"\n== {t}")


def conn_rw():
    return psycopg2.connect(host=os.environ["DB_HOST"], port=os.environ["DB_PORT"],
                            dbname=os.environ["DB_NAME"], user=os.environ["DB_USER"],
                            password=os.environ["DB_PASS"])


def q(sql, args=()):
    c = conn_rw()
    try:
        cur = c.cursor()
        cur.execute(sql, args)
        out = cur.fetchall() if cur.description else None
        c.commit()
        return out
    finally:
        c.close()


def load(doc, loader=L, **kw):
    c = conn_rw()
    try:
        return loader.load(copy.deepcopy(doc), c, allow_partial_stores=True, **kw)
    finally:
        c.close()


def trust(d):
    return {e: (t, r) for e, t, r in q(
        "SELECT establishment_id, trust_status, store_result_reason "
        "FROM v_hme_store_day_trust_llm WHERE business_date = %s", (d,))}


def plan(d, now):
    c = conn_rw()
    try:
        return R.plan_date(d, R.read_date_state(c, d), now=now)
    finally:
        c.close()


def snapshot(d):
    """Every stored HME fact row for date d (content hash + count per table)."""
    out = {}
    for t in ("hme_store_daily", "hme_outliers_daily"):   # Trend is stored in hme_store_daily
        out[t] = q(f"SELECT count(*), md5(coalesce(string_agg(x::text, '|' ORDER BY x::text), '')) "
                   f"FROM (SELECT hme_store_number, business_date, "
                   f"to_jsonb(t) - 'run_id' - 'ingested_at' AS x "
                   f"FROM {t} t WHERE business_date = %s) s", (d,))[0]
    return out


def cap(path):
    with gzip.open(path, "rt") as fh:
        return json.load(fh)


def inventory():
    return HQ.load_inventory()


NOW = datetime.datetime(2026, 12, 10, 21, 0, tzinfo=UTC)
DATES = [os.path.basename(p)[8:18] for p in CAPS]
print(f"real captures: {DATES}")

# ---------------------------------------------------------------------------
section("plans BEFORE recovery (this database copy)")
for d in DATES:
    p = plan(d, NOW)
    nruns = q("SELECT count(*) FROM hme_ingest_run WHERE business_date=%s", (d,))[0][0]
    print(f"    {d}: runs={nruns} plan={p['action']} ({p['reason'][:110]})")
    if d in ("2026-12-06", "2026-12-07", "2026-12-08") and nruns:
        check(f"{d}: the Outliers-structure refusal (rc=1) is NOT auto-retried (MANUAL): it needed "
              "a code change, and is recovered by the supervised backfill", p["action"] == "MANUAL", p)

# ---------------------------------------------------------------------------
section("downloader replay of the real captures")
docs, summary = {}, {}
for path in CAPS:
    c = cap(path)
    d = c["business_date"]
    rc, doc, why = replay(c, inventory())
    summary[d] = {"rc": rc, "why": why}
    check(f"{d}: extractor verdict exit {rc} ({why}); Outliers read via "
          f"{(doc or {}).get('source_formats', {}).get('outliers-client', {}).get('date_strategy')} / "
          f"{(doc or {}).get('fact_schemas', {}).get('outliers_daily')}",
          doc is not None and rc in (0, 3), why)
    if doc is not None and rc == 0:
        doc["attempt"] = 1
        docs[d] = doc

# ---------------------------------------------------------------------------
section("cross-version: OLD loader (deployed 1.7.0) + NEW extract")
BASE = os.environ.get("HME_BASE_TREE", "/var/tmp/hmerec-base")
first = max(docs)                       # the most recent recovered day
if os.path.exists(os.path.join(BASE, "hme_load.py")):
    spec = importlib.util.spec_from_file_location("hme_load_base", os.path.join(BASE, "hme_load.py"))
    LB = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(LB)
    rold = load(docs[first], loader=LB)
    check(f"OLD loader {LB.LOADER_VERSION} accepts the new-format extract for {first} "
          f"(status {rold['status']}, reconciliation {rold['reconciliation_ok']})",
          rold["status"] in ("succeeded", "partial"), rold.get("status"))
    old_snap = snapshot(first)
else:
    LB, old_snap = None, None
    check(f"base tree for the old-loader check present at {BASE}", False)

# ---------------------------------------------------------------------------
section("NEW loader: per-date trust after recovery")
table = []
for d in sorted(docs):
    res = load(docs[d])
    t = trust(d)
    by = {}
    for e, (ts, reason) in t.items():
        by.setdefault(ts, []).append((e, reason))
    row = {"date": d, "run_status": res["status"], "reconciliation_ok": res["reconciliation_ok"],
           "verified": len(by.get("VERIFIED", [])), "partial": len(by.get("PARTIAL", [])),
           "unverified": len(by.get("UNVERIFIED", [])),
           "not_verified_detail": sorted(by.get("PARTIAL", []) + by.get("UNVERIFIED", []))}
    table.append(row)
    print(f"    {row}")
    if res["reconciliation_ok"]:
        check(f"{d}: day reconciles (PA = Outliers departures = Trend) -> 11 VERIFIED",
              row["verified"] == 11, row)
    else:
        check(f"{d}: day does NOT reconcile -> no store presented as VERIFIED beyond what the "
              "store-level checks prove", row["verified"] < 11, row)
    # The canonical Outliers rows are exactly the extract's
    got = q("SELECT hme_store_number, all_car_records, car_departures, total_outliers, pull_in_pct "
            "FROM hme_outliers_daily WHERE business_date=%s ORDER BY 1", (d,))
    exp = sorted((r["hme_store_number"], r["all_car_records"], r["car_departures"],
                  r["total_outliers"],
                  None if r["pull_in_pct"] is None else round(r["pull_in_pct"], 6))
                 for r in docs[d]["facts"]["outliers_daily"])
    got = [tuple(x[:4]) + (None if x[4] is None else float(x[4]),) for x in got]
    check(f"{d}: stored Outliers rows == normalised extract (numeric(.,6); NULL stays NULL)",
          got == exp, (got[:2], exp[:2]))
if old_snap is not None:
    check(f"{first}: old-loader and new-loader writes are identical (no duplicate, no drift)",
          snapshot(first) == old_snap, (snapshot(first), old_snap))

# ---------------------------------------------------------------------------
section("idempotence and protection of VERIFIED data")
before = {d: snapshot(d) for d in docs}
nrows = q("SELECT count(*) FROM hme_outliers_daily")[0][0]
for d in docs:
    load(docs[d])
check("re-loading every recovered day changes no fact row and adds none",
      {d: snapshot(d) for d in docs} == before
      and q("SELECT count(*) FROM hme_outliers_daily")[0][0] == nrows)
d = max(docs)
if trust(d) and all(t == "VERIFIED" for t, _ in trust(d).values()):
    deg = copy.deepcopy(docs[d])
    victim = deg["facts"]["outliers_daily"][0]["hme_store_number"]
    deg["facts"]["outliers_daily"] = deg["facts"]["outliers_daily"][1:]
    res = load(deg)
    kept = [r for r in res["store_results"] if r["hme_store_number"] == victim]
    check(f"{d}: an incomplete re-extract (store {victim} without Outliers) never overwrites "
          "VERIFIED figures: SKIPPED / VERIFIED_KEPT, rows unchanged",
          kept and kept[0]["reason_code"] == "VERIFIED_KEPT" and snapshot(d) == before[d],
          kept)
    check(f"{d}: still 11 VERIFIED after the incomplete re-extract",
          sum(1 for t, _ in trust(d).values() if t == "VERIFIED") == 11)

# ---------------------------------------------------------------------------
section("wrong-range Outliers capture is refused before it can load")
src = cap(CAPS[-1])
O = "Device Event Statistics."
for ex in src["bag"]["outliers-client"]:
    s = json.dumps(ex)
    if O + "All Car Records" not in s:
        continue
    from hme import dsr  # noqa: E402
    for pl in dsr.result_payloads(ex):
        for ph in pl["dsr"]["DS"][0].get("PH", []):
            for rows in ph.values():
                for r in rows if isinstance(rows, list) else []:
                    r["C"] = [v * 3 if isinstance(v, int) and v > 20 else v for v in r.get("C", [])]
rc, wdoc, why = replay(src, inventory())
check("a 3x Outliers capture is not loadable: extractor exit != 0",
      rc != 0, (rc, why))
if wdoc is not None:
    wdoc["attempt"] = 1
    try:
        load(wdoc)
        check("...and the loader refuses its freshness_ok=false document", False)
    except L.LoadAborted as e:
        check("...and the loader refuses its freshness_ok=false document", "fresh" in str(e).lower(), e)

# ---------------------------------------------------------------------------
section("AI Chat serves only VERIFIED store-days")
lo, hi = min(docs), max(docs)
cur = conn_rw().cursor(cursor_factory=psycopg2.extras.RealDictCursor)
hi_x = (datetime.date.fromisoformat(hi) + datetime.timedelta(days=1)).isoformat()  # end is exclusive
tr = C._hme_store_day_trust(cur, {"start": lo, "end": hi_x, "est": None})
nv = sum(r["verified"] for r in table)
check(f"chat trust lookup {lo}..{hi}: {tr['verified_store_days']} VERIFIED of {tr['store_days']}",
      tr["verified_store_days"] == nv, (tr["verified_store_days"], nv))
cur.execute(hme_trust_sql.confine_to_verified(
    f"SELECT establishment_id, business_date FROM v_hme_store_daily_llm "
    f"WHERE business_date BETWEEN '{lo}' AND '{hi}'"))
served = cur.fetchall()
bad = [(r["establishment_id"], str(r["business_date"])) for r in served
       if trust(str(r["business_date"])).get(r["establishment_id"], ("?",))[0] != "VERIFIED"]
check("the server-side rewrite serves VERIFIED store-days only", len(served) == nv and not bad, bad)
cur.connection.close()

# ---------------------------------------------------------------------------
section("monitoring after recovery (as of 2026-12-10 21:00 UTC)")
cfg = mcfg._merge(mcfg.DEFAULTS, {"hme": {"lookback_days": 7}})


def mon_conn():
    return psycopg2.connect(host=os.environ["DB_HOST"], port=os.environ["DB_PORT"],
                            dbname=os.environ["DB_NAME"], user="laynes_monitor",
                            password="hmerec-mon-test-only",
                            options="-c default_transaction_read_only=on")


ST = Store(":memory:")
ctx = engine.Context(cfg, ST, NOW, "data", pg_connect=mon_conn)
try:
    res = mon_hme.days(ctx)
finally:
    ctx.close()
for row in table:
    d = row["date"]
    day = [r for r in res if r.check == "day_reconciliation" and r.business_date == d]
    fails = [r for r in res if r.business_date == d and r.state == FAIL]
    if row["verified"] == 11:
        check(f"{d}: recovered day is OK in monitoring, no open store incident",
              day and day[0].state == OK and not fails, [(r.check, r.category) for r in fails])
    else:
        check(f"{d}: not fully verified -> stays visible in monitoring (not silently OK)",
              bool(fails), row)

# ---------------------------------------------------------------------------
section("plans AFTER recovery")
for row in table:
    p = plan(row["date"], NOW)
    if row["verified"] == 11:
        check(f"{row['date']}: fully VERIFIED -> NONE (nothing is ever re-downloaded)",
              p["action"] == "NONE", p)
    else:
        check(f"{row['date']}: not fully verified -> a bounded recovery plan, never NONE",
              p["action"] != "NONE", p)

print("\nREPLAY TABLE")
for row in table:
    print(f"  {row['date']}  verified={row['verified']:2d} partial={row['partial']:2d} "
          f"unverified={row['unverified']:2d}  run={row['run_status']} "
          f"recon={row['reconciliation_ok']}  {row['not_verified_detail']}")
failed = [n for n, ok in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} passed" + (f"; FAILED: {failed}" if failed else ""))
sys.exit(1 if failed else 0)
