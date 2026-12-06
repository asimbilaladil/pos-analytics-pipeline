"""HME drive-thru: daily ingestion, network reconciliation, the scheduled retry,
and per-store trust for every VERIFIED-mapped location.

Timeline for business day D (America/Chicago), from the production timers:
  D+1 05:30  hme-daily-ingest (morning run)
  D+1 10:15  hme-reconciliation-retry (re-extracts D once sources settle)

Before morning_ready: no verdict (PENDING).
Between morning_ready and retry_ready:
  * no run at all, or a failed run               -> HIGH (ingestion problem)
  * unreconciled on settling checks only          -> PENDING "settling" (HME
    Trend/Outliers lag PA for hours after close; the retry normally fixes it)
  * unreconciled on any other check (goal D, row sums), or a store with
    NO_ACCESS                                     -> WARNING (visible, not pushed)
After retry_ready, anything still unreconciled or unverified -> HIGH, which is
what pushes an alert. A morning mismatch that the retry fixes therefore never
alerts, and a persistent one alerts once, after the retry.

A day whose network run failed ONLY on per-store checks is reconciled when a
STORE-SCOPED REPAIR is proven for every store those checks name (see
_repaired_stores: a later successful, reconciled, fresh scoped run for the same
date and HME store, whose own result is SUCCESS/OK, whose figures are the ones
now stored and satisfy the failed condition, and which nothing later
contradicts). Anything missing, ambiguous or inconsistent keeps the day FAILED;
a network-total check can never be repaired this way.
A store-day the business CONFIRMED closed (closures.store_days, a complete
record) is ACCEPTED only when HME genuinely has nothing for it (NO_DATA, or no
result in a run that covered the day; never NO_ACCESS / INGEST_ERROR / PARTIAL /
a mismatch) AND the sources show no trading (checks/closures.py).

Sources of truth: hme_ingest_run (network, store_scope IS NULL), the trust view
v_hme_store_day_trust_llm (per store-day: exactly what AI Chat and MCP serve),
and hme_store_ingest_result (the reason a store-day is not VERIFIED).
"""
from __future__ import annotations

from datetime import date, timedelta

from .. import clock
from ..config import closure_label
from ..model import (ACCEPTED, CRITICAL, FAIL, HIGH, OK, PENDING, SRC_HME, WARNING,
                     CheckResult)
from ..pg import rows
from . import closures

CHECK_DAY = "day_reconciliation"
CHECK_STORE = "store_day_trust"

_RUNS_SQL = """
SELECT run_id, business_date, attempt, status, reconciliation_ok, reconciliation_detail,
       store_count, verified_store_count, started_at, finished_at, loader_version, warnings
FROM hme_ingest_run
WHERE business_date BETWEEN %(lo)s AND %(hi)s AND store_scope IS NULL
ORDER BY business_date, run_id
"""

_MAPPED_SQL = """
SELECT m.hme_store_number, m.revel_establishment_id AS establishment_id, e.name AS store_name
FROM hme_store_mapping m JOIN establishments e ON e.id = m.revel_establishment_id
WHERE m.active AND m.mapping_status = 'VERIFIED'
ORDER BY m.revel_establishment_id
"""

_TRUST_SQL = """
SELECT establishment_id, business_date, trust_status, store_result_status, store_result_reason
FROM v_hme_store_day_trust_llm
WHERE business_date BETWEEN %(lo)s AND %(hi)s
"""

# The reason recorded by the LATEST network run per date (a scoped backfill may
# have fixed a store later; the trust view already accounts for that).
_RESULTS_SQL = """
SELECT DISTINCT ON (r.business_date, r.revel_establishment_id)
       r.business_date, r.revel_establishment_id AS establishment_id, r.hme_store_number,
       r.status, r.reason_code, r.detail, r.run_id
FROM hme_store_ingest_result r
JOIN hme_ingest_run h ON h.run_id = r.run_id AND h.store_scope IS NULL
WHERE r.business_date BETWEEN %(lo)s AND %(hi)s AND r.revel_establishment_id IS NOT NULL
  AND r.reason_code <> 'VERIFIED_KEPT'
ORDER BY r.business_date, r.revel_establishment_id, r.run_id DESC
"""

# Store-scoped runs (hme_backfill --only-store): candidate repairs. Audit rows of
# failed / dry-run attempts are read too; they never qualify.
_SCOPED_RUNS_SQL = """
/* hme_scoped_runs */
SELECT run_id, business_date, status, reconciliation_ok, reconciliation_detail, store_scope,
       started_at, finished_at, freshness_ok, tenant_scope_ok
FROM hme_ingest_run
WHERE business_date BETWEEN %(lo)s AND %(hi)s AND store_scope IS NOT NULL
ORDER BY business_date, run_id
"""

# EVERY store result (network and scoped runs) for the window.
_ALL_RESULTS_SQL = """
/* hme_all_store_results */
SELECT x.run_id, x.business_date, x.revel_establishment_id AS establishment_id,
       x.hme_store_number, x.status, x.reason_code
FROM hme_store_ingest_result x
WHERE x.business_date BETWEEN %(lo)s AND %(hi)s
  AND x.reason_code <> 'VERIFIED_KEPT'
ORDER BY x.business_date, x.run_id
"""

# Every extractor invocation and recovery decision (migration 73). Optional: a
# monitor without access (or a database before 73) still produces every verdict,
# just without the retry history.
_ATTEMPTS_SQL = """
/* hme_extract_attempts */
SELECT business_date, trigger, outcome, recoverable, login_failed, store_scope,
       finished_at, detail
FROM hme_extract_attempt
WHERE business_date BETWEEN %(lo)s AND %(hi)s
ORDER BY business_date, attempt_id
"""
AUTO_TRIGGERS = ("retry", "sweep")

# The figures currently stored (what AI Chat / MCP serve) and the run that wrote them.
_DAILY_SQL = """
/* hme_daily_rows */
SELECT hme_store_number, business_date, run_id, total_orders, total_cars
FROM hme_store_daily
WHERE business_date BETWEEN %(lo)s AND %(hi)s
"""


def _trend_values_ok(row) -> bool:
    return (row is not None and row.get("total_cars") is not None
            and row.get("total_orders") is not None
            and int(row["total_cars"]) == int(row["total_orders"]))


# Failed network checks that name the stores which differed, and how to prove the
# original condition holds for a store's repaired figures. Any other failed check
# (network totals, row sums, anything unknown) cannot be repaired per store.
PER_STORE_CHECKS = {
    # Trend Total Cars == PA Total Orders for the store.
    "trend_total_cars_matches_pa_total_orders_per_store": _trend_values_ok,
    # HME Goal D == goal history for the store: proven by the repair run's own
    # passing goal check (goal values are not stored in hme_store_daily).
    "goal_d_matches_pa_threshold": lambda row: row is not None,
}


def _failed_checks(run) -> list[str]:
    det = run.get("reconciliation_detail") or {}
    return [c.get("check") for c in det.get("checks", []) if c.get("ok") is False]


def _goal_stores(run) -> list[str]:
    for c in (run.get("reconciliation_detail") or {}).get("checks", []):
        if c.get("check") == "goal_d_matches_pa_threshold" and c.get("ok") is False:
            return list(c.get("stores") or [])
    return []


def _ok_result(r) -> bool:
    return r is not None and r["status"] == "SUCCESS" and r["reason_code"] == "OK"


def _repaired_stores(latest, scoped, all_results, daily, trust, mapped, d):
    """Prove a store-scoped repair for EVERY failed check of the latest network run.

    Returns ({hme_store_number: repair_run_id}, None) or (None, why). Fails closed:
      1. every failed check is a known per-store check that names its stores, and
         its observed count (when given) equals the number of stores named;
      2. each named HME store has exactly one active VERIFIED mapping;
      3. that store FAILED in the failed network run itself (its result there is not
         SUCCESS/OK) -- otherwise the check and the store results disagree;
      4. a store-scoped run for the SAME business date whose scope contains the SAME
         HME store number STARTED AFTER the failed network run finished, and
         succeeded, reconciled with every check passing (including each originally
         failed check, without naming the store), fresh and tenant-scoped;
      5. that run's own result for the store is SUCCESS/OK for the same
         establishment and store number;
      6. the stored figures were written by that run and satisfy the originally
         failed condition (e.g. Trend cars == PA orders);
      7. no later result for the store-day (any run) is anything but SUCCESS/OK;
      8. the store-day is VERIFIED in the trust view AI Chat and MCP use.
    """
    checks = (latest.get("reconciliation_detail") or {}).get("checks", [])
    failed = [c for c in checks if c.get("ok") is False]
    if not failed:
        return None, "no failed check to repair"
    numbers: dict[str, list] = {}
    for m in mapped:
        numbers.setdefault(str(m["hme_store_number"]), []).append(m["establishment_id"])
    need: dict[str, set[str]] = {}
    for c in failed:
        name = c.get("check")
        if name not in PER_STORE_CHECKS:
            return None, f"{name} is not attributable to stores"
        named = c.get("stores")
        if not isinstance(named, list) or not named:
            return None, f"{name} names no stores"
        named = {str(n) for n in named}
        obs = c.get("observed")
        if isinstance(obs, int) and not isinstance(obs, bool) and obs != len(named):
            return None, f"{name}: observed {obs} but {len(named)} store(s) named"
        for n in named:
            need.setdefault(n, set()).add(name)
    net_finished = latest.get("finished_at")
    if net_finished is None:
        return None, "failed network run has no finish time"
    net_res = {}
    for r in all_results:
        if r["run_id"] == latest["run_id"] and r.get("hme_store_number") is not None:
            net_res.setdefault(str(r["hme_store_number"]), []).append(r)
    repaired: dict[str, int] = {}
    for n, names in sorted(need.items()):
        ests = numbers.get(n, [])
        if len(ests) != 1:
            return None, f"HME store {n}: {'no' if not ests else 'ambiguous'} active VERIFIED mapping"
        est = ests[0]
        own = net_res.get(n, [])
        if len(own) != 1 or own[0]["establishment_id"] != est or _ok_result(own[0]):
            return None, f"HME store {n}: the failed network run does not record it as failed"
        cands = []
        for run in scoped:
            if str(n) not in [str(x) for x in (run.get("store_scope") or [])]:
                continue
            if run.get("started_at") is None or run["started_at"] <= net_finished:
                continue
            rchecks = (run.get("reconciliation_detail") or {}).get("checks", [])
            by_name = {c.get("check"): c for c in rchecks}
            if not (run["status"] == "succeeded" and run["reconciliation_ok"] is True
                    and run.get("freshness_ok") is True and run.get("tenant_scope_ok") is True
                    and rchecks and all(c.get("ok") is not False for c in rchecks)
                    and all(by_name.get(nm, {}).get("ok") is True
                            and n not in {str(x) for x in (by_name[nm].get("stores") or [])}
                            for nm in names)):
                continue
            mine = [r for r in all_results if r["run_id"] == run["run_id"]
                    and str(r.get("hme_store_number")) == n]
            if len(mine) == 1 and mine[0]["establishment_id"] == est and _ok_result(mine[0]):
                cands.append(run)
        if not cands:
            return None, f"HME store {n}: no successful store-scoped repair after run {latest['run_id']}"
        rep = cands[-1]
        later = [r for r in all_results if r["run_id"] > rep["run_id"]
                 and (r["establishment_id"] == est or str(r.get("hme_store_number")) == n)]
        if any(not _ok_result(r) for r in later):
            return None, f"HME store {n}: a later run contradicts repair run {rep['run_id']}"
        row = daily.get((n, d))
        if row is None or row.get("run_id") != rep["run_id"]:
            return None, f"HME store {n}: stored figures are not from repair run {rep['run_id']}"
        if not all(PER_STORE_CHECKS[nm](row) for nm in names):
            return None, f"HME store {n}: repaired figures do not satisfy {', '.join(sorted(names))}"
        t = trust.get((est, d))
        if not t or t["trust_status"] != "VERIFIED":
            return None, f"HME store {n}: store-day is not VERIFIED"
        repaired[n] = rep["run_id"]
    return repaired, None


def days_to_check(ctx, cfg) -> list[date]:
    """The lookback window PLUS the day of every still-open HME incident that
    has aged out of it (up to recheck_open_max_days). An incident resolves only
    when its own key is evaluated again and passes, so without this a store-day
    repaired after it left the window stayed OPEN forever (same defect as the
    Revel re-check, PR #46). Same verdict code; nothing resolves without evidence."""
    days = clock.closed_business_days(ctx.now, cfg["lookback_days"])
    today = clock.chicago(ctx.now).date()
    oldest = today - timedelta(days=cfg["recheck_open_max_days"])
    extra = set()
    for check in (CHECK_DAY, CHECK_STORE):
        for inc in ctx.store.active_incidents(SRC_HME, check):
            try:
                d = date.fromisoformat(inc["business_date"] or "")
            except ValueError:
                continue
            if d not in days and oldest <= d < today:
                extra.add(d)
    return days + sorted(extra, reverse=True)


def days(ctx) -> list[CheckResult]:
    cfg = ctx.cfg["hme"]
    pg = ctx.pg()
    lookback = days_to_check(ctx, cfg)
    lo, hi = min(lookback), max(lookback)
    p = {"lo": lo, "hi": hi}
    runs: dict[str, list[dict]] = {}
    for r in rows(pg, _RUNS_SQL, p):
        runs.setdefault(r["business_date"].isoformat(), []).append(r)
    mapped = rows(pg, _MAPPED_SQL)
    trust = {(r["establishment_id"], r["business_date"].isoformat()): r
             for r in rows(pg, _TRUST_SQL, p)}
    results = {(r["establishment_id"], r["business_date"].isoformat()): r
               for r in rows(pg, _RESULTS_SQL, p)}
    daily_error = None
    scoped: dict[str, list[dict]] = {}
    for r in rows(pg, _SCOPED_RUNS_SQL, p):
        scoped.setdefault(r["business_date"].isoformat(), []).append(r)
    all_results: dict[str, list[dict]] = {}
    for r in rows(pg, _ALL_RESULTS_SQL, p):
        all_results.setdefault(r["business_date"].isoformat(), []).append(r)
    attempts: dict[str, list[dict]] | None = {}
    try:
        for r in rows(pg, _ATTEMPTS_SQL, p):
            attempts.setdefault(r["business_date"].isoformat(), []).append(r)
    except Exception:
        pg.rollback()
        attempts = None
    try:
        daily = {(str(r["hme_store_number"]), r["business_date"].isoformat()): r
                 for r in rows(pg, _DAILY_SQL, p)}
    except Exception as e:
        # e.g. the monitor role lacks SELECT on hme_store_daily: no repair can be
        # proven (fail closed), every other verdict is still produced.
        pg.rollback()
        daily = None
        daily_error = f"stored HME figures not readable by the monitor ({type(e).__name__})"
    accepted_dates = cfg["accepted_dates"]
    accepted_stores = {int(k): v for k, v in cfg["accepted_stores"].items()}
    settling = set(cfg["settling_checks"])

    out: list[CheckResult] = []
    last_ok = None
    for day in lookback:
        d = day.isoformat()
        morning = clock.ready_at(day, cfg["morning_ready_local"])
        retry = clock.ready_at(day, cfg["retry_ready_local"])
        after_retry = ctx.now >= retry
        day_runs = runs.get(d, [])
        good = [r for r in day_runs if r["status"] in ("succeeded", "partial")]
        latest = good[-1] if good else None
        if latest and latest["reconciliation_ok"]:
            last_ok = max(last_ok or latest["finished_at"], latest["finished_at"])
        net = dict(source=SRC_HME, check=CHECK_DAY, business_date=d,
                   expected="network reconciled (all checks exact)")
        ev = {"runs": [{"run_id": r["run_id"], "status": r["status"],
                        "reconciliation_ok": r["reconciliation_ok"],
                        "finished_at": r["finished_at"].isoformat() if r["finished_at"] else None,
                        "failed_checks": _failed_checks(r)} for r in day_runs],
              "morning_ready": morning.isoformat(), "retry_ready": retry.isoformat()}

        if ctx.now < morning:
            out.append(CheckResult(state=PENDING, title="Awaiting HME morning ingestion", **net))
            out += [_store_pending(m, d, "Awaiting HME morning ingestion") for m in mapped]
            continue
        if d in accepted_dates:
            out.append(CheckResult(state=ACCEPTED, title=f"Accepted: {accepted_dates[d]}",
                                   evidence=ev, **net))
            out += [CheckResult(source=SRC_HME, check=CHECK_STORE, state=ACCEPTED,
                                store_id=m["establishment_id"], store_name=m["store_name"],
                                business_date=d, title=f"Accepted: {accepted_dates[d]}")
                    for m in mapped]
            continue

        failed = _failed_checks(latest) if latest else []
        rep = (None, "no network run")
        settling_only = bool(failed) and set(failed) <= settling
        day_att = None if attempts is None else attempts.get(d, [])
        ev["recovery"] = _recovery_status(day_att, None)
        if latest is None:
            failed_runs = [r for r in day_runs if r["status"] not in ("succeeded", "partial")]
            cat, title, actual = _day_failure(failed_runs, day_att)
            ev["affected_stores"] = [m["store_name"] for m in mapped]
            out.append(CheckResult(
                state=FAIL, severity=CRITICAL if after_retry else HIGH,
                category=cat, title=title,
                actual=f"{actual}; all {len(mapped)} mapped stores have no HME data",
                evidence=ev, actions=_actions("missing" if cat == "missing_ingestion" else cat),
                **net))
        elif latest["reconciliation_ok"]:
            out.append(CheckResult(state=OK, title="HME network reconciled", evidence=ev,
                                   actual=f"run {latest['run_id']} reconciled", **net))
        elif (rep := ((None, daily_error) if daily is None else
                      _repaired_stores(latest, scoped.get(d, []), all_results.get(d, []),
                                       daily, trust, mapped, d)))[0] is not None:
            repaired = rep[0]
            ev["repaired_hme_stores"] = repaired
            out.append(CheckResult(
                state=OK, title="HME network reconciled after store-scoped repair", evidence=ev,
                actual=(f"run {latest['run_id']} failed only on store(s) "
                        + ", ".join(f"{n} (repaired by run {r})" for n, r in repaired.items())),
                **net))
        elif not after_retry and settling_only:
            out.append(CheckResult(state=PENDING, category="settling",
                                   title="HME source settling; scheduled retry pending",
                                   evidence=ev, actual=", ".join(failed), **net))
        else:
            goal = "goal_d_matches_pa_threshold" in failed
            cat = ("goal_threshold_mismatch" if goal else
                   "settling_persisted" if settling_only else "reconciliation_failed")
            ev["goal_mismatch_hme_stores"] = _goal_stores(latest)
            ev["scoped_repair_not_accepted"] = rep[1]
            out.append(CheckResult(
                state=FAIL, severity=HIGH if after_retry else WARNING, category=cat,
                title=("HME day unreconciled after scheduled retry" if after_retry
                       else "HME day unreconciled (retry pending)"),
                actual=f"failed: {', '.join(failed)}",
                difference=_diff(latest), evidence=ev, actions=_actions(cat), **net))

        for m in mapped:
            out.append(_store_result(ctx, m, d, trust, results, all_results.get(d, []),
                                     after_retry, accepted_stores, settling_only, latest,
                                     day_att))
    ctx.source_status(SRC_HME, last_ok, {
        "mapped_stores": len(mapped),
        # Authoritative coverage for the dashboard: active VERIFIED hme_store_mapping rows.
        "covered_stores": [{"id": m["establishment_id"], "name": m["store_name"]} for m in mapped]})
    return out


def _day_failure(failed_runs, day_att):
    """(category, title, actual) for a day with no loaded network run. Names the
    failure class: a refused extract (validation), a login problem, or another
    ingestion failure. Every store of the day is covered by THIS incident."""
    if not failed_runs:
        return "missing_ingestion", "No HME ingestion run for the day", "no run"
    last = None
    for a in reversed(day_att or []):
        if a["outcome"] not in ("ESCALATED",):
            last = a
            break
    warn = " ".join((failed_runs[-1].get("warnings") or []))
    outcome = (last or {}).get("outcome")
    if outcome in ("LOGIN_REJECTED", "SKIPPED_LOGIN_GUARD") or "LOGIN" in warn.upper():
        return ("login_rejected", "HME login rejected: automatic retries stopped",
                f"{len(failed_runs)} failed run(s); {warn[:160] or outcome}")
    if outcome == "NOT_FRESH" or "rc=3" in warn:
        flags = ((last or {}).get("detail") or {}).get("failed_freshness_flags") or []
        if not flags and "not fresh:" in warn:
            flags = [warn.split("not fresh:", 1)[1].split("]")[0].strip()]
        return ("extract_refused", "HME extract refused by validation for the day",
                "extract refused: " + (", ".join(flags) if flags else "source not fresh"))
    return ("ingestion_failed", "HME ingestion failed for the day",
            f"{len(failed_runs)} failed run(s); {warn[:160] or 'no detail'}")


def _recovery_status(day_att, hme_store):
    """Retry history for a date (optionally one HME store): automatic attempts,
    the last one, and whether recovery was escalated for review. None when the
    attempt audit is unavailable."""
    if day_att is None:
        return None
    rel = [a for a in day_att
           if hme_store is None or a.get("store_scope") is None
           or str(hme_store) in [str(x) for x in a["store_scope"]]]
    auto = [a for a in rel if a["trigger"] in AUTO_TRIGGERS
            and a["outcome"] not in ("ESCALATED", "SKIPPED_LOGIN_GUARD")]
    last = rel[-1] if rel else None
    esc = [a for a in rel if a["outcome"] == "ESCALATED"]
    return {"attempts": len(rel), "automatic_attempts": len(auto),
            "last_attempt_at": last["finished_at"].isoformat() if last else None,
            "last_attempt_trigger": last["trigger"] if last else None,
            "last_attempt_outcome": last["outcome"] if last else None,
            "escalated": bool(esc and (not auto or esc[-1]["finished_at"] >= auto[-1]["finished_at"]))}


def _goal_actual(detail) -> str | None:
    for v in (detail or {}).get("unverified_datasets") or []:
        try:
            return (f"goal buckets {v['goal_bucket_cars']} cars vs Performance Analysis "
                    f"{v['pa_total_orders']} orders ({int(v['difference']):+d})")
        except (KeyError, TypeError, ValueError):
            continue
    return None


def _diff(run) -> str | None:
    parts = []
    for c in (run.get("reconciliation_detail") or {}).get("checks", []):
        if c.get("ok") is False:
            parts.append(f"{c.get('check')}: observed {c.get('observed')} vs expected "
                         f"{c.get('expected')}")
    return "; ".join(parts) or None


def _store_pending(m, d, title) -> CheckResult:
    return CheckResult(source=SRC_HME, check=CHECK_STORE, state=PENDING,
                       store_id=m["establishment_id"], store_name=m["store_name"],
                       business_date=d, title=title)


def _closure_gate(ctx, est, d, t, res, day_results, latest):
    """(record, why_not) for a configured closure on a NON-VERIFIED store-day.

    HME must show a genuine absence: the latest network result is NO_DATA (status
    FAILED), or there is no result at all although a network run covered the day;
    and NO result for the store-day in ANY run (network or scoped) says anything
    else (NO_ACCESS, INGEST_ERROR, RECONCILIATION_MISMATCH, PARTIAL, ...). Then the
    source evidence (checks/closures.py) must show no trading."""
    rec, why, ev = closures.evidence(ctx, est, d)
    if rec is None:
        return None, why, ev
    why = list(why)
    if latest is None:
        why.insert(0, "no successful network run covered the day")
    elif res:
        if not (res.get("reason_code") == "NO_DATA" and res.get("status") == "FAILED"):
            why.insert(0, f"HME result is {res.get('status')}/{res.get('reason_code')}, not NO_DATA")
    elif t:
        why.insert(0, f"HME trust row exists ({t.get('trust_status')})")
    other = sorted({f"{r['status']}/{r['reason_code']}" for r in day_results
                    if r["establishment_id"] == est
                    and not (r["reason_code"] == "NO_DATA" and r["status"] == "FAILED")})
    if other:
        why.insert(0, "HME recorded " + ", ".join(other) + " for the store-day")
    return rec, why, ev


def _store_result(ctx, m, d, trust, results, day_results, after_retry, accepted, settling_only,
                  latest, day_att=None):
    est = m["establishment_id"]
    base = dict(source=SRC_HME, check=CHECK_STORE, store_id=est, store_name=m["store_name"],
                business_date=d, expected="store-day VERIFIED")
    if est in accepted:
        return CheckResult(state=ACCEPTED, title=f"Excluded: {accepted[est]}", **base)
    t = trust.get((est, d))
    if t and t["trust_status"] == "VERIFIED":
        rec, why, cev = closures.evidence(ctx, est, d)
        if rec is not None and int(cev.get("revel_trading_orders") or 0) > 0:
            # VERIFIED HME figures always stand (never ACCEPTED). If Revel also shows
            # trading, the closure record is wrong: flag it so it is corrected.
            return CheckResult(state=FAIL, severity=WARNING, category="closure_contradicted",
                               title="Closure on file but the store traded (HME verified, Revel orders)",
                               actual="store-day VERIFIED", evidence={**cev, "why": why},
                               actions=["Correct closures.store_days: the store traded."],
                               **base)
        return CheckResult(state=OK, title="HME store-day verified", **base)
    res = results.get((est, d)) or {}
    reason = res.get("reason_code") or (t or {}).get("store_result_reason")
    status = res.get("status") or (t or {}).get("store_result_status")
    detail = res.get("detail") or {}
    ev = {"hme_store_number": m["hme_store_number"], "trust_status": (t or {}).get("trust_status"),
          "store_result_status": status, "store_result_reason": reason, "detail": detail,
          "run_id": res.get("run_id")}
    rec, why, cev = _closure_gate(ctx, est, d, t, res, day_results, latest)
    if rec is not None and not why:
        # Business-confirmed closure AND every source shows a genuine absence.
        return CheckResult(state=ACCEPTED, title=f"Closed: {closure_label(rec)}",
                           evidence={**ev, **cev}, **base)
    if rec is not None:
        ev["closure_not_accepted"] = why
        ev["closure"] = rec
    ev["recovery"] = _recovery_status(day_att, m["hme_store_number"])
    if latest is None and not t:
        # The whole day failed: ONE day-level incident covers every store (it names
        # them and the failed rule). No per-store incident is raised -- 11
        # identical store incidents for one global failure hid the real cause.
        # PENDING never resolves an incident already open for this store-day.
        return CheckResult(state=PENDING, category="covered_by_day",
                           title="No HME data for the store-day: covered by the day-level incident",
                           actual="no data", evidence=ev, **base)
    cat = {"RECONCILIATION_MISMATCH": "store_reconciliation_mismatch",
           "GOAL_UNVERIFIED": "goal_unverified",
           "NO_ACCESS": "no_access", "NO_DATA": "no_data",
           "INGEST_ERROR": "ingest_error"}.get(reason or "", "missing")
    if not after_retry and cat == "store_reconciliation_mismatch" and settling_only:
        return CheckResult(state=PENDING, category="settling",
                           title="HME store figures settling; retry pending", evidence=ev, **base)
    title = {
        "goal_unverified": "HME goal counts do not match Performance Analysis",
        "store_reconciliation_mismatch": "HME store-day did not reconcile",
        "no_access": "HME store not visible to the account (NO_ACCESS)",
        "no_data": "HME returned no data for the store",
        "ingest_error": "HME store ingestion error",
        "missing": "HME store-day missing",
    }[cat]
    actual = f"{status or 'no row'} / {reason or 'no trust row'}"
    if cat == "goal_unverified":
        actual = _goal_actual(detail) or actual
        ev["validation_rule"] = "goal buckets A..E must equal Performance Analysis total orders"
        ev["data_state"] = ("figures loaded and preserved as PARTIAL; goal data rejected; "
                            "not served by AI Chat / MCP until verified")
    if (ev.get("recovery") or {}).get("escalated"):
        title += ": automatic recovery exhausted"
    return CheckResult(state=FAIL, severity=HIGH if after_retry else WARNING, category=cat,
                       title=title + ("" if after_retry else " (retry pending)"),
                       actual=actual, evidence=ev, actions=_actions(cat), **base)


def _actions(cat: str) -> list[str]:
    excluded = ("AI Chat and MCP exclude UNVERIFIED HME store-days; nothing is served "
                "from them until a reconciled run exists.")
    return {
        "missing": [
            "Check `systemctl status hme-daily-ingest hme-reconciliation-retry` and the logs "
            "in /var/lib/laynes/hme/logs/.",
            "Do not trigger ingestion from the monitor. Re-run manually only after the cause "
            "is understood (lock free, no concurrent HME job).", excluded],
        "goal_threshold_mismatch": [
            "HME reported goal values that differ from goal history (see hme_goal_conflict "
            "for the business date). Confirm in the HME portal whether goals were changed.",
            "If the goal change is real, record it through the goal-history procedure; if "
            "the observation is wrong, leave the day unreconciled.", excluded],
        "settling_persisted": [
            "HME Trend/Outliers still differ from PA after the 10:15 retry. Compare the "
            "retry log with the raw extract for the date.",
            "A later backfill for the date may reconcile it once HME settles; run it "
            "manually only with approval.", excluded],
        "reconciliation_failed": [
            "A non-settling reconciliation check failed. Read the retry log and "
            "reconciliation_detail for the run before anything else.", excluded],
        "store_reconciliation_mismatch": [
            "This store's figures differ between HME reports. See the day incident and "
            "the store's row in hme_store_ingest_result.", excluded],
        "no_access": [
            "The HME account cannot see this store for the day. Check the store's access "
            "in the HME portal (user/store permissions).", excluded],
        "no_data": ["HME returned no rows for the store: confirm whether it traded.", excluded],
        "goal_unverified": [
            "HME's goal report counted a different number of cars than Performance "
            "Analysis for this store-day. Its figures are stored as PARTIAL and its goal "
            "observation was not applied to goal history.",
            "The 10:15 retry and the gap sweep re-extract it automatically (bounded). If the "
            "difference persists after escalation, compare the two reports in the HME portal "
            "before accepting either number.", excluded],
        "extract_refused": [
            "The extractor refused the whole day on a validation rule named in 'actual' "
            "(a wrong-date-range capture, coverage, or an unsettled source). Read the "
            "attempt log in /var/lib/laynes/hme/logs/ for the date.",
            "The retry and gap sweep re-extract recoverable refusals automatically (bounded); "
            "see evidence.recovery for attempts and escalation.", excluded],
        "login_rejected": [
            "HME rejected the integration login. Automatic logins are stopped (HME locks "
            "the account after 5 failed attempts).",
            "Check the account in the HME portal and update /etc/laynes/hme-downloader.env; "
            "updating that file re-enables automatic retries.", excluded],
        "ingestion_failed": [
            "The day failed for a reason automatic recovery does not retry. Read the ingest "
            "log for the date before anything else.", excluded],
        "ingest_error": ["Read the ingest log for the run; the store row failed to load.",
                         excluded],
    }.get(cat, [excluded])

