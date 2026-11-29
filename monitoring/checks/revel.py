"""Revel POS: sync freshness and per-store daily sales reconciliation.

Reconciliation is NOT reimplemented here. It calls chat_sql.revel_store_breakdown
-- the function AI Chat uses for its per-store verdict -- so the monitor reports
exactly the store-days AI Chat refuses, with the same ±RECON_TOLERANCE_PCT and the
same failure categories. The monitor only adds:
  * readiness: business day D is judged only after revel-daily-sync on D+1;
  * severity: payment timing (payments dated another day) and open/unpaid
    tickets are real but are NOT data corruption, so they are WARNING, while an
    unexplained mismatch, missing days or stale data are HIGH;
  * a network roll-up when most stores fail at once (a sync failure, CRITICAL).
"""
from __future__ import annotations

import sys
import threading
from contextlib import contextmanager
from datetime import date, timedelta

from .. import clock
from ..config import closure_label
from ..model import (ACCEPTED, CRITICAL, FAIL, HIGH, OK, PENDING, SRC_REVEL, WARNING,
                     CheckResult)
from ..pg import rows
from . import closures

_PATCH_LOCK = threading.Lock()
CHECK_SYNC = "sync_freshness"
CHECK_RECON = "sales_reconciliation"
CHECK_NETWORK = "network_reconciliation"

_SYNC_SQL = """
SELECT e.id AS establishment_id, e.name AS store_name, s.resource,
       s.last_success_at, s.window_end, s.status, s.updated_at AS last_attempt_at
FROM establishments e
LEFT JOIN sync_state s ON s.establishment_id = e.id
                      AND s.resource IN ('orders_v2', 'payments_v2')
WHERE e.active
ORDER BY e.id, s.resource
"""

# Open (not closed) REAL tickets with money still due, for one store-day. Read
# through the analytics view; no customer fields are selected.
_OPEN_TICKETS_SQL = """
SELECT COUNT(*) AS open_tickets,
       COALESCE(ROUND(SUM(c.final_total - COALESCE(ps.payment_amount_total, 0)), 2), 0) AS open_due
FROM v_orders_classified c
LEFT JOIN v_order_payment_summary ps ON ps.order_id = c.id
WHERE c.establishment_id = %(est)s AND c.business_date = %(d)s AND c.txn_class = 'REAL'
  AND c.closed IS NOT TRUE
  AND c.final_total - COALESCE(ps.payment_amount_total, 0) > 0.005
"""


def _chat_sql(ctx):
    rel = ctx.cfg["monitor"]["release_dir"]
    if rel not in sys.path:
        sys.path.insert(0, rel)
    import chat_sql  # noqa: E402  (the production reconciliation, imported not copied)
    return chat_sql


@contextmanager
def monitor_connection(ctx, C):
    """Run chat_sql's reconciliation on a connection the MONITOR controls.

    chat_sql.revel_store_breakdown opens its own connection through
    chat_sql._ro_conn() (DB_RO_USER, no connect/lock timeout) and closes it in a
    finally. For the monitor's process only, _ro_conn is pointed at
    monitoring.pg.connect for the duration of the call, so the SAME SQL and the
    SAME verdict code run on a session that is:
      * the monitor role (laynes_monitor), not the analytics role;
      * read-only on the server (default_transaction_read_only=on, verified
        before the first query; refused otherwise);
      * bounded: connect_timeout, lock_timeout, idle_in_transaction timeout,
        and statement_timeout (chat_sql then lowers it to its own 15 s);
      * opened and closed per call (chat_sql's finally closes it; the wrapper
        below also closes it if chat_sql never reached its finally).
    chat_sql itself is not modified. Checks RUN only in the monitor's own process
    (laynes-monitor-*.service, via engine.run_tier). laynes-api imports the
    check registry only for metadata (names, tiers, sources) to compute the
    dashboard states; it never calls engine.run_tier or a check function
    (asserted by tests), so this swap can never happen inside AI Chat's process.
    """
    opened = []

    def factory():
        conn = ctx.monitor_pg_connect()
        opened.append(conn)
        return conn

    with _PATCH_LOCK:
        orig = C._ro_conn
        C._ro_conn = factory
        try:
            yield
        finally:
            C._ro_conn = orig
            for conn in opened:
                if not getattr(conn, "closed", True):
                    try:
                        conn.close()
                    except Exception:  # noqa: BLE001
                        pass


def freshness(ctx) -> list[CheckResult]:
    cfg = ctx.cfg["revel"]
    max_age = timedelta(hours=cfg["sync_max_age_hours"])
    accepted = {int(k): v for k, v in cfg["accepted_stores"].items()}
    by_store: dict[int, dict] = {}
    for r in rows(ctx.pg(), _SYNC_SQL):
        s = by_store.setdefault(r["establishment_id"], {"name": r["store_name"], "res": {}})
        if r["resource"]:
            s["res"][r["resource"]] = r
    out, newest, oldest = [], None, None
    for est, s in sorted(by_store.items()):
        problems, ev = [], {}
        for res in ("orders_v2", "payments_v2"):
            r = s["res"].get(res)
            if r is None or r["last_success_at"] is None:
                problems.append(f"{res}: never synced")
                continue
            age = ctx.now - r["last_success_at"]
            ev[res] = {"last_success_at": r["last_success_at"].isoformat(),
                       "age_hours": round(age.total_seconds() / 3600, 1), "status": r["status"]}
            newest = max(newest or r["last_success_at"], r["last_success_at"])
            oldest = min(oldest or r["last_success_at"], r["last_success_at"])
            if age > max_age:
                problems.append(f"{res} last synced {age.total_seconds() / 3600:.0f}h ago")
            if (r["status"] or "").lower() not in ("success", "ok"):
                problems.append(f"{res} sync status {r['status']!r}")
        base = dict(source=SRC_REVEL, check=CHECK_SYNC, store_id=est, store_name=s["name"],
                    evidence=ev, expected=f"sync within {cfg['sync_max_age_hours']}h")
        if est in accepted:
            out.append(CheckResult(state=ACCEPTED, title=f"Excluded: {accepted[est]}", **base))
        elif problems:
            out.append(CheckResult(
                state=FAIL, severity=HIGH, category="stale_data",
                title="Revel sync is stale or failing", actual="; ".join(problems), **base,
                actions=["Check `systemctl status revel-daily-sync` and "
                         "`journalctl -u revel-daily-sync --since -1d`.",
                         "Check sync_state for this store (resource orders_v2 / payments_v2).",
                         "Do not re-run the sync from the monitor; re-run manually only after "
                         "confirming why it failed."]))
        else:
            out.append(CheckResult(state=OK, title="Revel sync fresh", **base))
    ctx.source_status(SRC_REVEL, newest, {"oldest_store_sync": oldest.isoformat() if oldest else None,
                                          "stores": len(by_store),
                                          # Authoritative store list for the dashboard's coverage
                                          # (active establishments), read by this check anyway.
                                          "covered_stores": [{"id": est, "name": s["name"]}
                                                             for est, s in sorted(by_store.items())],
                                          # Per-store TECHNICAL sync evidence (PR #52 axes 1 and 3):
                                          # what the last sync attempt did and how recent the
                                          # synced window is -- never derived from reconciliation.
                                          "stores_sync": {str(est): _sync_evidence(s["res"])
                                                          for est, s in sorted(by_store.items())}})
    return out


def _iso(v):
    return v.isoformat() if hasattr(v, "isoformat") else v


def _sync_evidence(res: dict) -> dict:
    return {r: {"status": (x or {}).get("status"),
                "last_success_at": _iso((x or {}).get("last_success_at")),
                "window_end": _iso((x or {}).get("window_end")),
                "last_attempt_at": _iso((x or {}).get("last_attempt_at"))}
            for r, x in ((k, res.get(k)) for k in ("orders_v2", "payments_v2"))}


# ── completeness sweep evidence (PR #51 table, PR #52 axis 2) ───────────────
CHECK_COMPLETENESS = "sync_completeness"
SRC_COMPLETENESS_STATUS = "revel_completeness"     # source_status row (dashboard detail only)

_COMPLETENESS_SQL = """
SELECT sweep_id, run_id, establishment_id, window_start, window_end, status, started_at,
       finished_at, updated_at, attempts, source_orders, local_orders, source_payments,
       local_payments, orders_missing, orders_stale, payments_missing, payments_stale,
       orders_repaired, payments_repaired, pending_dependents, unresolved_payments,
       local_only_rows, has_verification_evidence, reason_code
FROM v_monitor_revel_completeness
WHERE started_at >= %(since)s
ORDER BY establishment_id, started_at DESC, sweep_id DESC
"""

# Display status per persisted sweep status. (display, result state, severity, category)
#   VERIFIED never comes from anything but a VERIFIED row; every other state is
#   either an incident or NOT VERIFIED (PENDING = no verdict, never OK).
_SWEEP_MAP = {
    "PARTIAL": ("PARTIAL", FAIL, WARNING, "completeness_partial"),
    "REPAIRING": ("PARTIAL", FAIL, WARNING, "completeness_partial"),
    "SOURCE_INCOMPLETE": ("SOURCE_INCOMPLETE", FAIL, WARNING, "completeness_source_incomplete"),
    "NEEDS_REVIEW": ("NEEDS_REVIEW", FAIL, HIGH, "completeness_needs_review"),
    "BLOCKED_MASS_DIFFERENCE": ("NEEDS_REVIEW", FAIL, HIGH, "completeness_blocked"),
    "RETRY_EXHAUSTED": ("RETRY_EXHAUSTED", FAIL, HIGH, "completeness_retry_exhausted"),
}
# Operator-facing explanations: STATIC, reviewed text keyed by the allowlisted
# reason_code the view derives from the persisted status. The raw sweep `error`
# (which can quote order/payment ids, source responses or database messages) is
# never read by the monitor: the view does not expose it. Only integer counts from
# the view are ever added to these sentences.
REASON_TEXT = {
    "REPAIR_NOT_VERIFIED": "Records were repaired but the repair is not fully verified yet (dependent "
                           "items/history or the Revel re-check are outstanding); the next scheduled sync "
                           "retries automatically.",
    "SOURCE_INCOMPLETE": "Revel's response could not be proven complete, so the sweep wrote nothing; "
                         "the regular sync is unaffected.",
    "NEEDS_REVIEW": "The sweep found differences it must not change automatically; manual "
                    "investigation is required.",
    "MASS_DIFFERENCE": "More differences than the safety threshold; nothing was written.",
    "RETRY_EXHAUSTED": "Automatic retries are exhausted; an operator must review the repair.",
    "SYNC_SKIPPED": "Skipped because the regular sync of this store failed in that run.",
    "SWEEP_LOCKED": "Skipped because another sweep of this store was running.",
    "SWEEP_INTERRUPTED": "The sweep process ended before writing anything.",
    "IN_PROGRESS": "Sweep in progress.",
    "NOT_VERIFIED": "No valid current completeness evidence.",
}
REASON_CODES = frozenset(REASON_TEXT) | {"VERIFIED"}


def _reason(row: dict) -> str:
    code = row.get("reason_code")
    text = REASON_TEXT.get(code if code in REASON_CODES else "NOT_VERIFIED", REASON_TEXT["NOT_VERIFIED"])
    counts = []
    if code in ("NEEDS_REVIEW", "MASS_DIFFERENCE", "REPAIR_NOT_VERIFIED", "RETRY_EXHAUSTED"):
        n = lambda k: int(row.get(k) or 0)  # noqa: E731
        if n("unresolved_payments"):
            counts.append(f"{n('unresolved_payments')} payment(s) whose order could not be resolved")
        if n("local_only_rows"):
            counts.append(f"{n('local_only_rows')} local row(s) not in the source window")
        if n("pending_dependents"):
            counts.append(f"{n('pending_dependents')} repaired order(s) awaiting verification")
    return text + (f" ({'; '.join(counts)})" if counts else "")


# Worst first, for combining the latest sweep with older unresolved ones.
COMPLETENESS_RANK = {"RETRY_EXHAUSTED": 7, "NEEDS_REVIEW": 6, "PARTIAL": 5, "SOURCE_INCOMPLETE": 4,
                     "NOT_VERIFIED": 3, "REPAIRED_VERIFIED": 1, "VERIFIED": 0}
IN_PROGRESS_GRACE = timedelta(hours=2)    # a REPAIRING/RUNNING row this young = the run is live


def _classify_sweep(row: dict, now, latest: bool) -> tuple[str, str | None]:
    """(display status, static reason) for one persisted sweep row."""
    st = row["status"]
    young = row["updated_at"] is not None and now - row["updated_at"] < IN_PROGRESS_GRACE
    if st in ("RUNNING", "REPAIRING") and latest and young:
        return "NOT_VERIFIED", REASON_TEXT["IN_PROGRESS"]
    if st == "VERIFIED":
        if (row["orders_repaired"] or 0) + (row["payments_repaired"] or 0) == 0:
            return "VERIFIED", None
        if row["has_verification_evidence"]:
            return "REPAIRED_VERIFIED", None
        return "NOT_VERIFIED", "Repairs were recorded without verification evidence."
    if st in _SWEEP_MAP:
        return _SWEEP_MAP[st][0], _reason(row)
    return "NOT_VERIFIED", _reason(row)


def completeness(ctx) -> list[CheckResult]:
    """Latest Revel completeness-sweep verdict per active store, from the narrow
    read-only view (statuses and counts only). The sweep's own state machine
    decides VERIFIED; the monitor never infers completeness from a successful
    regular sync, and absence / staleness of evidence is NOT VERIFIED."""
    import psycopg2
    cfg = ctx.cfg["revel"]
    accepted = {int(k): v for k, v in cfg["accepted_stores"].items()}
    max_age = timedelta(hours=cfg["completeness_max_age_hours"])
    stores = rows(ctx.pg(), "SELECT id, name FROM establishments WHERE active ORDER BY id")
    try:
        sweeps = rows(ctx.pg(), _COMPLETENESS_SQL,
                      {"since": ctx.now - timedelta(days=cfg["completeness_lookback_days"])})
        available, why_unavailable = True, None
    except (psycopg2.errors.UndefinedTable, psycopg2.errors.InsufficientPrivilege):
        # Migration 67 / the monitor grant not applied: say so, never claim VERIFIED.
        # A fixed sentence -- the database message is never recorded.
        ctx.pg().rollback()
        sweeps, available = [], False
        why_unavailable = "Completeness evidence unavailable (view or monitor grant missing)."
    by_store: dict[int, list] = {}
    for r in sweeps:
        by_store.setdefault(r["establishment_id"], []).append(r)
    out, detail, newest = [], {}, None
    for s in stores:
        est = s["id"]
        hist = by_store.get(est, [])
        d = _store_completeness(hist, ctx.now, max_age, available, why_unavailable)
        detail[str(est)] = d
        if d.get("finished_at"):
            newest = max(newest or d["finished_at"], d["finished_at"])
        base = dict(source=SRC_REVEL, check=CHECK_COMPLETENESS, store_id=est, store_name=s["name"],
                    expected="latest completeness sweep VERIFIED",
                    evidence={k: v for k, v in d.items() if k != "older_unresolved"})
        if est in accepted:
            out.append(CheckResult(state=ACCEPTED, title=f"Excluded: {accepted[est]}", **base))
        elif d["status"] in ("VERIFIED", "REPAIRED_VERIFIED"):
            out.append(CheckResult(state=OK, title="Completeness verified"
                                   + (" after repairs" if d["status"] == "REPAIRED_VERIFIED" else ""),
                                   **base))
        elif d["status"] == "NOT_VERIFIED":
            out.append(CheckResult(state=PENDING, title=f"Completeness not verified: {d['reason']}",
                                   **base))
        else:
            _, _, sev, cat = next(v for v in _SWEEP_MAP.values() if v[0] == d["status"])
            if d["status"] == "NEEDS_REVIEW" and d.get("raw_status") == "BLOCKED_MASS_DIFFERENCE":
                cat = "completeness_blocked"
            out.append(CheckResult(
                state=FAIL, severity=sev, category=cat, title=_COMPLETENESS_TITLES[d["status"]],
                actual=d["reason"], actions=_actions(cat), **base))
    ctx.source_status(SRC_COMPLETENESS_STATUS, newest,
                      {"available": available, "reason": why_unavailable,
                       "max_age_hours": cfg["completeness_max_age_hours"],
                       "as_of": ctx.now.isoformat(), "stores": detail})
    return out


def _store_completeness(hist: list, now, max_age, available: bool, why_unavailable) -> dict:
    if not available:
        return {"status": "NOT_VERIFIED", "reason": why_unavailable}
    if not hist:
        return {"status": "NOT_VERIFIED", "reason": "No completeness sweep recorded."}
    latest = hist[0]
    status, reason = _classify_sweep(latest, now, latest=True)
    started = latest["started_at"]
    if status in ("VERIFIED", "REPAIRED_VERIFIED") and now - started > max_age:
        # Old evidence never stands in for today's verification. (A failure state
        # stays visible however old it is: it is still unresolved.)
        hours = int((now - started).total_seconds() // 3600)
        status, reason = "NOT_VERIFIED", f"Last sweep {hours} h ago: stale, not current evidence."
    # Older sweeps of this store that are still unresolved stay visible: a newer
    # VERIFIED run does not verify an earlier partial repair.
    older = []
    for r in hist[1:]:
        st, why = _classify_sweep(r, now, latest=False)
        if st in ("PARTIAL", "RETRY_EXHAUSTED"):
            older.append({"sweep_id": r["sweep_id"], "run_id": r["run_id"], "status": st,
                          "started_at": _iso(r["started_at"]), "reason": why})
            if COMPLETENESS_RANK[st] > COMPLETENESS_RANK[status]:
                status, reason = st, f"Earlier sweep {r['run_id']}: {why}"
    verified = [r for r in hist if r["status"] == "VERIFIED"]
    return {
        "status": status, "reason": reason, "raw_status": latest["status"],
        "reason_code": latest.get("reason_code"),
        "sweep_id": latest["sweep_id"], "run_id": latest["run_id"],
        "window_start": _iso(latest["window_start"]), "window_end": _iso(latest["window_end"]),
        "started_at": _iso(latest["started_at"]), "finished_at": _iso(latest["finished_at"]),
        "last_verified_at": _iso(verified[0]["finished_at"]) if verified else None,
        "orders_repaired": latest["orders_repaired"] or 0,
        "payments_repaired": latest["payments_repaired"] or 0,
        "missing": (latest["orders_missing"] or 0) + (latest["payments_missing"] or 0),
        "stale_records": (latest["orders_stale"] or 0) + (latest["payments_stale"] or 0),
        "pending_repairs": sum((r["pending_dependents"] or 0) for r in hist
                               if r["status"] in ("PARTIAL", "REPAIRING")),
        "unresolved_payments": latest["unresolved_payments"] or 0,
        "local_only_rows": latest["local_only_rows"] or 0,
        "attempts": latest["attempts"] or 0,
        "source_orders": latest["source_orders"], "local_orders": latest["local_orders"],
        "source_payments": latest["source_payments"], "local_payments": latest["local_payments"],
        "older_unresolved": older[:10],
    }


_COMPLETENESS_TITLES = {
    "PARTIAL": "Revel completeness: repairs awaiting verification",
    "SOURCE_INCOMPLETE": "Revel completeness: source could not be proven complete",
    "NEEDS_REVIEW": "Revel completeness: needs review",
    "RETRY_EXHAUSTED": "Revel completeness: repair retries exhausted",
}


def reconciliation(ctx) -> list[CheckResult]:
    cfg = ctx.cfg["revel"]
    C = _chat_sql(ctx)
    tol = C.RECON_TOLERANCE_PCT
    accepted = {int(k): v for k, v in cfg["accepted_stores"].items()}
    out: list[CheckResult] = []
    stores = rows(ctx.pg(), "SELECT id, name FROM establishments WHERE active ORDER BY id")
    regular = days_to_check(ctx, cfg)
    hist_on = cfg.get("historical_recheck_enabled", True)
    disc = HistoricalDiscovery(ctx, cfg, regular) if hist_on else None   # BEFORE evaluating
    for day in regular:
        d = day.isoformat()
        ready = clock.ready_at(day, cfg["ready_after_local"])
        if ctx.now < ready:
            for s in stores:
                out.append(CheckResult(
                    source=SRC_REVEL, check=CHECK_RECON, state=PENDING, store_id=s["id"],
                    store_name=s["name"], business_date=d,
                    title=f"Awaiting Revel daily sync (ready after {ready:%H:%M %Z} {ready:%m-%d})"))
            continue
        with monitor_connection(ctx, C):
            b = C.revel_store_breakdown(d, (day + timedelta(days=1)).isoformat())
        seen = set()
        hard = 0
        for s in b["stores"]:
            est = s["establishment_id"]
            seen.add(est)
            r = _classify(ctx, s, d, tol, cfg, accepted)
            if r.state == FAIL and r.severity == HIGH:
                hard += 1
            out.append(r)
        for s in stores:                  # an active store with no row at all
            if s["id"] in seen or s["id"] in accepted:
                continue
            r = _missing_store_result(ctx, s, d, cfg)
            if r.state == FAIL:
                hard += 1
            out.append(r)
        n = len(stores) - len(accepted)
        net = dict(source=SRC_REVEL, check=CHECK_NETWORK, business_date=d,
                   expected=f"most stores reconciled within ±{tol}%")
        if n and hard >= max(2, (n + 1) // 2):
            out.append(CheckResult(
                state=FAIL, severity=CRITICAL, category="network",
                title=f"{hard} of {n} stores fail Revel reconciliation -- likely a sync failure",
                actual=f"{hard} stores failing", **net,
                actions=["Treat as a pipeline problem, not a store problem: check "
                         "revel-daily-sync logs and sync_state first."]))
        else:
            out.append(CheckResult(state=OK, title="Network Revel reconciliation", **net))
    if hist_on:
        disc.snapshot(ctx, [(r.store_id, r.business_date, r.state) for r in out
                            if r.check == CHECK_RECON and r.store_id is not None])
        out += historical_rechecks(ctx, C, cfg, tol, accepted, stores, regular, disc)
    return out


def _missing_store_result(ctx, s, d, cfg) -> CheckResult:
    """An active store with no breakdown row for day d: an accepted closure, or no_data."""
    closed = cfg["accepted_closed_dates"].get(d)
    why, cev = (closed, {}) if closed else _store_closure(ctx, s["id"], d)
    if why:
        return CheckResult(source=SRC_REVEL, check=CHECK_RECON, state=ACCEPTED,
                           store_id=s["id"], store_name=s["name"], business_date=d,
                           title=f"Closed: {why}", evidence=cev)
    return CheckResult(
        source=SRC_REVEL, check=CHECK_RECON, state=FAIL, severity=HIGH,
        store_id=s["id"], store_name=s["name"], business_date=d,
        category="no_data", title="No Revel orders or payments for the day",
        expected="orders and payments for a trading day", actual="none",
        evidence=cev, actions=_actions("no_data"))


# ── historical rechecks driven by later, meaningful source changes ──────────
# The regular pass judges only the last `lookback_days` closed days (plus days with
# an open incident). A payment, refund, void, ticket or line-item change that reaches
# our database LATER can change an OLDER day (2026-11-25: refunds at Shepherd against
# tickets from 11-04..11-22 made 11-09 / 11-18 / 11-19 fail with no incident).
#
# Evidence: migration 68's change journal (revel_financial_change_marks, read through
# v_monitor_revel_financial_activity). Database triggers record a mark per store and
# business-date pair whenever an order / payment / item is inserted or deleted, or a
# column the verdict reads actually changes -- whoever wrote it (sync, completeness
# repair, backfill). An unchanged row rewritten by the sync records nothing.
#
# Durable work tracking: for every store-day the monitor evaluates (regular or
# historical pass), it stores the SIGNATURE of that store-day's marks as read BEFORE
# the evaluation (revel_historical_evidence, in the monitor's own SQLite store,
# committed in the same transaction as the results). A store-day is pending while
# its current signature differs from the stored one. Pending work therefore cannot
# age out of a discovery window: it stays pending until it is evaluated, or until
# the day passes historical_max_age_days, which is recorded as EXPIRED and raised.
#
# Verdict: the SAME chat_sql breakdown, ±tolerance, categories and severities as the
# regular pass. Nothing is accepted, netted across days or resolved here; an incident
# resolves only when its own store-day is evaluated again and passes.
CHECK_HIST = "historical_recheck"
SRC_HIST_STATUS = "revel_historical"
FINAL_STATES = (OK, FAIL, ACCEPTED)

_ACTIVITY_SQL = """ /* revel_historical_activity */
SELECT establishment_id, activity_type, order_business_date, payment_business_date,
       first_changed_at, last_changed_at, change_count
FROM v_monitor_revel_financial_activity
WHERE order_business_date BETWEEN %(lo)s AND %(hi)s
   OR payment_business_date BETWEEN %(lo)s AND %(hi)s
"""
_TRACKING_SQL = """ /* revel_historical_tracking */
SELECT triggers_enabled, triggers_expected, mark_errors_7d, last_mark_error_at, tracking_since
FROM v_monitor_revel_change_tracking
"""
_SYNC_HEALTH_SQL = """ /* revel_historical_sync_health */
SELECT establishment_id, resource, status, last_success_at FROM sync_state
WHERE resource IN ('orders_v2', 'payments_v2')
"""
def _to_date(v):
    return v if isinstance(v, date) else date.fromisoformat(str(v)[:10])


def evidence_by_store_day(marks: list[dict]) -> dict:
    """{(store_id, iso date): [mark, ...]} -- a mark counts for its order date AND its
    payment date (a refund against an old ticket touches both days)."""
    out: dict[tuple, list] = {}
    for m in marks:
        for d in {m.get("order_business_date"), m.get("payment_business_date")} - {None}:
            out.setdefault((int(m["establishment_id"]), _to_date(d).isoformat()), []).append(m)
    return out


def signature(ms: list[dict]) -> str:
    """Identity of the evidence for one store-day. change_count only grows and
    last_changed_at only moves forward, so ANY later mark (even one committed after
    a newer-looking timestamp) changes it."""
    import hashlib
    parts = sorted(f"{m['activity_type']}|{m.get('order_business_date')}|{m.get('payment_business_date')}|"
                   f"{int(m['change_count'])}|{_iso(m['last_changed_at'])}" for m in ms)
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:20] if parts else "none"


def select_historical(by_day: dict, stored: dict, *, oldest: date, newest: date, regular_days: set,
                      stores: set, sync_ok: set | None, max_dates: int, expire_from: date) -> dict:
    """PURE. Which older store-days to re-evaluate now, which wait, which expired.

    by_day   {(store_id, iso date): [mark]} for dates in [expire_from, today]
    stored   {(store_id, iso date): {"signature", "status", "recorded_at"}} (monitor store)
    stores   active, non-excluded store ids
    sync_ok  store ids whose orders/payments sync is healthy (None = unknown: none)

    Pending = a store-day in [oldest, newest], not covered by the regular pass, whose
    evidence signature differs from the one it was last evaluated against (or never
    evaluated). Dates are taken FIFO -- the date whose pending evidence is oldest
    first -- so a steady stream of new activity cannot starve an old date; at most
    max_dates per run. Pending store-days of a store with an unhealthy sync are
    skipped (not judged) and stay pending. Pending store-days older than `oldest`
    (up to expire_from) are EXPIRED: recorded and raised, never silently dropped.
    """
    pending, skipped, expired = {}, [], []
    for (est, d), ms in by_day.items():
        if est not in stores:
            continue
        day = date.fromisoformat(d)
        sig = signature(ms)
        prev = stored.get((est, d))
        if prev is not None and prev["signature"] == sig:
            continue
        if expire_from <= day < oldest:
            if prev is None or prev["status"] != "EXPIRED" or prev["signature"] != sig:
                expired.append({"store_id": est, "date": d, "signature": sig})
            continue
        if not (oldest <= day <= newest) or day in regular_days:
            continue
        if sync_ok is None or est not in sync_ok:
            skipped.append({"store_id": est, "date": d})
            continue
        since = prev["recorded_at"] if prev is not None else None
        newer = [m for m in ms if since is None or _iso(m["last_changed_at"]) > since] or ms
        pending[(est, d)] = {"signature": sig, "marks": sorted(newer, key=lambda m: m["last_changed_at"],
                                                                reverse=True),
                             "evidence_at": max(m["last_changed_at"] for m in ms)}
    by_date: dict[str, dict] = {}
    for (est, d), p in pending.items():
        by_date.setdefault(d, {})[est] = p
    order = sorted(by_date, key=lambda d: (min(p["evidence_at"] for p in by_date[d].values()), d))
    take = order[:max(0, max_dates)]
    return {"selected": {d: by_date[d] for d in take},
            "backlog": {d: by_date[d] for d in order[len(take):]},
            "skipped_sync": sorted(skipped, key=lambda x: (x["date"], x["store_id"])),
            "expired": sorted(expired, key=lambda x: (x["date"], x["store_id"]))}


def _public_triggers(marks: list) -> list:
    """Evidence for an incident / the dashboard: activity type, the two business dates,
    a change count and a time -- never an id, amount, tender or user."""
    return [{"activity": m["activity_type"],
             "order_business_date": _iso(m.get("order_business_date")),
             "payment_business_date": _iso(m.get("payment_business_date")),
             "count": int(m["change_count"]),
             "last_changed_at": _iso(m["last_changed_at"])} for m in marks[:10]]


def _record_evidence(ctx, rows: list[tuple]):
    """Buffer (store_id, date, signature, status, result_state) writes; the engine
    commits them with this check's results, or drops them if the check crashed."""
    if rows:
        now = ctx.now
        ctx.store_writes.append(lambda store: store.record_revel_evidence(rows, now))


class HistoricalDiscovery:
    """Read BEFORE the regular pass, so every evidence signature recorded for a
    store-day describes data the evaluation that follows can already see."""

    def __init__(self, ctx, cfg, regular):
        self.ok, self.deferred, self.error, self.tracking = False, False, None, None
        self.by_day, self.sync, self.marks = {}, [], []
        today = clock.chicago(ctx.now).date()
        lookback = clock.closed_business_days(ctx.now, cfg["lookback_days"])
        self.lookback = lookback
        self.newest = (min(lookback) if lookback else today) - timedelta(days=1)
        self.oldest = today - timedelta(days=cfg["historical_max_age_days"])
        self.expire_from = self.oldest - timedelta(days=cfg["historical_expired_tail_days"])
        # Stay out of the daily ingestion window: until the latest closed day is ready
        # (ready_after_local, next morning) the sync may be mid-write.
        if lookback and ctx.now < clock.ready_at(max(lookback), cfg["ready_after_local"]):
            self.deferred = True
            return
        try:
            self.tracking = rows(ctx.pg(), _TRACKING_SQL)[0]
            self.marks = rows(ctx.pg(), _ACTIVITY_SQL, {"lo": self.expire_from, "hi": today})
            self.sync = rows(ctx.pg(), _SYNC_HEALTH_SQL)
        except Exception as e:  # noqa: BLE001 -- psycopg2.Error, missing view, lost connection
            try:
                ctx.pg().rollback()
            except Exception:  # noqa: BLE001
                pass
            self.error = type(e).__name__
            return
        self.by_day = evidence_by_store_day(self.marks)
        self.ok = True

    def snapshot(self, ctx, evaluated: list[tuple]):
        """Record the evidence each (store_id, date, state) was evaluated against."""
        if self.ok:
            _record_evidence(ctx, [(e, d, signature(self.by_day.get((e, d), [])), "EVALUATED", st)
                                   for e, d, st in evaluated if st in FINAL_STATES])


def historical_rechecks(ctx, C, cfg, tol, accepted, stores, regular, disc) -> list[CheckResult]:
    names = {s["id"]: s["name"] for s in stores}
    net = dict(source=SRC_REVEL, check=CHECK_HIST)
    out: list[CheckResult] = []
    detail = {"as_of": ctx.now.isoformat(), "max_age_days": cfg["historical_max_age_days"],
              "max_dates_per_run": cfg["historical_max_dates_per_run"],
              "range": [disc.oldest.isoformat(), disc.newest.isoformat()]}
    if disc.deferred:
        detail["deferred"] = "daily Revel sync window"
        ctx.source_status(SRC_HIST_STATUS, None, detail)
        return []
    if not disc.ok:
        # Fail closed: nothing older is judged from an unreadable journal, and the gap is
        # visible. The regular pass is unaffected.
        detail["selection"] = {"available": False, "error_class": disc.error}
        ctx.source_status(SRC_HIST_STATUS, None, detail)
        return [CheckResult(state=FAIL, severity=WARNING, qualifier="selection",
                            category="historical_selection_unavailable",
                            title="Historical reconciliation rechecks unavailable",
                            expected="Revel change journal readable (v_monitor_revel_financial_activity)",
                            actual=f"change journal query failed ({disc.error})",
                            actions=["Apply migration 68 and the monitor grant, or check the monitor's "
                                     "database access. Recent and open-incident days are still checked."],
                            **net)]
    trk = disc.tracking or {}
    gaps = []
    if int(trk.get("triggers_enabled") or 0) < int(trk.get("triggers_expected") or 9):
        gaps.append(f"{trk.get('triggers_enabled')} of {trk.get('triggers_expected')} change "
                    f"triggers enabled")
    if int(trk.get("mark_errors_7d") or 0) > 0:
        gaps.append(f"{trk['mark_errors_7d']} change mark failure(s) in 7 days "
                    f"(last {_iso(trk.get('last_mark_error_at'))})")
    detail["tracking"] = {"triggers_enabled": trk.get("triggers_enabled"),
                          "triggers_expected": trk.get("triggers_expected"),
                          "mark_errors_7d": trk.get("mark_errors_7d"),
                          "tracking_since": _iso(trk.get("tracking_since"))}
    if gaps:
        # Known marks are still processed below, but the journal may be missing changes:
        # never report it as complete.
        out.append(CheckResult(state=FAIL, severity=WARNING, qualifier="selection",
                               category="historical_tracking_incomplete",
                               title="Revel change tracking is incomplete",
                               expected="all 9 change triggers enabled and no mark failures",
                               actual="; ".join(gaps),
                               actions=["Re-apply migration 68 outside the sync window. Changes made while "
                                        "tracking was incomplete are not in the journal: recheck the affected "
                                        "dates manually (scoped), then this clears after 7 days without "
                                        "failures."], **net))
    else:
        out.append(CheckResult(state=OK, title="Revel change journal complete and readable",
                               qualifier="selection", **net))
    max_age = timedelta(hours=cfg["sync_max_age_hours"])
    health: dict[int, list] = {}
    for r in disc.sync:
        health.setdefault(r["establishment_id"], []).append(r)
    sync_ok = {est for est, rs in health.items() if len(rs) == 2 and all(
        (x["status"] or "").lower() in ("success", "ok") and x["last_success_at"] is not None
        and ctx.now - x["last_success_at"] <= max_age for x in rs)}
    stored = ctx.store.revel_evidence(disc.expire_from.isoformat())
    sel = select_historical(disc.by_day, stored, oldest=disc.oldest, newest=disc.newest,
                            regular_days=set(regular), stores={s["id"] for s in stores} - set(accepted),
                            sync_ok=sync_ok, max_dates=cfg["historical_max_dates_per_run"],
                            expire_from=disc.expire_from)
    errors, done, evaluated = [], [], []
    for d, per_store in sel["selected"].items():
        day = date.fromisoformat(d)
        try:
            with monitor_connection(ctx, C):
                b = C.revel_store_breakdown(d, (day + timedelta(days=1)).isoformat())
        except Exception as e:  # noqa: BLE001 -- one failed date must not stop the others
            errors.append({"date": d, "error_class": type(e).__name__})
            continue           # no evidence recorded: the date stays pending and is retried
        rowmap = {s["establishment_id"]: s for s in b["stores"]}
        outcomes = []
        for est, p in sorted(per_store.items()):
            s = rowmap.get(est)
            r = (_classify(ctx, s, d, tol, cfg, accepted) if s is not None
                 else _missing_store_result(ctx, {"id": est, "name": names.get(est)}, d, cfg))
            review = r.state == FAIL
            r.evidence = {**(r.evidence or {}),
                          "historical_recheck": {
                              "reason": "a later Revel change touched this business date",
                              "triggers": _public_triggers(p["marks"])},
                          "accounting_review_required": review}
            out.append(r)
            evaluated.append((est, d, p["signature"], "EVALUATED", r.state))
            outcomes.append({
                "store_id": est, "state": r.state, "category": r.category,
                "incident": ("existing" if ctx.store.active_incident(r.key) is not None
                             else "new" if r.state == FAIL else "none"),
                "accounting_review_required": review,
                "triggers": sorted({m["activity_type"] for m in p["marks"]}),
                "trigger_dates": sorted({_iso(x) for m in p["marks"] for x in
                                         (m.get("order_business_date"), m.get("payment_business_date")) if x}),
                "last_activity_at": _iso(p["evidence_at"])})
        done.append({"date": d, "checked_at": ctx.now.isoformat(), "stores": outcomes})
    _record_evidence(ctx, evaluated + [(x["store_id"], x["date"], x["signature"], "EXPIRED", None)
                                       for x in sel["expired"]])
    # Aging: evidence for days older than the expiry tail can never be pending again.
    prune_before = (disc.expire_from - timedelta(days=1)).isoformat()
    ctx.store_writes.append(lambda store: store.prune_revel_evidence(prune_before))
    if errors:
        out.append(CheckResult(state=FAIL, severity=WARNING, qualifier="rechecks",
                               category="historical_recheck_failed",
                               title="Historical reconciliation recheck failed for some dates",
                               expected="every selected date re-evaluated",
                               actual=", ".join(f"{e['date']} ({e['error_class']})" for e in errors),
                               actions=["The dates stay pending and are retried on the next hourly run."],
                               **net))
    else:
        out.append(CheckResult(state=OK, title="Historical reconciliation rechecks completed",
                               qualifier="rechecks", **net))
    stale_after = timedelta(hours=cfg["historical_backlog_warn_hours"])
    waiting = {**sel["backlog"], **{e["date"]: None for e in errors}}
    stuck = sorted(d for d, ps in sel["backlog"].items()
                   if ctx.now - min(p["evidence_at"] for p in ps.values()) > stale_after)
    if stuck:
        out.append(CheckResult(state=FAIL, severity=WARNING, qualifier="backlog",
                               category="historical_recheck_backlog",
                               title="Historical reconciliation recheck backlog is not draining",
                               expected=f"at most {cfg['historical_max_dates_per_run']} dates per hourly run",
                               actual=f"{len(sel['backlog'])} date(s) waiting; evidence older than "
                                      f"{cfg['historical_backlog_warn_hours']} h: {', '.join(stuck[:10])}",
                               actions=["Raise revel.historical_max_dates_per_run or investigate the "
                                        "change volume; nothing is skipped, only delayed."],
                               **net))
    else:
        out.append(CheckResult(state=OK if not sel["backlog"] else PENDING,
                               title=(f"{len(sel['backlog'])} date(s) queued for the next run"
                                      if sel["backlog"] else "No historical recheck backlog"),
                               qualifier="backlog", **net))
    recent_expired = sorted({(r[0], r[1]) for r in ctx.store.revel_expired_since(
        ctx.now - timedelta(days=cfg["historical_expired_tail_days"]))}
        | {(x["store_id"], x["date"]) for x in sel["expired"]})
    if recent_expired:
        out.append(CheckResult(state=FAIL, severity=WARNING, qualifier="expired",
                               category="historical_recheck_expired",
                               title="Changed historical days aged out before they were re-checked",
                               expected=f"every changed day re-checked within {cfg['historical_max_age_days']} days",
                               actual=f"{len(recent_expired)} store-day(s): " + ", ".join(
                                   f"{names.get(e, e)} {d}" for e, d in recent_expired[:10]),
                               actions=["Re-check these store-days manually; the monitor no longer "
                                        "evaluates days older than revel.historical_max_age_days."],
                               **net))
    else:
        out.append(CheckResult(state=OK, title="No changed historical day aged out unchecked",
                               qualifier="expired", **net))
    detail.update(selection={"available": True, "journal_rows": len(disc.marks)}, rechecked=done,
                  backlog_dates=sorted(waiting), errors=errors,
                  skipped_sync=sel["skipped_sync"][:50], expired=sel["expired"][:50])
    ctx.source_status(SRC_HIST_STATUS, ctx.now if done else None, detail)
    return out


def days_to_check(ctx, cfg) -> list[date]:
    """The lookback window, PLUS the day of every still-open reconciliation
    incident that has aged out of it (up to recheck_open_max_days old).

    An incident resolves only when its own store-day is evaluated again and
    passes. Without this, a store-day that fell out of the window stayed OPEN
    forever, even after the late sync made it reconcile (2026-11-22 Shepherd)
    -- and a still-failing one was never re-checked either. Re-checking uses
    the same verdict code and tolerance; nothing is resolved without evidence.
    """
    days = clock.closed_business_days(ctx.now, cfg["lookback_days"])
    oldest = clock.chicago(ctx.now).date() - timedelta(days=cfg["recheck_open_max_days"])
    extra = set()
    for check in (CHECK_RECON, CHECK_NETWORK):
        for inc in ctx.store.active_incidents(SRC_REVEL, check):
            try:
                d = date.fromisoformat(inc["business_date"] or "")
            except ValueError:
                continue
            if d not in days and oldest <= d < clock.chicago(ctx.now).date():
                extra.add(d)
    return days + sorted(extra, reverse=True)


def _classify(ctx, s, d, tol, cfg, accepted) -> CheckResult:
    est = s["establishment_id"]
    base = dict(source=SRC_REVEL, check=CHECK_RECON, store_id=est, store_name=s["store_name"],
                business_date=d, expected=f"orders vs payments within ±{tol}%",
                difference=s.get("reconciliation_delta_pct_display"))
    ev = {"failure_reasons": s.get("failure_reasons") or [],
          "failure_category": s.get("failure_category"),
          "basis": "chat_sql.revel_store_breakdown (same verdict AI Chat uses)"}
    if est in accepted:
        return CheckResult(state=ACCEPTED, title=f"Excluded: {accepted[est]}", evidence=ev, **base)
    if s["revel_status"] == "PASS":
        return CheckResult(state=OK, title="Reconciled", evidence=ev, **base)
    cat = s.get("failure_category") or "reconciliation_mismatch"
    if cat == "no_data":
        # Only a no-data verdict can be a closure: a network-wide accepted date, or
        # a business-confirmed store-day closure the sources support.
        why = cfg["accepted_closed_dates"].get(d)
        if not why:
            why, cev = _store_closure(ctx, est, d)
            ev.update(cev)
        if why:
            return CheckResult(state=ACCEPTED, title=f"Closed: {why}", evidence=ev, **base)
    actual = "; ".join(ev["failure_reasons"]) or cat
    if cat == "payment_timing":
        return CheckResult(
            state=FAIL, severity=cfg["payment_timing_severity"], category=cat,
            title="Sales reconciliation outside tolerance: payment timing, not data loss",
            actual=actual, evidence=ev, actions=_actions(cat), **base)
    if cat == "reconciliation_mismatch":
        ot = rows(ctx.pg(), _OPEN_TICKETS_SQL, {"est": est, "d": d})[0]
        due = float(ot["open_due"] or 0)
        delta = _delta_dollars(ev["failure_reasons"])
        ev["open_unpaid_tickets"] = int(ot["open_tickets"] or 0)
        ev["open_unpaid_amount"] = due
        if delta and delta > 0 and due >= cfg["open_ticket_explained_share"] * delta:
            return CheckResult(
                state=FAIL, severity=WARNING, category="open_unpaid_tickets",
                title="Sales reconciliation outside tolerance: open/unpaid tickets in Revel",
                actual=f"{actual}; {ev['open_unpaid_tickets']} open ticket(s) with "
                       f"${due:,.2f} unpaid explain the gap",
                evidence=ev, actions=_actions("open_unpaid_tickets"), **base)
    return CheckResult(state=FAIL, severity=HIGH, category=cat,
                       title=_TITLES.get(cat, "Sales reconciliation mismatch"),
                       actual=actual, evidence=ev, actions=_actions(cat), **base)


def _store_closure(ctx, est, d) -> tuple[str | None, dict]:
    """(label, evidence) when a business-confirmed closure for exactly this
    store-day is supported by the sources; (None, evidence) otherwise."""
    rec, why, ev = closures.evidence(ctx, est, d)
    if rec is None:
        return None, {}
    if why:
        return None, {**ev, "closure_not_accepted": why}
    return closure_label(rec), ev


def _delta_dollars(reasons: list[str]) -> float | None:
    import re
    for r in reasons:
        m = re.search(r"\(\$([+-][\d,]+\.\d+)\)", r)
        if m:
            return float(m.group(1).replace(",", ""))
    return None


_TITLES = {
    "reconciliation_mismatch": "Sales reconciliation mismatch (unexplained)",
    "missing_ingestion": "Revel data missing from ingestion",
    "stale_data": "Revel data stale for the day",
    "no_data": "No Revel orders or payments for the day",
    "integrity": "Duplicate Revel order ids",
}


def _actions(cat: str) -> list[str]:
    common = "AI Chat withholds this store-day's sales figures until it reconciles."
    return {
        "payment_timing": [
            "Payments for these orders exist but are dated on another business day "
            "(prepaid/scheduled orders, or paid after midnight). Not data loss.",
            "Confirm in Revel: find the order(s) whose payment date differs from the "
            "order date (v_orders_classified joined to payments_v2 by order_id).",
            "No repair needed if confirmed; the day stays outside tolerance by design. " + common],
        "open_unpaid_tickets": [
            "Open tickets with an unpaid balance remain in Revel for this day.",
            "Ask the store manager to close, settle or void the open tickets in Revel; "
            "the next daily sync picks up the change and this incident resolves itself.",
            common],
        "reconciliation_mismatch": [
            "Compare orders vs payments for the store-day: REAL orders without a payment, "
            "under-paid orders, and payments without a REAL order.",
            "Check whether the daily sync finished for this store (sync_state, "
            "revel-daily-sync journal).",
            "If Revel itself shows the same totals, document it; do not edit orders or payments.",
            common],
        "missing_ingestion": [
            "Orders exist without line items or business days have no orders: an ingestion gap.",
            "Check revel-daily-sync and revel-items-selfheal logs for this store and day.",
            common],
        "no_data": [
            "No orders or no payments: confirm whether the store traded that day "
            "(holiday / closure). If it was closed, add the date to the accepted list.",
            "If it traded, check the daily sync for this store.", common],
        "stale_data": ["The store's newest order is too old: a sync was missed. Check "
                       "revel-daily-sync.", common],
        "integrity": ["Duplicate order ids inflate totals: inspect orders_v2 for the "
                      "store-day before anyone uses its figures.", common],
        "completeness_partial": [
            "The completeness sweep repaired records but has not yet verified them "
            "(dependent items/history or the Revel re-check are outstanding).",
            "The next scheduled sync retries automatically (at most 3 attempts). Inspect "
            "revel_completeness_sweeps (status, error, details->'events') for the store.",
            "Do not re-run anything from the monitor."],
        "completeness_source_incomplete": [
            "Revel's response could not be proven complete (pagination, duplicates or a "
            "failed request), so the sweep wrote nothing. The regular sync is unaffected.",
            "Expected occasionally while a store trades; repeated failures: check the run log."],
        "completeness_needs_review": [
            "The sweep found records it must not change automatically (local rows absent from "
            "Revel, a payment whose order cannot be resolved, a payment moved to another order, "
            "or a residual difference after repair).",
            "Compare the listed ids with Revel by hand (revel_completeness_sweeps.details)."],
        "completeness_blocked": [
            "More differences than REVEL_COMPLETENESS_MAX_REPAIRS: nothing was written.",
            "Treat as a pipeline problem; consider disabling the sweep pilot until explained."],
        "completeness_retry_exhausted": [
            "Repairs stayed unverified after the maximum number of retries.",
            "An operator must inspect revel_completeness_sweeps.details->'events' for the store."],
    }.get(cat, [common])
