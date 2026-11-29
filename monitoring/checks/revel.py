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
    for day in days_to_check(ctx, cfg):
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
        closed = cfg["accepted_closed_dates"].get(d)
        for s in stores:                  # an active store with no row at all
            if s["id"] in seen or s["id"] in accepted:
                continue
            why, cev = (closed, {}) if closed else _store_closure(ctx, s["id"], d)
            if why:
                out.append(CheckResult(source=SRC_REVEL, check=CHECK_RECON, state=ACCEPTED,
                                       store_id=s["id"], store_name=s["name"], business_date=d,
                                       title=f"Closed: {why}", evidence=cev))
            else:
                hard += 1
                out.append(CheckResult(
                    source=SRC_REVEL, check=CHECK_RECON, state=FAIL, severity=HIGH,
                    store_id=s["id"], store_name=s["name"], business_date=d,
                    category="no_data", title="No Revel orders or payments for the day",
                    expected="orders and payments for a trading day", actual="none",
                    evidence=cev, actions=_actions("no_data")))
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
