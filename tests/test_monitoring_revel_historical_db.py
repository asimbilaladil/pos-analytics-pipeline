#!/usr/bin/env python3
"""Revel change journal (migration 68) on a REAL but ISOLATED PostgreSQL.

Run (refuses unless DB_NAME ends in _test on a non-production port):
  DB_HOST=<socket dir> DB_PORT=55434 DB_NAME=monitor_test DB_USER=<owner> \\
  MONITOR_DB_USER=<monitor role> venv/bin/python tests/test_monitoring_revel_historical_db.py

Uses the REAL production DDL of orders_v2 / payments_v2 / order_items_v2
(tests/fixtures/revel_v2_schema.sql, schema only) and writes through the REAL
pipeline code: pipeline.upsert_orders / upsert_payments / upsert_order_items with
target="shadow_v2", rows built by pipeline.build_order_row and
sync_updated.build_payment_row -- the exact calls the daily sync and the
completeness repair (revel_completeness.py step 4) make. All records are SYNTHETIC.

Change-request scenarios proven here:
   1 newly inserted payment with old created/updated timestamps
   2 newly inserted order with old Revel timestamps
   3 unchanged payment refreshed by the sync (ingested_at moves; NO mark)
   4 unchanged order refreshed by the sync (ingested_at moves; NO mark)
   5 financially relevant payment change without a new Revel timestamp
   6 financially relevant order change without a new Revel timestamp
   7 Revel timestamp moving backward (no mark unless money changed)
   8 late-visible refund
   9 late-visible prepaid payment
  10 midnight-crossing payment
  11 completeness-sweep repair of an older payment (the sweep's write path)
  16 duplicate synchronization events
  18 monitoring view unavailable / trigger disabled (fail closed)
  19 partial ingestion failure (rolled-back writes leave no marks)
  24 nothing sensitive reaches the monitor or its API
plus: re-dated records mark both days, late / voided line items, payment before
its order, a failing mark never fails the writer (and is reported), monitor
permissions, end-to-end selection with the real journal.
"""
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import isolated_db  # noqa: E402

isolated_db.require_isolated()
import psycopg2  # noqa: E402

import pipeline as P  # noqa: E402
import sync_updated as SU  # noqa: E402
from monitoring import clock, engine, summary  # noqa: E402
from monitoring import config as mcfg  # noqa: E402
from monitoring.checks import revel  # noqa: E402
from monitoring.config import CHICAGO  # noqa: E402
from monitoring.model import FAIL, OK  # noqa: E402
from monitoring.pg import connect as mon_connect  # noqa: E402
from monitoring.store import Store, row_dict  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok)))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {str(detail)[:300]}" if not ok and detail else ""))


def connect_owner():
    return psycopg2.connect(host=os.environ["DB_HOST"], port=os.environ["DB_PORT"], dbname=os.environ["DB_NAME"],
                            user=os.environ["DB_USER"], password=os.environ.get("DB_PASS"))


NOW = datetime.now(timezone.utc)
TODAY = NOW.astimezone(CHICAGO).date()
mon = os.environ["MONITOR_DB_USER"]
owner = connect_owner()
owner.autocommit = True
cur = owner.cursor()
cur.execute("""DROP SCHEMA IF EXISTS public CASCADE; CREATE SCHEMA public;
CREATE TABLE establishments (id int PRIMARY KEY, name text, active bool DEFAULT true);
CREATE TABLE products (id bigint PRIMARY KEY);
CREATE TABLE dining_channels (id int PRIMARY KEY);
CREATE TABLE sync_state (establishment_id int, resource text, last_success_at timestamptz,
                         window_end timestamptz, status text, updated_at timestamptz);""")
cur.execute(open(os.path.join(ROOT, "tests", "fixtures", "revel_v2_schema.sql")).read())
MIG = open(os.path.join(ROOT, "migrations", "68_monitor_revel_financial_activity_view.sql")).read()
cur.execute(MIG)
cur.execute(MIG)
check("migration 68 applies on the real table DDL, and applies twice (repeatable)", True)
cur.execute("SELECT count(*) FROM revel_financial_change_marks")
check("seed on empty tables marks nothing", cur.fetchone()[0] == 0)

role_sql = "\n".join(l.split("--", 1)[0] for l in open(os.path.join(
    ROOT, "deploy", "monitoring", "proposed_monitor_role.sql")).read().splitlines())
view_grants = [" ".join(s.split()) for s in role_sql.split(";")
               if "v_monitor_revel_financial_activity" in s or "v_monitor_revel_change_tracking" in s]
check("the proposed role file grants SELECT on the two views only", view_grants ==
      ["GRANT SELECT ON v_monitor_revel_financial_activity, v_monitor_revel_change_tracking TO laynes_monitor"],
      view_grants)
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

W = connect_owner()          # the "sync" session (transactions, like the real pipeline)


def D(n):
    return TODAY - timedelta(days=n)


def local(day, hh, mm=0):
    """Revel's naive local (Chicago) timestamp string."""
    return f"{day.isoformat()}T{hh:02d}:{mm:02d}:00"


def rorder(i, created, total, updated=None, **kw):
    return {"id": i, "uuid": None, "created_date": created, "updated_date": updated or created,
            "final_total": total, "subtotal": total, "tax": 0, "closed": True, "deleted": False,
            "customer": "/resources/Customer/4242/", "notes": None, **kw}


def rpay(i, order_id, est, created, amount, updated=None, **kw):
    return {"id": i, "order": f"/resources/Order/{order_id}/", "establishment": f"/enterprise/Establishment/{est}/",
            "created_date": created, "updated_date": updated or created, "payment_date": created,
            "amount": amount, "tip": 0, "payment_type": 1, "transaction_id": "TXN-SECRET-42",
            "created_by": "/enterprise/User/777/", "refunded": False, "deleted": False, **kw}


def item_tuple(i, order_id, est, created, voided=False):
    d = {"id": i, "order_id": order_id, "establishment_id": est, "product_name": "Synthetic item",
         "quantity": 1, "price": 5, "pure_sales": 5, "created_date": created, "is_voided": voided,
         "deleted": False, "ingestion_date": TODAY}
    return tuple(d.get(c) for c in P.ITEM_COLS)


def sync(orders=(), pays=(), items=(), commit=True):
    """The exact write calls of sync_updated / revel_completeness (target shadow_v2)."""
    with W.cursor() as c:
        if orders:
            P.upsert_orders(c, [P.build_order_row(o, est, TODAY) for o, est in orders], target="shadow_v2")
        if pays:
            P.upsert_payments(c, [SU.build_payment_row(p, TODAY) for p in pays], target="shadow_v2")
        if items:
            P.upsert_order_items(c, list(items), target="shadow_v2")
    (W.commit if commit else W.rollback)()


def marks():
    cur.execute("SELECT establishment_id, activity_type, order_business_date, payment_business_date, change_count "
                "FROM revel_financial_change_marks")
    return {(e, t, od, pd): n for e, t, od, pd, n in cur.fetchall()}


def delta(fn):
    before = marks()
    fn()
    after = marks()
    return {k: after[k] - before.get(k, 0) for k in after if after[k] != before.get(k, 0)}


def ingested(table, i):
    cur.execute(f"SELECT ingested_at FROM {table} WHERE id = %s", (i,))
    return cur.fetchone()[0]


print("1-2. late-visible records with OLD Revel timestamps")
o_old = rorder(70_000_001, local(D(20), 12), 25.00)
d = delta(lambda: sync(orders=[(o_old, MC)]))
check("2: new order with 20-day-old created/updated -> ORDER_CHANGE on its business date",
      d == {(MC, "ORDER_CHANGE", D(20), None): 1}, d)
p_old = rpay(80_000_001, 70_000_001, MC, local(D(20), 12, 5), 25.00)
d = delta(lambda: sync(pays=[p_old]))
check("1: new payment with 20-day-old created/updated -> PAYMENT (order date, payment date)",
      d == {(MC, "PAYMENT", D(20), D(20)): 1}, d)

print("3-4. unchanged refreshes: ingested_at moves, the journal does not")
i0, j0 = ingested("payments_v2", 80_000_001), ingested("orders_v2", 70_000_001)
time.sleep(0.05)
d = delta(lambda: sync(orders=[(o_old, MC)], pays=[p_old]))
check("4+3: identical order and payment re-upserted -> NO mark", d == {}, d)
check("...while ingested_at was rewritten on both (ingested_at is NOT a change signal)",
      ingested("payments_v2", 80_000_001) > i0 and ingested("orders_v2", 70_000_001) > j0)
d = delta(lambda: sync(pays=[{**p_old, "transaction_status": "SETTLED", "updated_date": local(D(1), 9)}]))
check("3b: non-financial payment change with a NEW Revel updated_date -> NO mark", d == {}, d)
d = delta(lambda: sync(orders=[({**o_old, "notes": "synthetic note", "customer": "/resources/Customer/5/",
                                 "number_of_people": 3}, MC)]))
check("4b: non-financial order change (notes, customer, party size) -> NO mark", d == {}, d)

print("5-7. meaningful changes without (or with backward) Revel timestamps")
d = delta(lambda: sync(pays=[{**p_old, "amount": 27.50}]))
check("5: payment amount changed, updated_date unchanged -> PAYMENT mark",
      d == {(MC, "PAYMENT", D(20), D(20)): 1}, d)
d = delta(lambda: sync(orders=[({**o_old, "final_total": 27.50}, MC)]))
check("6: order final_total changed, updated_date unchanged -> ORDER_CHANGE mark",
      d == {(MC, "ORDER_CHANGE", D(20), None): 1}, d)
d = delta(lambda: sync(orders=[({**o_old, "final_total": 27.50, "updated_date": local(D(30), 1)}, MC)]))
check("7a: updated_date moved BACKWARD, nothing financial changed -> NO mark", d == {}, d)
d = delta(lambda: sync(pays=[{**p_old, "amount": 27.50, "deleted": True, "updated_date": local(D(30), 1)}]))
check("7b: updated_date moved backward AND the payment was voided -> PAYMENT_DELETED mark",
      d == {(MC, "PAYMENT_DELETED", D(20), D(20)): 1}, d)

print("8-10. late refund, late prepaid payment, midnight crossing")
o8 = rorder(70_000_008, local(D(15), 13), 30.00)
sync(orders=[(o8, SHEP)], pays=[rpay(80_000_080, 70_000_008, SHEP, local(D(15), 13, 2), 30.00)])
d = delta(lambda: sync(pays=[rpay(80_000_081, 70_000_008, SHEP, local(D(1), 10), -30.00)]))
check("8: refund recorded yesterday against a 15-day-old ticket -> REFUND (D-15, D-1)",
      d == {(SHEP, "REFUND", D(15), D(1)): 1}, d)
o9 = rorder(70_000_009, local(D(9), 11), 40.00)
sync(orders=[(o9, MC)])
d = delta(lambda: sync(pays=[rpay(80_000_090, 70_000_009, MC, local(D(12), 16), 40.00)]))
check("9: prepaid payment (D-12) for a D-9 order, visible only now -> PAYMENT (D-9, D-12)",
      d == {(MC, "PAYMENT", D(9), D(12)): 1}, d)
d = delta(lambda: sync(orders=[(rorder(70_000_010, local(D(6), 23, 50), 18.00), PAS)],
                       pays=[rpay(80_000_100, 70_000_010, PAS, local(D(5), 0, 10), 18.00)]))
check("10: 23:50 ticket paid at 00:10 Chicago -> order day D-6, payment day D-5",
      d == {(PAS, "ORDER_CHANGE", D(6), None): 1, (PAS, "PAYMENT", D(6), D(5)): 1}, d)

print("11. completeness-sweep repair of an older payment (revel_completeness step 4 write path)")
o11 = rorder(70_000_011, local(D(6), 12), 22.00)
sync(orders=[(o11, KATY)])


def sweep_repair():
    # revel_completeness.py step 4: one transaction, P.upsert_orders(P.build_order_row(..)) and
    # P.upsert_payments(S.build_payment_row(..)) with target=target, then commit.
    with W.cursor() as c:
        P.upsert_orders(c, [P.build_order_row(o11, KATY, TODAY)], target="shadow_v2")
        P.upsert_payments(c, [SU.build_payment_row(rpay(80_000_110, 70_000_011, KATY, local(D(6), 12, 3), 22.00),
                                                   TODAY)], target="shadow_v2")
    W.commit()


d = delta(sweep_repair)
check("missing D-6 payment repaired -> PAYMENT mark; the unchanged order re-upsert adds nothing",
      d == {(KATY, "PAYMENT", D(6), D(6)): 1}, d)

print("16. duplicate synchronization events")
d = delta(lambda: [sync(pays=[rpay(80_000_110, 70_000_011, KATY, local(D(6), 12, 3), 22.00)]) for _ in range(3)])
check("the same payment delivered three more times -> NO mark", d == {}, d)

print("19. partial ingestion failure")
d = delta(lambda: sync(orders=[(rorder(70_000_019, local(D(8), 9), 9.00), MC)],
                       pays=[rpay(80_000_190, 70_000_019, MC, local(D(8), 9, 1), 9.00)], commit=False))
check("a rolled-back sync transaction leaves no marks (journal is transactional with the data)", d == {}, d)
cur.execute("SELECT count(*) FROM orders_v2 WHERE id = 70000019")
check("...and no data", cur.fetchone()[0] == 0)


def half_failed():
    sync(orders=[(rorder(70_000_020, local(D(8), 9), 9.00), MC)])            # store A commits
    try:
        with W.cursor() as c:                                                 # store B fails mid-way
            P.upsert_orders(c, [P.build_order_row(rorder(70_000_021, local(D(8), 9), 9.00), SHEP, TODAY)],
                            target="shadow_v2")
            c.execute("SELECT 1/0")
    except psycopg2.Error:
        W.rollback()


d = delta(half_failed)
check("one store committed, the next failed: only the committed store-day is marked",
      d == {(MC, "ORDER_CHANGE", D(8), None): 1}, d)

print("re-dated records, line items, payment before order")
d = delta(lambda: sync(orders=[({**o8, "created_date": local(D(16), 22)}, SHEP)]))
check("order re-dated D-15 -> D-16 marks BOTH days",
      d == {(SHEP, "ORDER_CHANGE", D(15), None): 1, (SHEP, "ORDER_CHANGE", D(16), None): 1}, d)
sync(orders=[(o8, SHEP)])
d = delta(lambda: sync(items=[item_tuple(90_000_001, 70_000_008, SHEP, NOW - timedelta(days=15)),
                              item_tuple(90_000_002, 70_000_008, SHEP, NOW - timedelta(days=15))]))
check("late line items -> ITEM_CHANGE on the ORDER's business date (one aggregated mark per statement)",
      d == {(SHEP, "ITEM_CHANGE", D(15), None): 2}, d)
d = delta(lambda: sync(items=[item_tuple(90_000_001, 70_000_008, SHEP, NOW - timedelta(days=15))]))
check("unchanged item refresh -> NO mark", d == {}, d)
d = delta(lambda: sync(items=[item_tuple(90_000_001, 70_000_008, SHEP, NOW - timedelta(days=15), voided=True)]))
check("item voided later -> ITEM_CHANGE mark", d == {(SHEP, "ITEM_CHANGE", D(15), None): 1}, d)
d = delta(lambda: sync(pays=[rpay(80_000_300, 70_000_030, PAS, local(D(4), 8), 12.00)]))
check("payment arriving BEFORE its order -> marked on its payment date (order date unknown)",
      d == {(PAS, "PAYMENT", None, D(4)): 1}, d)
d = delta(lambda: sync(orders=[(rorder(70_000_030, local(D(5), 20), 12.00), PAS)]))
check("...and the order's later arrival marks the order's date", d == {(PAS, "ORDER_CHANGE", D(5), None): 1}, d)

print("a failing mark never fails the writer, and is reported")
cur.execute("ALTER TABLE revel_financial_change_marks ADD CONSTRAINT synthetic_break CHECK (change_count < 0) NOT VALID")
try:
    sync(orders=[(rorder(70_000_040, local(D(3), 9), 5.00), KATY)])
    writer_ok = True
except psycopg2.Error:
    W.rollback()
    writer_ok = False
cur.execute("ALTER TABLE revel_financial_change_marks DROP CONSTRAINT synthetic_break")
cur.execute("SELECT count(*) FROM orders_v2 WHERE id = 70000040")
check("the sync's write commits even though the mark failed", writer_ok and cur.fetchone()[0] == 1)
cur.execute("SELECT table_name, sqlstate FROM revel_financial_change_mark_errors")
errs = cur.fetchall()
check("the failure is recorded (table + SQLSTATE only)", errs == [("orders_v2", "23514")], errs)

print("permissions (monitor role)")
c = mon_connect(mcfg._merge(mcfg.DEFAULTS, {"postgres": {"host_env": "DB_HOST", "port_env": "DB_PORT",
                                                          "dbname_env": "DB_NAME"}}))


def attempt(sql):
    try:
        with c.cursor() as k:
            k.execute(sql)
            rows_ = k.fetchall()
            cols_ = [x.name for x in k.description]
        c.rollback()
        return "ok", cols_, rows_
    except psycopg2.Error as e:
        c.rollback()
        return type(e).__name__, None, None


st_, cols, view_rows = attempt("SELECT * FROM v_monitor_revel_financial_activity")
check("monitor reads the activity view: store, type, two dates, first/last change, count",
      st_ == "ok" and cols == ["establishment_id", "activity_type", "order_business_date", "payment_business_date",
                               "first_changed_at", "last_changed_at", "change_count"], (st_, cols))
st_, _, trk = attempt("SELECT * FROM v_monitor_revel_change_tracking")
check("monitor reads tracking health: 9 of 9 triggers, 1 mark failure in 7 days",
      st_ == "ok" and trk[0][0] == 9 and trk[0][1] == 9 and trk[0][2] == 1, trk)
for t in ("revel_financial_change_marks", "revel_financial_change_mark_errors", "payments_v2", "orders_v2",
          "order_items_v2"):
    check(f"monitor cannot read {t}", attempt(f"SELECT * FROM {t}")[0] == "InsufficientPrivilege")
w_ = attempt("INSERT INTO sync_state (resource) VALUES ('x')")[0]
check("monitor session cannot write", w_ in ("ReadOnlySqlTransaction", "InsufficientPrivilege"), w_)
flat = repr(view_rows)
check("no ids, amounts, users, customers or transaction ids in what the monitor can read",
      not any(x in flat for x in ("70000", "80000", "TXN-SECRET", "777", "4242", "Decimal")), flat[:200])
c.close()

print("end to end: the monitor selects exactly the changed older store-days")
cfg = mcfg._merge(mcfg.DEFAULTS, {
    "monitor": {"release_dir": ROOT, "state_db": ":memory:"},
    "postgres": {"host_env": "DB_HOST", "port_env": "DB_PORT", "dbname_env": "DB_NAME"},
    "notify": {"channels": ["log"], "dry_run": True},
    "revel": {"historical_max_dates_per_run": 30}})
cur.execute("DELETE FROM revel_financial_change_mark_errors")


class FakeChatSql:
    RECON_TOLERANCE_PCT = 0.5

    @staticmethod
    def _ro_conn():
        raise AssertionError("not used: the fake verdict needs no session")

    def __init__(self):
        self.calls = []

    def revel_store_breakdown(self, s, e):
        self.calls.append(s)
        st = "FAIL" if s == D(15).isoformat() else "PASS"
        return {"stores": [{"establishment_id": x, "store_name": "S", "revel_status": st,
                            "failure_category": "payment_timing" if st == "FAIL" else None,
                            "reconciliation_delta_pct_display": "-1.00%" if st == "FAIL" else "+0.00%",
                            "failure_reasons": []} for x in (MC, SHEP, PAS, KATY)]}


stores = [{"id": x, "name": f"Store {x}"} for x in (MC, SHEP, PAS, KATY)]
store = Store(":memory:")
cs = FakeChatSql()


def monitor_run(at):
    ctx = engine.Context(cfg, store, at, "data")
    rcfg = cfg["revel"]
    regular = revel.days_to_check(ctx, rcfg)
    disc = revel.HistoricalDiscovery(ctx, rcfg, regular)
    res = revel.historical_rechecks(ctx, cs, rcfg, 0.5, {}, stores, regular, disc)
    store.begin()
    engine.apply_results(store, cfg, res, at)
    for w in ctx.store_writes:
        w(store)
    for src, (ts, detail) in ctx.source_updates.items():
        store.set_source_status(src, ts, detail, at)
    store.commit()
    ctx.close()
    return res


res = monitor_run(NOW)
got = {(r.store_id, r.business_date) for r in res if r.check == "sales_reconciliation"}
lookback = clock.closed_business_days(NOW, cfg["revel"]["lookback_days"])
want = {(e, d_.isoformat()) for (e, t, od, pd) in marks() for d_ in (od, pd)
        if d_ is not None and TODAY - timedelta(days=35) <= d_ < min(lookback)}
check("every changed older store-day is evaluated, nothing else", got == want, (sorted(got), sorted(want)))
check("journal readable and complete -> selection OK",
      next(r for r in res if r.qualifier == "selection").state == OK)
check("refund-affected D-15 fails (never accepted) and opens a new incident",
      any(r.state == FAIL and r.business_date == D(15).isoformat() for r in res)
      and store.active_incident(f"revel:sales_reconciliation:{SHEP}:{D(15).isoformat()}") is not None)
n = len(cs.calls)
res = monitor_run(NOW + timedelta(hours=1))
check("repeat run: nothing re-evaluated (idempotent)",
      not [r for r in res if r.check == "sales_reconciliation"] and len(cs.calls) == n)
sync(pays=[rpay(80_000_400, 70_000_009, MC, local(D(9), 11, 5), 2.00)])        # new evidence for D-9
res = monitor_run(NOW + timedelta(hours=2))
check("new evidence -> exactly that store-day re-evaluated",
      {(r.store_id, r.business_date) for r in res if r.check == "sales_reconciliation"} == {(MC, D(9).isoformat())})
sync(pays=[rpay(80_000_401, 70_000_009, MC, local(D(9), 11, 6), 3.00)])
for est in (MC, SHEP, PAS, KATY):
    cur.execute("UPDATE sync_state SET last_success_at = %s WHERE establishment_id = %s",
                (NOW + timedelta(days=4) - timedelta(hours=2), est))
res = monitor_run(NOW + timedelta(days=4))
got4 = {(r.store_id, r.business_date) for r in res if r.check == "sales_reconciliation"}
# (this harness runs no regular pass, so days that rolled out of the regular window since
# NOW were never evaluated and are pending too -- correct; previously evaluated days are not)
check("evidence days old is still found (no discovery time window); evaluated days are not repeated",
      (MC, D(9).isoformat()) in got4 and not (got4 & (got - {(MC, D(9).isoformat())})), (sorted(got4), sorted(got)))
payload = json.dumps({"overview": summary.overview(store, NOW, cfg),
                      "incidents": [row_dict(x) for x in store.history(100, None, None)]}, default=str)
leaks = [x for x in ("70000", "80000", "90000", "TXN-SECRET", "/User/777", "4242") if x in payload]
check("24: monitoring API payloads carry no synthetic ids, transaction ids, users or customers", leaks == [], leaks)

print("18. view unavailable / trigger disabled -> fail closed")
cur.execute("DROP VIEW v_monitor_revel_financial_activity")
res = monitor_run(NOW + timedelta(days=4, hours=1))
check("view missing -> selection FAIL, nothing judged",
      [(r.qualifier, r.state) for r in res] == [("selection", FAIL)], [(r.qualifier, r.state) for r in res])
cur.execute(MIG)
cur.execute(f"GRANT SELECT ON v_monitor_revel_financial_activity, v_monitor_revel_change_tracking TO {mon}")
cur.execute("ALTER TABLE payments_v2 DISABLE TRIGGER trg_revel_fin_mark_upd")
res = monitor_run(NOW + timedelta(days=4, hours=2))
sel = next(r for r in res if r.qualifier == "selection")
check("a disabled trigger -> selection FAIL 'tracking incomplete' (8 of 9)",
      sel.state == FAIL and sel.category == "historical_tracking_incomplete" and "8 of 9" in sel.actual, sel.actual)
cur.execute("ALTER TABLE payments_v2 ENABLE TRIGGER trg_revel_fin_mark_upd")
res = monitor_run(NOW + timedelta(days=4, hours=3))
check("re-enabled -> selection OK", next(r for r in res if r.qualifier == "selection").state == OK)

W.close()
with owner.cursor() as k:
    k.execute("SELECT count(*) FROM pg_stat_activity WHERE usename = %s", (mon,))
    check("every monitor connection released", k.fetchone()[0] == 0)

failed = [n for n, ok in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} passed" + (f"; FAILED: {failed}" if failed else ""))
sys.exit(1 if failed else 0)
