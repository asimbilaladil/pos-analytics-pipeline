"""Revel status axes (docs/REVEL_STATUS_AXES_PROPOSAL.md, PR #52).

One store's Revel health used to be a single state derived from the worst open
incident, so a payment-timing WARNING or a holiday no-data day made a perfectly
syncing store look DEGRADED / FAILED. This module keeps the dimensions apart:

  1. technical (API connectivity + data freshness), from sync_state evidence the
     revel.freshness check recorded -- NEVER from reconciliation incidents;
  2. completeness, from the persisted completeness-sweep verdicts the
     revel.completeness check recorded -- never from a successful regular sync;
  3. financial reconciliation, from the existing sales_reconciliation incidents
     and results (the same chat_sql verdict, same ±0.5%, same severities);
  4. business exceptions (no-data days, open tickets), counted separately.

PURE: built only from what the monitor already stored (latest results, active
incidents, source_status, check states). No database access, no incident is
created, changed, hidden or resolved here, and nothing here feeds AI Chat, MCP
or any trust gate. The legacy per-source / per-store `state` fields are left
exactly as they were; this only ADDS keys to the overview.
"""
from __future__ import annotations

from datetime import datetime, timedelta

# ── vocabulary ──────────────────────────────────────────────────────────────
HEALTHY, DEGRADED, FAILED, UNKNOWN = "HEALTHY", "DEGRADED", "FAILED", "UNKNOWN"
FRESH, STALE, PENDING = "FRESH", "STALE", "PENDING"

# Financial reconciliation (axis 4). A failing store-day is never RECONCILED.
RECONCILED, PAYMENT_TIMING, OPEN_TICKET, MISMATCH, NO_DATA = (
    "RECONCILED", "PAYMENT_TIMING_REVIEW", "OPEN_TICKET", "MISMATCH", "NO_DATA")
FIN_RANK = {MISMATCH: 6, NO_DATA: 5, OPEN_TICKET: 4, PAYMENT_TIMING: 3, PENDING: 2,
            UNKNOWN: 1, RECONCILED: 0}
FIN_BY_CATEGORY = {"payment_timing": PAYMENT_TIMING, "open_unpaid_tickets": OPEN_TICKET,
                   "no_data": NO_DATA}          # every other failing category: MISMATCH

# Business exceptions (axis 5): operational issues a manager resolves in the store
# or by confirmation (holiday closure, open ticket). Everything else from the
# reconciliation check is a financial exception.
BUSINESS_CATEGORIES = ("no_data", "open_unpaid_tickets")
RECON_CHECKS = ("sales_reconciliation", "network_reconciliation")
TECH_CHECKS = ("sync_freshness",)
COMPLETENESS_CHECK = "sync_completeness"
SEV_RANK = {"CRITICAL": 3, "HIGH": 2, "WARNING": 1}


def _ts(v) -> datetime | None:
    if not v:
        return None
    try:
        return datetime.fromisoformat(v)
    except ValueError:
        return None


def _check_state(checks: list[dict], name: str) -> str | None:
    return next((c["state"] for c in checks if c["check"] == name), None)


# ── axis 1 + 3: technical ───────────────────────────────────────────────────
def technical(sync: dict | None, fresh_result: str | None, check_state: str | None,
              now: datetime, max_age: timedelta) -> dict:
    """API connectivity (did the last sync attempts succeed) and freshness (is the
    synced window recent), for one store, from recorded sync_state evidence."""
    if check_state in (None, "UNKNOWN", "STALE"):
        why = "no current monitor evidence for the Revel sync"
        return {"state": UNKNOWN, "connectivity": UNKNOWN, "freshness": UNKNOWN, "reason": why,
                "last_success_at": None, "last_attempt_at": None, "window_end": None}
    res = {k: v for k, v in (sync or {}).items() if v and v.get("last_success_at")}
    if not sync or not res:
        # Older monitor data (before per-store evidence existed): fall back to the
        # store's sync_freshness verdict, which is itself technical evidence.
        st = {"OK": HEALTHY, "ACCEPTED": HEALTHY, "FAIL": FAILED, "PENDING": UNKNOWN}.get(fresh_result or "", UNKNOWN)
        return {"state": st, "connectivity": st if st != FAILED else UNKNOWN,
                "freshness": {HEALTHY: FRESH, FAILED: STALE}.get(st, UNKNOWN),
                "reason": None if st == HEALTHY else "no per-store sync evidence recorded",
                "last_success_at": None, "last_attempt_at": None, "window_end": None}
    statuses = [(v.get("status") or "").lower() for v in (sync or {}).values() if v]
    ok = [s in ("success", "ok") for s in statuses]
    connectivity = HEALTHY if ok and all(ok) else FAILED if not any(ok) else DEGRADED
    succ = [_ts(v["last_success_at"]) for v in res.values()]
    oldest = min(t for t in succ if t)
    never = sorted(set(sync or {}) - set(res))           # a resource that never synced
    freshness = FRESH if now - oldest <= max_age and not never else STALE
    if fresh_result == "PENDING":
        freshness = PENDING
    if connectivity == FAILED or freshness == STALE:
        state = FAILED
    elif connectivity == DEGRADED or freshness == PENDING:
        state = DEGRADED
    else:
        state = HEALTHY
    reasons = []
    if connectivity != HEALTHY:
        bad = [k for k, v in (sync or {}).items() if v and (v.get("status") or "").lower() not in ("success", "ok")]
        reasons.append(f"last sync attempt failed for {', '.join(bad) or 'one resource'}")
    if never:
        reasons.append(f"{', '.join(never)} never synced")
    elif freshness == STALE:
        reasons.append(f"oldest resource last synced {int((now - oldest).total_seconds() // 3600)} h ago")
    attempts = [_ts(v.get("last_attempt_at")) for v in (sync or {}).values() if v and v.get("last_attempt_at")]
    windows = [_ts(v.get("window_end")) for v in res.values() if v.get("window_end")]
    return {"state": state, "connectivity": connectivity, "freshness": freshness,
            "reason": "; ".join(reasons) or None,
            "last_success_at": max(t for t in succ if t).isoformat(),
            "last_attempt_at": max(attempts).isoformat() if attempts else None,
            "window_end": min(windows).isoformat() if windows else None}


# ── axis 2: completeness ────────────────────────────────────────────────────
def completeness(detail: dict | None, check_state: str | None, now: datetime,
                 max_age: timedelta) -> dict:
    """The store's persisted sweep verdict. Absent, unavailable or stale evidence
    is NOT_VERIFIED -- never VERIFIED, and never inferred from the regular sync."""
    if check_state in (None, "UNKNOWN", "STALE"):
        return {"status": "NOT_VERIFIED", "reason": "no current completeness check"}
    if not detail:
        return {"status": "NOT_VERIFIED", "reason": "no completeness sweep recorded"}
    d = dict(detail)
    started = _ts(d.get("started_at"))
    if d.get("status") in ("VERIFIED", "REPAIRED_VERIFIED") and (started is None or now - started > max_age):
        hours = int((now - started).total_seconds() // 3600) if started else None
        d.update(status="NOT_VERIFIED",
                 reason=f"last sweep {hours} h ago: stale" if hours is not None else "sweep time unknown")
    return d


# ── axis 4 + 5: financial reconciliation and business exceptions ────────────
def financial(store_incidents: list[dict], recon_results: list[dict]) -> dict:
    fin = [i for i in store_incidents if i["check_name"] in RECON_CHECKS]
    if fin:
        status = max((FIN_BY_CATEGORY.get(i.get("category") or "", MISMATCH) for i in fin),
                     key=FIN_RANK.__getitem__)
    else:
        newest = max((r.get("business_date") or "" for r in recon_results), default="")
        states = [r["state"] for r in recon_results if (r.get("business_date") or "") == newest]
        if not states:
            status = UNKNOWN
        elif "PENDING" in states:
            status = PENDING
        elif all(s in ("OK", "ACCEPTED") for s in states):
            status = RECONCILED
        else:            # a FAIL result with no open incident (e.g. acknowledged-then-closed): not reconciled
            status = MISMATCH
    return {"status": status,
            "dates": sorted({i.get("business_date") for i in fin if i.get("business_date")})}


def is_business(i: dict) -> bool:
    return (i.get("category") or "") in BUSINESS_CATEGORIES


def is_financial(i: dict) -> bool:
    return i["source"] == "revel" and i["check_name"] in RECON_CHECKS and not is_business(i)


# ── assembly ────────────────────────────────────────────────────────────────
def revel_axes(results: list[dict], incidents: list[dict], src_status: dict, checks: list[dict],
               now: datetime, cfg: dict) -> dict:
    """{"stores": {store_id: axes}, "summary": {...}} for every store Revel covers."""
    rcfg = cfg["revel"]
    sync_max = timedelta(hours=rcfg["sync_max_age_hours"])
    comp_max = timedelta(hours=rcfg.get("completeness_max_age_hours", 26))
    rev = (src_status.get("revel") or {}).get("detail") or {}
    comp_src = (src_status.get("revel_completeness") or {}).get("detail") or {}
    covered = [s["id"] for s in rev.get("covered_stores") or []]
    store_ids = sorted(set(covered) | {r["store_id"] for r in results
                                       if r["source"] == "revel" and r["store_id"] is not None})
    fresh_check = _check_state(checks, "revel.freshness")
    comp_check = _check_state(checks, "revel.completeness")
    stores = {}
    for est in store_ids:
        rs = [r for r in results if r["source"] == "revel" and r["store_id"] == est]
        inc = [i for i in incidents if i["source"] == "revel" and i["store_id"] == est]
        fr = next((r["state"] for r in rs if r["check_name"] in TECH_CHECKS), None)
        tech = technical((rev.get("stores_sync") or {}).get(str(est)), fr, fresh_check, now, sync_max)
        comp = completeness((comp_src.get("stores") or {}).get(str(est)) if comp_src.get("available", True)
                            else {"status": "NOT_VERIFIED", "reason": comp_src.get("reason")},
                            comp_check, now, comp_max)
        fin = financial(inc, [r for r in rs if r["check_name"] == "sales_reconciliation"])
        f_inc = [i for i in inc if is_financial(i)]
        b_inc = [i for i in inc if is_business(i)]
        worst = max((i["severity"] for i in f_inc + b_inc), key=SEV_RANK.__getitem__, default=None)
        stores[est] = {
            "technical": tech["state"], "connectivity": tech["connectivity"],
            "freshness": tech["freshness"], "technical_detail": tech,
            "completeness": comp,
            "financial": fin["status"], "financial_dates": fin["dates"],
            "exceptions": {"financial": len(f_inc), "business": len(b_inc),
                           "total": len(f_inc) + len(b_inc), "worst_severity": worst,
                           "incident_ids": [i["id"] for i in f_inc + b_inc]},
            # Technical / completeness incidents are reflected in their own axes; listed
            # here so they are never lost from the drill-down.
            "other_incident_ids": [i["id"] for i in inc if i not in f_inc and i not in b_inc],
        }
    open_all = [i for i in incidents if i.get("status") != "RESOLVED"]
    comp_dates = [_ts(d.get("finished_at")) for d in (comp_src.get("stores") or {}).values()
                  if d.get("finished_at")]
    newest_sweep = max((t for t in comp_dates if t), default=None)
    summary = {
        "stores": len(stores),
        "sync_healthy": sum(1 for s in stores.values() if s["technical"] == HEALTHY),
        "sync_failed": sum(1 for s in stores.values() if s["technical"] == FAILED),
        "sync_unknown": sum(1 for s in stores.values() if s["technical"] == UNKNOWN),
        "completeness_verified": sum(1 for s in stores.values()
                                     if s["completeness"]["status"] in ("VERIFIED", "REPAIRED_VERIFIED")),
        "completeness_attention": sum(1 for s in stores.values() if s["completeness"]["status"] in
                                      ("PARTIAL", "NEEDS_REVIEW", "RETRY_EXHAUSTED", "SOURCE_INCOMPLETE")),
        "completeness_not_verified": sum(1 for s in stores.values()
                                         if s["completeness"]["status"] == "NOT_VERIFIED"),
        "completeness_as_of": newest_sweep.isoformat() if newest_sweep else None,
        "completeness_available": bool(comp_src) and comp_src.get("available", True),
        "financial_exceptions": sum(1 for i in open_all if is_financial(i)),
        "financial_network_level": sum(1 for i in open_all if is_financial(i) and i["store_id"] is None),
        "business_exceptions": sum(1 for i in open_all
                                   if i["source"] in ("revel", "hme") and is_business(i)),
        "business_by_source": {src: sum(1 for i in open_all if i["source"] == src and is_business(i))
                               for src in ("revel", "hme")},
    }
    return {"stores": stores, "summary": summary}
