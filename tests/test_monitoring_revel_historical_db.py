#!/usr/bin/env python3
"""Historical reconciliation rechecks on a REAL but ISOLATED PostgreSQL, as the monitor role.

Run (refuses unless DB_NAME ends in _test on a non-production port):
  DB_HOST=<socket dir> DB_PORT=55434 DB_NAME=monitor_test DB_USER=<owner> \\
  MONITOR_DB_USER=<monitor role> venv/bin/python tests/test_monitoring_revel_historical_db.py

Proves:
  * migration 68 applies on PostgreSQL and is repeatable;
  * with exactly the grant in deploy/monitoring/proposed_monitor_role.sql the monitor
    reads v_monitor_revel_financial_activity -- seven columns: store, activity type,
    two business dates, three timestamps -- and NOT payments_v2, and cannot write;
  * the real discovery SQL buckets activity by the Chicago business date (midnight
    crossings, prepaid, refunds, deleted payments) exactly as the verdict views do;
  * end to end through revel.historical_rechecks: selection, sync-health gating,
    idempotent repeat, and fail-closed when the view is missing.
All ids and amounts are synthetic.
"""
import os
import sys
from datetime import datetime, timedelta, timezone

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import isolated_db  # noqa: E402

isolated_db.require_isolated()
import psycopg2  # noqa: E402

from monitoring import clock  # noqa: E402
from monitoring import config as mcfg  # noqa: E402
from monitoring import engine  # noqa: E402
from monitoring.checks import revel  # noqa: E402
from monitoring.config import CHICAGO  # noqa: E402
from monitoring.model import FAIL, OK  # noqa: E402
from monitoring.pg import connect as mon_connect  # noqa: E402
from monitoring.store import Store  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok)))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {str(detail)[:300]}" if not ok and detail else ""))


NOW = datetime.now(timezone.utc)
TODAY = NOW.astimezone(CHICAGO).date()
mon = os.environ["MONITOR_DB_USER"]
owner = psycopg2.connect(host=os.environ["DB_HOST"], port=os.environ["DB_PORT"], dbname=os.environ["DB_NAME"],
                         user=os.environ["DB_USER"], password=os.environ.get("DB_PASS"))
owner.autocommit = True
cur = owner.cursor()
cur.execute("""DROP SCHEMA IF EXISTS public CASCADE; CREATE SCHEMA public;
CREATE TABLE establishments (id int PRIMARY KEY, name text, active bool DEFAULT true);
CREATE TABLE sync_state (establishment_id int, resource text, last_success_at timestamptz,
                         window_end timestamptz, status text, updated_at timestamptz);
CREATE TABLE orders_v2 (id bigint PRIMARY KEY, establishment_id int, created_date timestamptz,
                        updated_date timestamptz, ingested_at timestamptz DEFAULT now(),
                        final_total numeric, customer_id int);
CREATE TABLE payments_v2 (id bigint PRIMARY KEY, order_id bigint, establishment_id int, amount numeric,
                          tip numeric, deleted bool, transaction_id text, created_by_user_id int,
                          created_date timestamptz, updated_date timestamptz,
                          ingested_at timestamptz DEFAULT now());""")
MIG = open(os.path.join(ROOT, "migrations", "68_monitor_revel_financial_activity_view.sql")).read()
cur.execute(MIG)
cur.execute(MIG)
check("migration 68 applies, and applies twice (repeatable)", True)
role_sql = "\n".join(l.split("--", 1)[0] for l in open(os.path.join(
    ROOT, "deploy", "monitoring", "proposed_monitor_role.sql")).read().splitlines())
view_grants = [" ".join(s.split()) for s in role_sql.split(";") if "v_monitor_revel_financial_activity" in s]
check("the proposed role file grants SELECT on the view only", view_grants ==
      ["GRANT SELECT ON v_monitor_revel_financial_activity TO laynes_monitor"], view_grants)
cur.execute(f"GRANT USAGE ON SCHEMA public TO {mon}")
cur.execute(f"GRANT SELECT ON establishments, sync_state TO {mon}")
for g in view_grants:
    cur.execute(g.replace("laynes_monitor", mon))
cur.execute(f"ALTER ROLE {mon} SET default_transaction_read_only = on")
cur.execute("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC")

MC, SHEP, PAS, KATY = 901, 902, 903, 904
cur.executemany("INSERT INTO establishments (id, name) VALUES (%s, %s)",
                [(MC, "Store MC"), (SHEP, "Store Shepherd"), (PAS, "Store Pasadena"), (KATY, "Store Katy")])
for est in (MC, SHEP, PAS, KATY):
    for res in ("orders_v2", "payments_v2"):
        cur.execute("INSERT INTO sync_state VALUES (%s,%s,%s,%s,'success',%s)",
                    (est, res, NOW - timedelta(hours=6), NOW - timedelta(hours=6), NOW - timedelta(hours=6)))


def at(day, hh, mm=0):
    """Chicago wall-clock -> aware datetime."""
    return datetime(day.year, day.month, day.day, hh, mm, tzinfo=CHICAGO)


D = lambda n: TODAY - timedelta(days=n)  # noqa: E731
recent = NOW - timedelta(hours=10)
oid = iter(range(70_000_001, 70_001_000))
pid = iter(range(80_000_001, 80_001_000))


def order(est, created, updated=None, ingested=None):
    i = next(oid)
    cur.execute("INSERT INTO orders_v2 (id, establishment_id, created_date, updated_date, ingested_at, "
                "final_total, customer_id) VALUES (%s,%s,%s,%s,%s,12.34,4242)",
                (i, est, created, updated or created, ingested or updated or created))
    return i


def pay(o, est, created, amount, deleted=False, updated=None, ingested=None):
    cur.execute("INSERT INTO payments_v2 (id, order_id, establishment_id, amount, tip, deleted, transaction_id, "
                "created_by_user_id, created_date, updated_date, ingested_at) "
                "VALUES (%s,%s,%s,%s,1,%s,'TXN-SECRET-1',777,%s,%s,%s)",
                (next(pid), o, est, amount, deleted, created, updated or created, ingested or updated or created))


# prepaid: order for D(7) paid at D(10), payment synced recently
pay(order(MC, at(D(7), 12), updated=recent), MC, at(D(10), 15), 25, updated=recent)
# refunds: tickets from D(20) and D(12) refunded recently
for d in (20, 12):
    o = order(SHEP, at(D(d), 13))
    pay(o, SHEP, at(D(d), 13), 30)
    pay(o, SHEP, recent, -30)
# midnight crossing: ticket opened 23:50 D(6), paid 00:10 D(5), paid row updated recently
o = order(PAS, at(D(6), 23, 50), updated=recent)
pay(o, PAS, at(D(5), 0, 10), 18, updated=recent)
# void: Katy payment D(8) deleted recently
o = order(KATY, at(D(8), 11))
pay(o, KATY, at(D(8), 11), 22, deleted=True, updated=recent)
# old untouched day: nothing recent -> never selected
o = order(KATY, at(D(15), 11))
pay(o, KATY, at(D(15), 11), 22)
# payment updated in Revel BEFORE the window, but synced into our database recently
o = order(MC, at(D(9), 11))
pay(o, MC, at(D(9), 11), 40, updated=NOW - timedelta(hours=200), ingested=recent)

cfg = mcfg._merge(mcfg.DEFAULTS, {
    "monitor": {"release_dir": ROOT, "state_db": ":memory:"},
    "postgres": {"host_env": "DB_HOST", "port_env": "DB_PORT", "dbname_env": "DB_NAME"},
    "notify": {"channels": ["log"], "dry_run": True},
    "revel": {"historical_max_dates_per_run": 20}})

print("1. permissions (monitor role)")
c = mon_connect(cfg)


def attempt(sql):
    try:
        with c.cursor() as k:
            k.execute(sql)
            rows = k.fetchall()
            cols = [x.name for x in k.description]
        c.rollback()
        return "ok", cols, rows
    except psycopg2.Error as e:
        c.rollback()
        return type(e).__name__, None, None


st_, cols, _ = attempt("SELECT * FROM v_monitor_revel_financial_activity")
check("monitor reads the view", st_ == "ok", st_)
check("view columns are exactly store, type, two business dates, three timestamps",
      cols == ["establishment_id", "activity_type", "order_business_date", "payment_business_date",
               "created_at", "updated_at", "ingested_at"], cols)
check("monitor cannot read payments_v2", attempt("SELECT amount FROM payments_v2")[0] == "InsufficientPrivilege")
check("monitor cannot read orders_v2 customer/amount columns through this grant",
      attempt("SELECT customer_id, final_total FROM orders_v2")[0] == "InsufficientPrivilege")
w = attempt("INSERT INTO sync_state (resource) VALUES ('x')")[0]
check("monitor session cannot write", w in ("ReadOnlySqlTransaction", "InsufficientPrivilege"), w)
_, _, allrows = attempt("SELECT * FROM v_monitor_revel_financial_activity")
flat = repr(allrows)
check("no ids, amounts, tenders, users or transaction ids leak through the view",
      not any(x in flat for x in ("70000", "80000", "TXN-SECRET", "777", "4242", "12.34", "Decimal")))
c.close()

print("2. discovery SQL buckets by the Chicago business date")
ctx = engine.Context(cfg, Store(":memory:"), NOW, "data")
lookback = clock.closed_business_days(NOW, cfg["revel"]["lookback_days"])
newest = min(lookback) - timedelta(days=1)
oldest = TODAY - timedelta(days=35)
rows = revel.rows(ctx.pg(), revel._ACTIVITY_SQL, {"since": NOW - timedelta(hours=72),
                                                   "oldest": oldest, "newest": newest})
got = {(r["establishment_id"], r["activity_type"], r["order_business_date"], r["payment_business_date"])
       for r in rows}
check("prepaid: PAYMENT with order date D-7 and payment date D-10",
      (MC, "PAYMENT", D(7), D(10)) in got, got)
check("refunds: REFUND rows dated on the refund day against D-20 / D-12 tickets",
      (SHEP, "REFUND", D(20), recent.astimezone(CHICAGO).date()) in got
      and (SHEP, "REFUND", D(12), recent.astimezone(CHICAGO).date()) in got, got)
check("midnight: 00:10 Chicago payment lands on the NEXT business date (D-5), order on D-6",
      (PAS, "PAYMENT", D(6), D(5)) in got, got)
check("void: deleted payment is PAYMENT_DELETED on its day", (KATY, "PAYMENT_DELETED", D(8), D(8)) in got, got)
check("untouched old day absent", not any(r[2] == D(15) for r in got), got)
check("documented bound: a row whose SOURCE times are both older than the window is not discovered",
      not any(r[0] == MC and r[2] == D(9) for r in got), got)
ctx.close()

print("3. end to end through revel.historical_rechecks")


class FakeChatSql:
    RECON_TOLERANCE_PCT = 0.5

    @staticmethod
    def _ro_conn():
        raise AssertionError("not used: the fake verdict needs no session")

    def __init__(self):
        self.calls = []

    def revel_store_breakdown(self, s, e):
        self.calls.append(s)
        return {"stores": [{"establishment_id": x, "store_name": "S", "revel_status": "PASS",
                            "failure_category": None, "reconciliation_delta_pct_display": "+0.00%",
                            "failure_reasons": []} for x in (MC, SHEP, PAS, KATY)]}


cs = FakeChatSql()
stores = [{"id": x, "name": "S"} for x in (MC, SHEP, PAS, KATY)]
store = Store(":memory:")
ctx = engine.Context(cfg, store, NOW, "data")
res = revel.historical_rechecks(ctx, cs, cfg["revel"], 0.5, {}, stores, lookback)
engine.apply_results(store, cfg, res, NOW)
hist = {(r.store_id, r.business_date) for r in res if r.check == "sales_reconciliation"}
want = {(MC, D(7).isoformat()), (MC, D(10).isoformat()), (SHEP, D(20).isoformat()), (SHEP, D(12).isoformat()),
        (PAS, D(6).isoformat()), (PAS, D(5).isoformat()), (KATY, D(8).isoformat())}
refund_day = recent.astimezone(CHICAGO).date()
if refund_day <= newest:
    want.add((SHEP, refund_day.isoformat()))
check("exactly the touched older store-days are re-evaluated", hist == want, (sorted(hist), sorted(want)))
check("selection OK and no backlog", next(r for r in res if r.qualifier == "selection").state == OK
      and next(r for r in res if r.qualifier == "backlog").state == OK)
ctx.close()
n_calls = len(cs.calls)
ctx = engine.Context(cfg, store, NOW + timedelta(hours=1), "data")
res = revel.historical_rechecks(ctx, cs, cfg["revel"], 0.5, {}, stores, lookback)
check("repeat run with no new activity: nothing re-evaluated, no extra breakdown",
      not [r for r in res if r.check == "sales_reconciliation"] and len(cs.calls) == n_calls)
ctx.close()
# sync failing for Pasadena payments -> its days are not judged
cur.execute("UPDATE sync_state SET status='error' WHERE establishment_id=%s AND resource='payments_v2'", (PAS,))
cur.execute("UPDATE payments_v2 SET updated_date=%s WHERE establishment_id=%s", (NOW + timedelta(hours=1), PAS))
ctx = engine.Context(cfg, store, NOW + timedelta(hours=2), "data")
res = revel.historical_rechecks(ctx, cs, cfg["revel"], 0.5, {}, stores, lookback)
st = ctx.source_updates[revel.SRC_HIST_STATUS][1]
check("store with a failing payment sync is skipped and recorded, not judged",
      not [r for r in res if r.check == "sales_reconciliation" and r.store_id == PAS]
      and any(x["store_id"] == PAS for x in st["skipped_sync"]), st)
ctx.close()
cur.execute("UPDATE sync_state SET status='success' WHERE establishment_id=%s", (PAS,))
# view missing -> fail closed
cur.execute("DROP VIEW v_monitor_revel_financial_activity")
ctx = engine.Context(cfg, store, NOW + timedelta(hours=3), "data")
res = revel.historical_rechecks(ctx, cs, cfg["revel"], 0.5, {}, stores, lookback)
check("view missing (migration not applied) -> selection FAIL, nothing judged",
      [(r.qualifier, r.state) for r in res] == [("selection", FAIL)], [(r.qualifier, r.state) for r in res])
ctx.close()
cur.execute(MIG)
cur.execute(f"GRANT SELECT ON v_monitor_revel_financial_activity TO {mon}")
ctx = engine.Context(cfg, store, NOW + timedelta(hours=4), "data")
res = revel.historical_rechecks(ctx, cs, cfg["revel"], 0.5, {}, stores, lookback)
check("view restored -> selection OK again", next(r for r in res if r.qualifier == "selection").state == OK)
ctx.close()
with owner.cursor() as k:
    k.execute("SELECT count(*) FROM pg_stat_activity WHERE usename = %s", (mon,))
    check("every monitor connection released", k.fetchone()[0] == 0)

failed = [n for n, ok in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} passed" + (f"; FAILED: {failed}" if failed else ""))
sys.exit(1 if failed else 0)
