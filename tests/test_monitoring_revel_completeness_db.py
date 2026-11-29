#!/usr/bin/env python3
"""revel.completeness on a REAL but ISOLATED PostgreSQL, as the monitor role.

Run (refuses unless DB_NAME ends in _test on a non-production port):
  DB_HOST=<socket dir> DB_PORT=55434 DB_NAME=monitor_test DB_USER=<owner> \\
  MONITOR_DB_USER=<monitor role> venv/bin/python tests/test_monitoring_revel_completeness_db.py

Proves (brief case 18, "monitoring database permission restrictions", and the
PR #53 security review: no raw sweep error text reaches the monitor or its API):
  * migrations 66 + 67 apply on PostgreSQL and 67 is repeatable;
  * with exactly the grant in deploy/monitoring/proposed_monitor_role.sql, the
    monitor can read v_monitor_revel_completeness and NOTHING underneath it:
    not revel_completeness_sweeps, not the repaired/pending/unresolved id arrays,
    not the details JSON, not payments; and it cannot write;
  * revel.completeness classifies real rows correctly through that view;
  * synthetic sensitive text planted in the protected table's `error` and
    `details` (payment/order ids, a SQL exception with a fake password, a raw
    source response with a fake bearer token) never appears in the monitor
    store, its incidents, notifications, or any monitoring API response, while
    the static operator explanations, counts and severities still do.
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
check("2 monitor cannot read revel_completeness_sweeps itself",
      attempt("SELECT * FROM revel_completeness_sweeps") == "InsufficientPrivilege")
check("4 the view does not expose the repaired id arrays",
      attempt("SELECT repaired_order_ids FROM v_monitor_revel_completeness") == "UndefinedColumn")
check("3 the view does not expose the details JSON (audit events)",
      attempt("SELECT details FROM v_monitor_revel_completeness") == "UndefinedColumn")
check("1b selecting error through the view fails (no such column)",
      attempt("SELECT error FROM v_monitor_revel_completeness") == "UndefinedColumn")
check("3b the monitor cannot read the events JSON from the table either",
      attempt("SELECT details->'events' FROM revel_completeness_sweeps") == "InsufficientPrivilege")
check("4b the monitor cannot read the unresolved/pending id arrays from the table",
      attempt("SELECT unresolved_payment_ids, pending_dependent_order_ids FROM revel_completeness_sweeps")
      == "InsufficientPrivilege")
with c.cursor() as k:
    k.execute("SELECT DISTINCT reason_code FROM v_monitor_revel_completeness")
    codes = {r[0] for r in k.fetchall()}
c.rollback()
check("reason_code values are from the allowlist only", codes <= set(revel.REASON_CODES), codes)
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
                  "unresolved_payment_ids", "details", "local_only_order_ids", "local_only_payment_ids", "error"}
      and {"status", "orders_repaired", "payments_repaired", "pending_dependents", "reason_code"} <= cols, sorted(cols))
check("1 the view has no raw error column", "error" not in cols)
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

print("3. sensitive raw errors never reach the monitor, its store, incidents, notifications or API")
SECRETS = ["11433668", "19498515", "19686139", "FAKE-hunter2-pw", "FAKE-BEARER-tok-77", "UniqueViolation",
           "duplicate key value", "payments_v2_pkey", '"objects": [', "Authorization:"]
cur.execute("DELETE FROM revel_completeness_sweeps")
LEAKY = {
    15: ("PARTIAL", "items: HTTP 502 for order 19686139 payment 11433668: <html>proxy error</html>",
         '{"events": [{"reasons": ["order 19686139 missing locally"]}]}', [19686139], [], [19686139]),
    6: ("SOURCE_INCOMPLETE", 'orders: HTTP 500 {"objects": [{"id": 19498515}], "Authorization: Bearer FAKE-BEARER-tok-77"}',
        '{"events": [{"reasons": ["Authorization: Bearer FAKE-BEARER-tok-77"]}]}', [], [], []),
    54: ("NEEDS_REVIEW", "payment(s) whose order cannot be resolved (not written): [11433668]",
         '{"events": [{"reasons": ["payment 11433668: linked order could not be resolved"]}]}', [], [11433668], []),
    26: ("RETRY_EXHAUSTED", "psycopg2.errors.UniqueViolation: duplicate key value violates unique constraint "
         '"payments_v2_pkey" DETAIL: Key (id)=(11433668) already exists. dsn password=FAKE-hunter2-pw',
         '{"events": []}', [19498515], [], [19498515]),
    7: ("BLOCKED_MASS_DIFFERENCE", "2500 differences > 200 (order 19498515)", '{}', [], [], []),
}
for est, (st_, err, det, rep, unresolved, pend) in LEAKY.items():
    t = NOW - timedelta(hours=1)
    cur.execute("""INSERT INTO revel_completeness_sweeps (run_id, establishment_id, target, window_start, window_end,
                   status, started_at, updated_at, finished_at, repaired_order_ids, unresolved_payment_ids,
                   pending_dependent_order_ids, details, error)
                   VALUES ('run-leak', %s, 'shadow_v2', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s)""",
                (est, t, t, st_, t, t, t, rep, unresolved, pend, det, err))
cur.execute("SELECT count(*) FROM revel_completeness_sweeps WHERE error LIKE '%FAKE-hunter2-pw%'")
check("fixture: the protected table really holds the sensitive raw error", cur.fetchone()[0] == 1)

import json  # noqa: E402
import tempfile  # noqa: E402
from monitoring import summary  # noqa: E402
from monitoring.engine import apply_results, enqueue_events  # noqa: E402
os.environ.setdefault("LAYNES_MONITOR_CONFIG", "/nonexistent")
from backend import monitoring_api as MA  # noqa: E402

state_db = os.path.join(tempfile.mkdtemp(prefix="mon-leak-"), "monitor.db")
store = Store(state_db)
ctx = engine.Context(cfg, store, NOW, "data")
res = revel.completeness(ctx)
store.begin()
events = apply_results(store, cfg, res, NOW)
for source, (ts, detail) in ctx.source_updates.items():
    store.set_source_status(source, ts, detail, NOW)
enqueue_events(store, cfg, events, NOW)
store.commit()
ctx.close()
by = {r.store_id: r for r in res}
check("8 PARTIAL keeps a useful static explanation (and the pending count), but no ids",
      "not fully verified" in by[15].actual and "1 repaired order(s) awaiting verification" in by[15].actual
      and "19686139" not in by[15].actual, by[15].actual)
check("9 SOURCE_INCOMPLETE keeps a useful static explanation",
      "could not be proven complete" in by[6].actual, by[6].actual)
check("10 NEEDS_REVIEW stays HIGH, with the count but not the id",
      by[54].severity == "HIGH" and "1 payment(s) whose order could not be resolved" in by[54].actual
      and "11433668" not in by[54].actual, by[54].actual)
check("11 RETRY_EXHAUSTED stays HIGH with its explanation",
      by[26].severity == "HIGH" and "retries are exhausted" in by[26].actual, by[26].actual)
check("BLOCKED_MASS_DIFFERENCE: HIGH, 'safety threshold' explanation, category completeness_blocked",
      by[7].severity == "HIGH" and "safety threshold" in by[7].actual and by[7].category == "completeness_blocked")
store.close()
MA._cfg = lambda: {**cfg, "monitor": {**cfg["monitor"], "state_db": state_db}}
dumps = lambda x: json.dumps(x, default=str)  # noqa: E731
ov = MA.overview()
inc_list = MA.incidents(status=None, source=None, limit=200)
details = [MA.incident(i["id"]) for i in inc_list]
notes = MA.notifications(limit=50)
ro = Store.open_readonly(state_db)
raw_store = dumps([[tuple(r) for r in ro.db.execute(f"SELECT * FROM {t}")] for t in
                   ("incidents", "incident_events", "latest_results", "source_status", "notifications")])
ro.close()
for label, blob in (("monitor store (all tables)", raw_store), ("API /overview", dumps(ov)),
                    ("API /incidents", dumps(inc_list)), ("API /incidents/{id}", dumps(details)),
                    ("API /notifications", dumps(notes))):
    hits = [x for x in SECRETS if x in blob]
    check(f"5/6/7 no payment/order id, SQL exception text or fake credential in {label}", not hits, hits)
check("the API still explains each store (static reasons present in the overview)",
      "could not be proven complete" in dumps(ov) and "manual investigation" in dumps(ov)
      and len(inc_list) == 5 and len(notes) >= 1, (len(inc_list), len(notes)))
check("run id and aggregate counts remain available for diagnostics",
      '"run_id": "run-leak"' in dumps(ov) and '"orders_repaired": 1' in dumps(ov))

print("4. evidence unavailable (view dropped)")
cur.execute("DROP VIEW v_monitor_revel_completeness")
ctx = engine.Context(cfg, Store(":memory:"), NOW, "data")
out = revel.completeness(ctx)
st = ctx.source_updates["revel_completeness"][1]
ctx.close()
check("no crash; every store NOT VERIFIED (PENDING), marked unavailable with a fixed sentence (no DB message)",
      all(r.state == "PENDING" for r in out) and st["available"] is False
      and st["reason"] == "Completeness evidence unavailable (view or monitor grant missing).", st)

owner.close()
passed = sum(1 for _, ok in results if ok)
print(f"\n{passed}/{len(results)} passed")
sys.exit(0 if passed == len(results) else 1)
