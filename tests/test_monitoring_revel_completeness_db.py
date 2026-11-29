#!/usr/bin/env python3
"""revel.completeness on a REAL but ISOLATED PostgreSQL, as the monitor role.

Run (refuses unless DB_NAME ends in _test on a non-production port):
  DB_HOST=<socket dir> DB_PORT=55434 DB_NAME=monitor_test DB_USER=<owner> \\
  MONITOR_DB_USER=<monitor role> venv/bin/python tests/test_monitoring_revel_completeness_db.py

Proves (brief case 18, "monitoring database permission restrictions"):
  * migrations 66 + 67 apply on PostgreSQL and 67 is repeatable;
  * with exactly the grant in deploy/monitoring/proposed_monitor_role.sql, the
    monitor can read v_monitor_revel_completeness and NOTHING underneath it:
    not revel_completeness_sweeps, not the repaired/pending/unresolved id arrays,
    not the details JSON, not payments; and it cannot write;
  * revel.completeness classifies real rows correctly through that view.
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

from monitoring import config as mcfg  # noqa: E402
from monitoring import engine  # noqa: E402
from monitoring.checks import revel  # noqa: E402
from monitoring.pg import connect as mon_connect  # noqa: E402
from monitoring.store import Store  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok)))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {str(detail)[:300]}" if not ok and detail else ""))


NOW = datetime.now(timezone.utc)
mon = os.environ["MONITOR_DB_USER"]
owner = psycopg2.connect(host=os.environ["DB_HOST"], port=os.environ["DB_PORT"], dbname=os.environ["DB_NAME"],
                         user=os.environ["DB_USER"], password=os.environ.get("DB_PASS"))
owner.autocommit = True
cur = owner.cursor()
cur.execute("DROP SCHEMA IF EXISTS public CASCADE; CREATE SCHEMA public;"
            "CREATE TABLE establishments (id int PRIMARY KEY, name text, active bool DEFAULT true);"
            "CREATE TABLE payments_v2 (id bigint PRIMARY KEY, amount numeric);")
mig = lambda n: open(os.path.join(ROOT, "migrations", n)).read()  # noqa: E731
cur.execute(mig("66_revel_completeness_sweep.sql"))
cur.execute(mig("67_monitor_revel_completeness_view.sql"))
cur.execute(mig("67_monitor_revel_completeness_view.sql"))          # repeatable
check("migrations 66 + 67 apply; 67 applies twice", True)
# The monitor role's grant for this view, exactly as proposed (role name substituted).
role_sql = "\n".join(l.split("--", 1)[0] for l in open(os.path.join(
    ROOT, "deploy", "monitoring", "proposed_monitor_role.sql")).read().splitlines())
view_grants = [" ".join(s.split()) for s in role_sql.split(";") if "v_monitor_revel_completeness" in s]
check("the proposed role file grants SELECT on the view only", view_grants ==
      ["GRANT SELECT ON v_monitor_revel_completeness TO laynes_monitor"], view_grants)
cur.execute(f"GRANT USAGE ON SCHEMA public TO {mon}")
cur.execute(f"GRANT SELECT ON establishments TO {mon}")
for g in view_grants:
    cur.execute(g.replace("laynes_monitor", mon))
cur.execute(f"ALTER ROLE {mon} SET default_transaction_read_only = on")
cur.execute("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC")

STORES = [(6, "LCF Katy"), (7, "LCF Ella"), (15, "LCF Shepherd"), (26, "LCF Nederland"), (40, "LCF Rosenberg"),
          (54, "LCF Cypress")]
cur.executemany("INSERT INTO establishments (id, name) VALUES (%s, %s)", STORES)


def sweep(est, status, hours, run, *, orders=(), pays=(), pending=(), details="{}", error=None):
    t = NOW - timedelta(hours=hours)
    cur.execute("""INSERT INTO revel_completeness_sweeps (run_id, establishment_id, target, window_start,
                   window_end, status, started_at, updated_at, finished_at, repaired_order_ids,
                   repaired_payment_ids, pending_dependent_order_ids, details, error, source_orders,
                   local_orders, source_payments, local_payments, orders_missing, orders_stale,
                   payments_missing, payments_stale)
                   VALUES (%s,%s,'shadow_v2',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,10,10,5,5,%s,0,0,0)""",
                (run, est, t - timedelta(days=7), t, status, t, t, t, list(orders), list(pays), list(pending),
                 details, error, len(orders)))


sweep(6, "VERIFIED", 1, "run-today")
sweep(7, "VERIFIED", 1, "run-today")
sweep(7, "VERIFIED", 25, "run-yesterday")
sweep(15, "VERIFIED", 1, "run-today")
sweep(15, "PARTIAL", 25, "run-yesterday", orders=[19686139], pending=[19686139], error="items: HTTP 502")
sweep(26, "VERIFIED", 30, "run-old")                                # stale
sweep(40, "VERIFIED", 1, "run-today", orders=[19686449, 19686621], pays=[11471669],
      details='{"verification": {"source": "this run\'s complete fetch"}}')
# 54 Cypress: no sweep at all.
cur.execute("INSERT INTO revel_completeness_sweeps (run_id, establishment_id, target, status) "
            "VALUES ('prod-target', 6, 'production', 'NEEDS_REVIEW')")   # other target: must be ignored

cfg = mcfg._merge(mcfg.DEFAULTS, {
    "monitor": {"release_dir": ROOT, "state_db": ":memory:"},
    "postgres": {"host_env": "DB_HOST", "port_env": "DB_PORT", "dbname_env": "DB_NAME"},
    "notify": {"channels": ["log"], "dry_run": True}})

print("1. permissions (monitor role)")
c = mon_connect(cfg)


def attempt(sql):
    try:
        with c.cursor() as k:
            k.execute(sql)
            k.fetchall()
        c.rollback()
        return "ok"
    except psycopg2.Error as e:
        c.rollback()
        return type(e).__name__


check("monitor reads the view", attempt("SELECT * FROM v_monitor_revel_completeness") == "ok")
check("monitor cannot read revel_completeness_sweeps itself",
      attempt("SELECT * FROM revel_completeness_sweeps") == "InsufficientPrivilege")
check("the view does not expose the repaired id arrays",
      attempt("SELECT repaired_order_ids FROM v_monitor_revel_completeness") == "UndefinedColumn")
check("the view does not expose the details JSON",
      attempt("SELECT details FROM v_monitor_revel_completeness") == "UndefinedColumn")
check("monitor cannot read payments", attempt("SELECT * FROM payments_v2") == "InsufficientPrivilege")
check("monitor cannot write the view or the table (read-only session, no write grant)",
      attempt("UPDATE revel_completeness_sweeps SET status = 'VERIFIED'") in ("ReadOnlySqlTransaction", "InsufficientPrivilege")
      and attempt("DELETE FROM v_monitor_revel_completeness") in ("ReadOnlySqlTransaction", "InsufficientPrivilege"))
with c.cursor() as k:
    k.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'v_monitor_revel_completeness'")
    cols = {r[0] for r in k.fetchall()}
c.rollback()
c.close()
check("view columns are statuses, counts, timestamps only",
      not cols & {"repaired_order_ids", "repaired_payment_ids", "pending_dependent_order_ids",
                  "unresolved_payment_ids", "details", "local_only_order_ids", "local_only_payment_ids"}
      and {"status", "orders_repaired", "payments_repaired", "pending_dependents"} <= cols, sorted(cols))
cur.execute("SELECT grantee, privilege_type FROM information_schema.role_table_grants "
            "WHERE table_name = 'revel_completeness_sweeps' AND grantee = %s", (mon,))
check("no table-level privilege on revel_completeness_sweeps for the monitor", cur.fetchall() == [])

print("2. revel.completeness through the view")
ctx = engine.Context(cfg, Store(":memory:"), NOW, "data")
out = {r.store_id: r for r in revel.completeness(ctx)}
det = ctx.source_updates["revel_completeness"][1]["stores"]
ctx.close()
check("VERIFIED today -> OK / VERIFIED", out[6].state == "OK" and det["6"]["status"] == "VERIFIED")
check("a 'production'-target row is ignored by the view", det["6"]["raw_status"] == "VERIFIED")
check("earlier PARTIAL not verified by today's VERIFIED -> PARTIAL WARNING incident",
      out[15].state == "FAIL" and out[15].severity == "WARNING" and det["15"]["status"] == "PARTIAL"
      and det["15"]["pending_repairs"] == 1, det["15"])
check("latest VERIFIED 30 h old -> NOT VERIFIED (stale), no incident",
      det["26"]["status"] == "NOT_VERIFIED" and out[26].state == "PENDING")
check("repairs with verification evidence -> REPAIRED_VERIFIED with counts 2 orders / 1 payment",
      det["40"]["status"] == "REPAIRED_VERIFIED" and det["40"]["orders_repaired"] == 2
      and det["40"]["payments_repaired"] == 1 and out[40].state == "OK", det["40"])
check("no sweep at all -> NOT VERIFIED", det["54"]["status"] == "NOT_VERIFIED" and out[54].state == "PENDING")
check("Ella: VERIFIED with last_verified_at", det["7"]["status"] == "VERIFIED" and det["7"]["last_verified_at"])

print("3. evidence unavailable (view dropped)")
cur.execute("DROP VIEW v_monitor_revel_completeness")
ctx = engine.Context(cfg, Store(":memory:"), NOW, "data")
out = revel.completeness(ctx)
st = ctx.source_updates["revel_completeness"][1]
ctx.close()
check("no crash; every store NOT VERIFIED (PENDING), marked unavailable",
      all(r.state == "PENDING" for r in out) and st["available"] is False and "UndefinedTable" in st["reason"], st)

owner.close()
passed = sum(1 for _, ok in results if ok)
print(f"\n{passed}/{len(results)} passed")
sys.exit(0 if passed == len(results) else 1)
