#!/usr/bin/env python3
"""Load canonical HME facts produced by the separate downloader application.

    venv/bin/python hme_load.py --date 2026-09-14
    venv/bin/python hme_load.py --date 2026-09-14 --dry-run

Reads $HME_RAW_DIR/<date>/querydata-facts.json (written by
/opt/hme-report-downloader/hme_querydata.py) and upserts it into the canonical
HME tables. Idempotent: re-running the same day overwrites that day's rows and
leaves other days untouched.

Fail-closed rules enforced here as well as in the extractor, because the loader
is the last gate before data becomes queryable:

  * every store number in the payload must exist in hme_store_mapping
  * the payload's tenant_scope_ok must be true
  * business_date must equal requested_date
  * store count must match the active mapper inventory

Nothing token-shaped is ever read from the payload or written to the database.
"""
import argparse
import datetime
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from dotenv import load_dotenv  # noqa: E402

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"), override=False)
import psycopg2  # noqa: E402
import psycopg2.extras  # noqa: E402

LOADER_VERSION = "hme_load/1.8.0"
RAW_DIR = os.environ.get("HME_RAW_DIR", "/var/lib/laynes/hme/raw")
FORBIDDEN_KEYS = ("token", "id_token", "ctx_token", "cookie", "password", "authorization")


class LoadAborted(Exception):
    pass


class StoreNotInExtract(LoadAborted):
    """Store-scoped load: the scoped store returned no rows for the date.
    Nothing is written; the date stays failed (retryable)."""


def scope_doc(doc, stores):
    """A copy of an extract keeping ONLY the given HME store numbers' rows.
    Source totals are recomputed over those rows, so the day-level checks in
    reconcile() measure exactly what is loaded -- with the same tolerances."""
    import copy
    keep = {str(s) for s in stores}
    d = copy.deepcopy(doc)
    for k in list(d["facts"]):
        d["facts"][k] = [r for r in d["facts"][k] if str(r["hme_store_number"]) in keep]
    tots = d.get("source_totals") or {}

    def _strict_sum(rows, col):
        # A missing store value makes the recomputed total unknown (None), never
        # a smaller number: the day-level check then fails closed instead of
        # comparing against a total that silently treated "missing" as 0.
        vals = [r.get(col) for r in rows]
        return None if any(v is None for v in vals) else sum(vals)

    sd = d["facts"].get("store_daily") or []
    if tots.get("store_daily"):
        for col in ("total_orders", "regular_orders", "disastrous_orders"):
            if col in tots["store_daily"]:
                tots["store_daily"][col] = _strict_sum(sd, col)
    od = d["facts"].get("outliers_daily") or []
    if tots.get("outliers_daily") and "car_departures" in tots["outliers_daily"]:
        tots["outliers_daily"]["car_departures"] = _strict_sum(od, "car_departures")
    q = d.get("quarantined_facts") or {}
    for k in list(q):
        q[k] = [r for r in (q[k] or []) if str(r.get("hme_store_number")) in keep]
    if "store_validation" in d:
        d["store_validation"] = [v for v in (d.get("store_validation") or [])
                                 if str(v.get("hme_store_number")) in keep]
    c = dict(d.get("completeness") or {})
    c["missing_verified_detail"] = [m for m in (c.get("missing_verified_detail") or [])
                                    if str(m.get("hme_store_number")) in keep]
    c["store_scope"] = sorted(keep)
    d["completeness"] = c
    return d


# ── per-store grading (partial-store policy) ────────────────────────────────
FACT_SETS = ("store_daily", "outliers_daily", "trend_store_daily", "goal_observations")
_MISSING_REASON = {"NOT_VISIBLE": "NO_ACCESS", "NO_DATA": "NO_DATA"}


def _is_empty_row(fact_set, r):
    """A store row that carries no measure at all. Never written: an upsert of
    it would overwrite a valid historical row with NULLs, and an empty row is
    absence, not zero."""
    keys = {
        "store_daily": ("total_orders", "lane_total_avg_seconds", "lane_queue_avg_seconds"),
        "outliers_daily": ("all_car_records", "car_departures", "total_outliers"),
        "trend_store_daily": ("total_cars", "avg_time_seconds"),
        "goal_observations": ("goal_a_seconds", "goal_b_seconds", "goal_c_seconds",
                              "goal_d_seconds"),
    }.get(fact_set, ())
    return bool(keys) and all(r.get(k) is None for k in keys)


def drop_empty_rows(doc):
    """Remove measure-less rows from every fact set in place. Returns
    {fact_set: [store numbers dropped]} for the run record."""
    dropped = {}
    for fs in FACT_SETS:
        rows = doc["facts"].get(fs) or []
        keep = [r for r in rows if not _is_empty_row(fs, r)]
        gone = [str(r["hme_store_number"]) for r in rows if _is_empty_row(fs, r)]
        if gone:
            dropped[fs] = gone
            doc["facts"][fs] = keep
    return dropped


def unverified_datasets(doc):
    """{hme_store_number: [validation records]} from the extractor's
    store_validation (hme_querydata >= 1.9.0). Only UNVERIFIED goal datasets
    whose rows were actually quarantined count: a record without its quarantined
    row (or a quarantined row without a record) is inconsistent and refused by
    validate_store_validation()."""
    out = {}
    for v in doc.get("store_validation") or []:
        out.setdefault(str(v.get("hme_store_number")), []).append(v)
    return out


def validate_store_validation(doc):
    """Fail closed on a malformed per-store validation section. Returns the
    HME store numbers whose goal observation was quarantined."""
    sv = doc.get("store_validation")
    q = (doc.get("quarantined_facts") or {})
    if sv is None and not q:
        return set()                       # extractor < 1.9.0: nothing to validate
    if not isinstance(sv, list):
        raise LoadAborted("store_validation is not a list; refusing to load")
    unknown_q = set(q) - {"goal_observations"}
    if unknown_q:
        raise LoadAborted(f"quarantined fact set(s) {sorted(unknown_q)} are not supported; "
                          f"refusing to load")
    qrows = q.get("goal_observations") or []
    qstores = [str(r.get("hme_store_number")) for r in qrows]
    if len(qstores) != len(set(qstores)):
        raise LoadAborted("duplicate quarantined goal rows for one store; refusing to load")
    named = set()
    for v in sv:
        if not isinstance(v, dict) or v.get("dataset") != "goal_observations" \
                or v.get("status") != "UNVERIFIED" or not v.get("reason_code"):
            raise LoadAborted(f"unsupported store_validation entry {v!r}; refusing to load")
        named.add(str(v.get("hme_store_number")))
    if named != set(qstores):
        raise LoadAborted(f"store_validation names {sorted(named)} but quarantined goal rows "
                          f"are for {sorted(set(qstores))}; refusing to load")
    goal_left = {str(r["hme_store_number"]) for r in doc["facts"].get("goal_observations") or []}
    if named & goal_left:
        raise LoadAborted(f"store(s) {sorted(named & goal_left)} are both quarantined and "
                          f"present in goal_observations; refusing to load")
    pa = {str(r["hme_store_number"]) for r in doc["facts"].get("store_daily") or []}
    if named - pa:
        raise LoadAborted(f"quarantined goal store(s) {sorted(named - pa)} have no Performance "
                          f"Analysis row; refusing to load")
    return named


def grade_stores(doc, mapping, establishments, recon):
    """One result per Laynes establishment: SUCCESS / PARTIAL / SKIPPED / FAILED.

    mapping: [{hme_store_number, revel_establishment_id, mapping_status}] (active)
    establishments: [establishment_id] -- every Laynes store
    recon: the reconcile() detail for the day.
    Pure: no database access, so the policy is testable on its own.

    A store whose goal observation the extractor quarantined (store_validation)
    is PARTIAL / GOAL_UNVERIFIED when everything else about it passed: its PA,
    Trend and Outliers rows load and are preserved, but it is never SUCCESS, so
    the trust view never serves it as VERIFIED. Any other problem at the same
    store (a missing fact set, a failed check) takes precedence.
    """
    present = {fs: {str(r["hme_store_number"]) for r in (doc["facts"].get(fs) or [])}
               for fs in FACT_SETS}
    missing_detail = {m["hme_store_number"]: m["reason"]
                      for m in ((doc.get("completeness") or {})
                                .get("missing_verified_detail") or [])}
    per_store_mismatch = set()
    day_failed = []
    for c in recon.get("checks", []):
        if c["ok"]:
            continue
        if c["check"] in ("trend_total_cars_matches_pa_total_orders_per_store",
                          "goal_d_matches_pa_threshold"):
            per_store_mismatch |= set(c.get("stores") or [])
        else:
            day_failed.append(c["check"])
    verified = {m["revel_establishment_id"]: m for m in mapping
                if (m["mapping_status"] or "").upper() == "VERIFIED"
                and m["revel_establishment_id"] is not None}
    validation = unverified_datasets(doc)
    out = []
    for est in sorted(establishments):
        m = verified.get(est)
        if m is None:
            out.append({"revel_establishment_id": est, "hme_store_number": None,
                        "status": "SKIPPED", "reason_code": "UNMAPPED",
                        "detail": {"note": "no VERIFIED HME mapping; never guessed"}})
            continue
        sn = str(m["hme_store_number"])
        have = [fs for fs in FACT_SETS if sn in present[fs]]
        if not have:
            reason = _MISSING_REASON.get(missing_detail.get(sn), "NO_DATA")
            out.append({"revel_establishment_id": est, "hme_store_number": sn,
                        "status": "FAILED", "reason_code": reason,
                        "detail": {"extractor_reason": missing_detail.get(sn)}})
            continue
        quarantined = validation.get(sn) or []
        lacking = [fs for fs in FACT_SETS if fs not in have
                   and not (fs == "goal_observations" and quarantined)]
        if lacking:
            det = {"missing_fact_sets": lacking}
            if quarantined:
                det["unverified_datasets"] = quarantined
            out.append({"revel_establishment_id": est, "hme_store_number": sn,
                        "status": "PARTIAL", "reason_code": "FACT_SET_MISSING",
                        "detail": det})
        elif sn in per_store_mismatch or day_failed:
            det = {"store_check_failed": sn in per_store_mismatch,
                   "day_checks_failed": day_failed}
            if quarantined:
                det["unverified_datasets"] = quarantined
            out.append({"revel_establishment_id": est, "hme_store_number": sn,
                        "status": "PARTIAL", "reason_code": "RECONCILIATION_MISMATCH",
                        "detail": det})
        elif quarantined:
            out.append({"revel_establishment_id": est, "hme_store_number": sn,
                        "status": "PARTIAL", "reason_code": "GOAL_UNVERIFIED",
                        "detail": {"store_check_failed": False, "day_checks_failed": [],
                                   "metrics_checks_passed": True,
                                   "unverified_datasets": quarantined}})
        else:
            out.append({"revel_establishment_id": est, "hme_store_number": sn,
                        "status": "SUCCESS", "reason_code": "OK", "detail": None})
    return out


def summarise_results(results):
    by = {}
    for r in results:
        by.setdefault(r["status"], []).append(r["revel_establishment_id"])
    return {k: sorted(v) for k, v in sorted(by.items())}


def connect():
    return psycopg2.connect(
        host=os.environ["DB_HOST"], port=os.environ["DB_PORT"],
        dbname=os.environ["DB_NAME"], user=os.environ["DB_USER"],
        password=os.environ["DB_PASS"])


def assert_no_secrets(doc):
    """Defence in depth: refuse to persist a payload carrying credential-shaped keys."""
    def walk(node, path=""):
        if isinstance(node, dict):
            for k, v in node.items():
                if any(f in str(k).lower() for f in FORBIDDEN_KEYS):
                    raise LoadAborted(f"payload contains forbidden key at {path}.{k}")
                walk(v, f"{path}.{k}")
        elif isinstance(node, list):
            for i, v in enumerate(node):
                walk(v, f"{path}[{i}]")
    walk(doc)


def reconcile(doc):
    """Cross-check independent HME measures for the same day.

    Deliberately does NOT force regular + disastrous == total: those are
    independent DAX buckets and a small residual is a real source property.
    """
    sd = {r["hme_store_number"]: r for r in doc["facts"].get("store_daily", [])}
    od = {r["hme_store_number"]: r for r in doc["facts"].get("outliers_daily", [])}
    td = {r["hme_store_number"]: r for r in doc["facts"].get("trend_store_daily", [])}
    checks, warnings = [], []

    def add(name, ok, got, exp, note=None):
        checks.append({"check": name, "ok": bool(ok), "observed": got,
                       "expected": exp, "note": note})

    tot = (doc.get("source_totals") or {}).get("store_daily") or {}
    otot = (doc.get("source_totals") or {}).get("outliers_daily") or {}

    # 1. Performance Analysis total vs Outliers car departures (independent queries)
    add("pa_total_orders_vs_outliers_car_departures",
        tot.get("total_orders") == otot.get("car_departures"),
        otot.get("car_departures"), tot.get("total_orders"))

    # 2. Sum of store rows vs the source's own grand total
    ssum = sum(r["total_orders"] or 0 for r in sd.values())
    add("store_rows_sum_vs_source_total", ssum == (tot.get("total_orders") or -1),
        ssum, tot.get("total_orders"))

    # 3. Trend total_cars agrees with PA total_orders per store
    mismatch = [s for s in sd if s in td
                and sd[s]["total_orders"] is not None
                and td[s]["total_cars"] is not None
                and sd[s]["total_orders"] != td[s]["total_cars"]]
    add("trend_total_cars_matches_pa_total_orders_per_store",
        not mismatch, len(mismatch), 0,
        None if not mismatch else f"stores differing: {mismatch[:5]}")
    checks[-1]["stores"] = sorted(mismatch)

    # 4. Regular + Disastrous vs Total -- recorded, never corrected
    delta = (tot.get("total_orders") or 0) - ((tot.get("regular_orders") or 0)
                                              + (tot.get("disastrous_orders") or 0))
    checks.append({"check": "regular_plus_disastrous_vs_total",
                   "ok": True, "observed": delta, "expected": "not enforced",
                   "note": ("independent DAX buckets; residual recorded as a source "
                            f"property, not corrected (delta={delta})")})
    if delta:
        warnings.append(f"regular+disastrous differs from total by {delta} "
                        f"(source bucket distinction, not corrected)")

    # 5. Goals observed for the day agree with the PA threshold (Goal D)
    goals = {r["hme_store_number"]: r for r in doc["facts"].get("goal_observations", [])}
    gmis = [s for s in sd if s in goals
            and sd[s].get("lane_total_goal_d_seconds") is not None
            and goals[s].get("goal_d_seconds") is not None
            and sd[s]["lane_total_goal_d_seconds"] != goals[s]["goal_d_seconds"]]
    add("goal_d_matches_pa_threshold", not gmis, len(gmis), 0,
        None if not gmis else f"stores differing: {gmis[:5]}")
    checks[-1]["stores"] = sorted(gmis)

    ok = all(c["ok"] for c in checks)
    return ok, {"checks": checks, "warnings": warnings}


def record_failed_run(conn, business_date, *, status, reason, attempt=1,
                      started_at=None, tenant_scope_ok=None, freshness=None,
                      extractor_version=None, store_scope=None):
    """Record an attempt that never reached a successful load.

    Committed on its own connection state so a failure is still auditable. Only
    non-sensitive text is stored -- never a token, cookie, or credential.
    """
    if status not in ("failed", "aborted_tenant_scope", "partial"):
        raise ValueError(f"unexpected failure status {status!r}")
    cur = conn.cursor()
    # store_scope is only ever named for a store-scoped run, so the normal
    # path works on a database with or without migration 64.
    scope_col, scope_val = ((", store_scope", ",%s") if store_scope else ("", ""))
    cur.execute(f"""
        INSERT INTO hme_ingest_run (business_date, requested_date, source,
            source_reports, started_at, finished_at, tenant_scope_ok, store_count,
            rows_received, rows_written, reconciliation_ok, status, warnings,
            attempt, extractor_version, loader_version, freshness_ok, freshness_detail
            {scope_col})
        VALUES (%s,%s,'powerbi_querydata',%s,%s,now(),%s,NULL,NULL,0,NULL,%s,%s,
                %s,%s,%s,%s,%s{scope_val})
        RETURNING run_id
    """, (business_date, business_date, [],
          started_at or datetime.datetime.now(datetime.timezone.utc),
          tenant_scope_ok, status, [reason[:500]], attempt,
          extractor_version, LOADER_VERSION,
          None if freshness is None else bool(freshness.get("ok")),
          None if freshness is None else json.dumps(freshness))
        + ((sorted(str(x) for x in store_scope),) if store_scope else ()))
    run_id = cur.fetchone()[0]
    conn.commit()
    return run_id


GOAL_COLS = ("goal_a_seconds", "goal_b_seconds", "goal_c_seconds", "goal_d_seconds")


def _goal_vals(row):
    return tuple(row.get(c) for c in GOAL_COLS)


def _record_goal_conflict(cur, sn, obs_date, vals, existing, reason, run_id):
    """Case B: never rewrite history; park the disagreement for human review."""
    ex_from = ex_to = None
    ex_vals = (None, None, None, None)
    if existing:
        ex_from, ex_to = existing[0], existing[1]
        ex_vals = tuple(existing[2:6])
    cur.execute("""
        INSERT INTO hme_goal_conflict (hme_store_number, observed_date,
            observed_goal_a, observed_goal_b, observed_goal_c, observed_goal_d,
            existing_from, existing_to,
            existing_goal_a, existing_goal_b, existing_goal_c, existing_goal_d,
            reason, run_id)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (hme_store_number, observed_date, reason) DO NOTHING
    """, (sn, obs_date, *vals, ex_from, ex_to, *ex_vals, reason, run_id))


def _close_and_open(cur, sn, obs_date, vals, run_id):
    """Case D: close the open period the day before, open a new forward period."""
    cur.execute(
        "UPDATE hme_goal_history SET effective_to_date = %s "
        "WHERE hme_store_number = %s AND effective_to_date IS NULL",
        (obs_date - datetime.timedelta(days=1), sn))
    cur.execute(
        "INSERT INTO hme_goal_history (hme_store_number, effective_from_date, "
        "  goal_a_seconds, goal_b_seconds, goal_c_seconds, goal_d_seconds, "
        "  observed_run_id) VALUES (%s,%s,%s,%s,%s,%s,%s) "
        "ON CONFLICT (hme_store_number, effective_from_date) DO NOTHING",
        (sn, obs_date, *vals, run_id))
    return "opened"


GOAL_FAILED_CHECK_REASON = "observation_fails_pa_goal_d_check"


def goal_d_failed_stores(recon) -> set:
    """HME store numbers whose goal observation for the day disagreed with the
    store's own Performance Analysis threshold (goal_d_matches_pa_threshold)."""
    out = set()
    for c in (recon or {}).get("checks", []):
        if c.get("check") == "goal_d_matches_pa_threshold" and not c.get("ok"):
            out |= {str(x) for x in c.get("stores") or []}
    return out


def reject_goal_observation(cur, obs, obs_date, run_id):
    """A goal observation that FAILED its own reconciliation check is evidence,
    not history: it is parked in hme_goal_conflict for audit (with the period
    history currently records for that date, if any) and hme_goal_history is
    left exactly as it was -- no period is closed, opened or extended.

    Before 1.7.0 such an observation went through apply_goal_observation like
    any other, so Mission Bend's 2026-11-03 and 2026-11-06 Multi-report goals
    (D=289, while the same day's Performance Analysis threshold was 285) closed
    the 285 period and opened one-day 289 periods.
    """
    sn = obs["hme_store_number"]
    cur.execute("""SELECT effective_from_date, effective_to_date,
                          goal_a_seconds, goal_b_seconds, goal_c_seconds, goal_d_seconds
                   FROM hme_goal_history
                   WHERE hme_store_number = %s
                     AND effective_from_date <= %s
                     AND (effective_to_date IS NULL OR effective_to_date >= %s)
                   ORDER BY effective_from_date DESC LIMIT 1""", (sn, obs_date, obs_date))
    covering = cur.fetchone()
    _record_goal_conflict(cur, sn, obs_date, _goal_vals(obs), covering,
                          GOAL_FAILED_CHECK_REASON, run_id)
    return "conflicts"


def apply_goal_observation(cur, obs, obs_date, run_id):
    """Fold one goal observation into hme_goal_history.

    The source exposes no per-date goal, so a goal value is only ever known
    as-of an observation. Load order must not decide history, which is why an
    older observation carrying IDENTICAL values is allowed to widen a period
    backward while an older observation carrying DIFFERENT values is not
    allowed to rewrite anything.

      A older + identical  -> extend effective_from_date backward   ("extended")
      B older + different  -> log a conflict, change nothing         ("conflicts")
      C newer + identical  -> nothing to do                          ("unchanged")
      D newer + changed    -> close the open period, open a new one  ("opened")

    Returns one of: extended | conflicts | unchanged | opened.
    """
    sn = obs["hme_store_number"]
    vals = _goal_vals(obs)

    cur.execute("""SELECT effective_from_date, effective_to_date,
                          goal_a_seconds, goal_b_seconds, goal_c_seconds, goal_d_seconds
                   FROM hme_goal_history
                   WHERE hme_store_number = %s
                   ORDER BY effective_from_date""", (sn,))
    periods = cur.fetchall()

    if not periods:
        cur.execute("""INSERT INTO hme_goal_history (hme_store_number, effective_from_date,
                           goal_a_seconds, goal_b_seconds, goal_c_seconds, goal_d_seconds,
                           observed_run_id)
                       VALUES (%s,%s,%s,%s,%s,%s,%s)""", (sn, obs_date, *vals, run_id))
        return "opened"

    # Does a recorded period already cover this observation date?
    covering = next((p for p in periods
                     if p[0] <= obs_date and (p[1] is None or obs_date <= p[1])), None)
    if covering is not None:
        if tuple(covering[2:6]) == vals:
            return "unchanged"
        # Values differ from the period covering this date. An OPEN period
        # nominally covers every future date, so a LATER observation carrying new
        # values is a legitimate forward change (case D), not a conflict.
        if covering[1] is None and obs_date > covering[0]:
            return _close_and_open(cur, sn, obs_date, vals, run_id)
        # Otherwise the observation genuinely contradicts recorded history:
        # either a CLOSED period covering this date, or a disagreement about the
        # period's own start date. Neither is ever rewritten automatically.
        _record_goal_conflict(cur, sn, obs_date, vals, covering,
                              "observation_contradicts_recorded_period", run_id)
        return "conflicts"

    earliest = periods[0]
    if obs_date < earliest[0]:
        # --- older than anything recorded ---
        if tuple(earliest[2:6]) == vals:
            # Case A: same values seen earlier -> the stable period started earlier.
            cur.execute("""UPDATE hme_goal_history SET effective_from_date = %s
                           WHERE hme_store_number = %s AND effective_from_date = %s""",
                        (obs_date, sn, earliest[0]))
            return "extended"
        # Case B: different values before our earliest record. Opening a period
        # here would imply a change date we never observed, so refuse.
        _record_goal_conflict(cur, sn, obs_date, vals, earliest,
                              "older_observation_differs_from_earliest_period", run_id)
        return "conflicts"

    # --- newer than everything recorded (gap after the last closed period, or
    #     after an open period that somehow ended) ---
    latest = periods[-1]
    if tuple(latest[2:6]) == vals:
        if latest[1] is not None:
            # Same values resume after a closed period: reopen by extending it.
            cur.execute("""UPDATE hme_goal_history SET effective_to_date = NULL
                           WHERE hme_store_number = %s AND effective_from_date = %s""",
                        (sn, latest[0]))
            return "extended"
        return "unchanged"
    # Case D: values changed after everything recorded.
    return _close_and_open(cur, sn, obs_date, vals, run_id)


TRUST_VIEW = "v_hme_store_day_trust_llm"


def protect_verified(cur, business_date, store_results, run_id):
    """Store-days that already hold VERIFIED figures are never overwritten by a
    run whose own result for that store is not SUCCESS. Their result in
    `store_results` is replaced IN PLACE by SKIPPED / VERIFIED_KEPT (the
    would-be grade is kept in the detail) and their HME store numbers are
    returned so the caller writes nothing for them. Fails closed: without the
    trust view nothing can be proven verified, so the load is refused."""
    cur.execute("SELECT to_regclass(%s)", (TRUST_VIEW,))
    if cur.fetchone()[0] is None:
        raise LoadAborted(f"{TRUST_VIEW} is missing; cannot protect VERIFIED rows")
    cur.execute(f"""SELECT t.establishment_id, d.run_id
                      FROM {TRUST_VIEW} t
                      JOIN hme_store_mapping m
                        ON m.revel_establishment_id = t.establishment_id
                       AND m.active AND m.mapping_status = 'VERIFIED'
                      JOIN hme_store_daily d
                        ON d.hme_store_number = m.hme_store_number
                       AND d.business_date = t.business_date
                     WHERE t.business_date = %s AND t.trust_status = 'VERIFIED'""",
                (business_date,))
    verified = {est: rid for est, rid in cur.fetchall()}
    kept = set()
    for r in store_results:
        est = r["revel_establishment_id"]
        if r["status"] in ("SUCCESS", "SKIPPED") or est not in verified:
            continue
        if r["status"] == "FAILED":
            continue                     # FAILED writes nothing anyway
        kept.add(str(r["hme_store_number"]))
        r["detail"] = {"kept_verified_run_id": verified[est], "this_run_id": run_id,
                       "this_run_grade": {"status": r["status"],
                                          "reason_code": r["reason_code"],
                                          "detail": r["detail"]}}
        r["status"], r["reason_code"] = "SKIPPED", "VERIFIED_KEPT"
    return kept


def load(doc, conn, dry_run=False, allow_partial_stores=False, only_stores=None):
    """Load one extracted day.

    only_stores: HME store numbers for a STORE-SCOPED load (migration 64). The
    full extract still passes every tenant/security check; then only these
    stores' rows, goals and per-store results are written, the run is recorded
    with store_scope, and nothing about any other store -- nor the day's
    network verdict -- is touched. Each scoped store must be an active VERIFIED
    mapping and must be present in the extract (StoreNotInExtract otherwise).
    """
    date = doc["business_date"]
    if doc["business_date"] != doc["requested_date"]:
        raise LoadAborted("business_date != requested_date; date provenance broken")
    if not doc.get("tenant_scope_ok"):
        raise LoadAborted("payload tenant_scope_ok is not true; refusing to load")
    assert_no_secrets(doc)

    cur = conn.cursor()
    cur.execute("""SELECT hme_store_number, hme_store_name, mapping_status,
                          revel_establishment_id
                   FROM hme_store_mapping WHERE active""")
    map_rows = cur.fetchall()
    inv = {r[0]: {"hme_store_name": r[1], "mapping_status": r[2]} for r in map_rows}
    mapping = [{"hme_store_number": r[0], "mapping_status": r[2],
                "revel_establishment_id": r[3]} for r in map_rows]
    known = set(inv)
    # Measure-less rows are absence: drop them before anything counts them.
    dropped_empty = drop_empty_rows(doc)

    payload_stores = set()
    for rows in doc["facts"].values():
        payload_stores |= {str(r["hme_store_number"]) for r in rows}
    # Quarantined rows are evidence, not facts -- but they came from the same
    # source, so they must pass the same tenant check.
    security_stores = set(payload_stores)
    for rows in (doc.get("quarantined_facts") or {}).values():
        security_stores |= {str(r.get("hme_store_number")) for r in (rows or [])}
    for v in doc.get("store_validation") or []:
        if isinstance(v, dict):
            security_stores.add(str(v.get("hme_store_number")))

    # --- SECURITY: an unexpected store is widening and is always fatal ------
    unknown = sorted(security_stores - known)
    if unknown:
        raise LoadAborted(
            f"{len(unknown)} store(s) not in hme_store_mapping -> {unknown[:10]}; "
            f"tenant scope unproven, refusing to load")

    # --- STORE SCOPE (migration 64): checked on the FULL extract above, then
    # everything below sees only the scoped stores. -------------------------
    scope = sorted({str(s) for s in only_stores}) if only_stores else None
    if scope:
        bad = [s for s in scope
               if s not in inv or (inv[s]["mapping_status"] or "").upper() != "VERIFIED"]
        if bad:
            raise LoadAborted(f"store scope {bad} is not an active VERIFIED HME mapping; "
                              f"refusing a store-scoped load")
        absent = [s for s in scope if s not in payload_stores]
        # A multi-store scope (gap sweep) loads the stores that DID return; an
        # absent one is graded FAILED like any missing store (it must still be
        # explained by the extractor, see below). A scope whose every store is
        # absent writes nothing.
        if absent and len(absent) == len(scope):
            raise StoreNotInExtract(
                f"scoped store(s) {absent} returned no rows for {date}; nothing written")
        doc = scope_doc(doc, scope)
        payload_stores = payload_stores & set(scope)
        known = set(scope)
        mapping = [m for m in mapping if m["hme_store_number"] in known]

    # --- COMPLETENESS: absence is graded, never silently accepted -----------
    # A missing VERIFIED store means the day cannot represent Laynes coverage
    # and is refused. Missing non-VERIFIED stores are allowed through but make
    # the run PARTIAL. No zero rows are ever synthesised for an absent store.
    missing = sorted(known - payload_stores)
    missing_verified = [n for n in missing
                        if (inv[n]["mapping_status"] or "").upper() == "VERIFIED"]
    graded = {m["hme_store_number"] for m in ((doc.get("completeness") or {})
                                             .get("missing_verified_detail") or [])}
    verified_present = [n for n in payload_stores
                        if (inv[n]["mapping_status"] or "").upper() == "VERIFIED"]
    if missing_verified and allow_partial_stores and not verified_present:
        raise LoadAborted("no VERIFIED store present in the extract; an account-wide "
                          "failure is never loaded as a partial day")
    # Partial policy: a missing VERIFIED store is accepted ONLY when the
    # extractor graded it, or when its only rows were measure-less and dropped
    # here. Anything unexplained still refuses the day.
    unexplained = [n for n in missing_verified
                   if n not in graded
                   and not any(n in v for v in dropped_empty.values())]
    if missing_verified and (not allow_partial_stores or unexplained):
        raise LoadAborted(
            f"{len(missing_verified)} VERIFIED store(s) absent from the extract "
            f"-> {missing_verified}; refusing to load a day that cannot represent "
            f"mapped Laynes coverage")
    completeness = {
        "expected_store_count": len(known),
        "observed_store_count": len(payload_stores),
        "missing_store_numbers": missing,
        "missing_store_names": [inv[n]["hme_store_name"] for n in missing],
        "missing_mapping_statuses": [inv[n]["mapping_status"] for n in missing],
        "verified_expected_count": sum(
            1 for v in inv.values() if (v["mapping_status"] or "").upper() == "VERIFIED"),
        "verified_observed_count": sum(
            1 for n in payload_stores
            if (inv[n]["mapping_status"] or "").upper() == "VERIFIED"),
        # Both directions are exposed explicitly so no reader has to guess
        # which population a count refers to.
        "out_of_scope_expected_count": sum(
            1 for v in inv.values()
            if (v["mapping_status"] or "").upper() == "OUT_OF_SCOPE"),
        "out_of_scope_observed_count": sum(
            1 for n in payload_stores
            if (inv[n]["mapping_status"] or "").upper() == "OUT_OF_SCOPE"),
        "complete": not missing,
        "missing_verified_detail": (doc.get("completeness") or {}).get(
            "missing_verified_detail") or [],
        "empty_rows_dropped": dropped_empty,
    }
    if scope:
        completeness["store_scope"] = scope

    # Per-store validation (extractor >= 1.9.0) must be internally consistent.
    quarantined_goal_stores = validate_store_validation(doc)

    # The extractor's own freshness verdict is honoured here too: an incomplete
    # day must never be written as if it were final.
    if doc.get("freshness_ok") is False:
        raise LoadAborted(
            f"extract for {date} is marked not fresh "
            f"({doc.get('freshness_detail')}); refusing to load an incomplete day")

    recon_ok, recon = reconcile(doc)

    # store_count / verified_store_count / out_of_scope_store_count on
    # hme_ingest_run are all OBSERVED counts -- what this extract actually
    # returned. They were previously mixed: store_count came from the payload
    # while the other two were counted from the mapper inventory, which is the
    # EXPECTED population. That went unnoticed while every day was complete
    # (observed == expected), and first showed up on 2026-09-18 as
    # "33 stores = 11 verified + 23 out_of_scope", which does not add up.
    # Expected counts live in freshness_detail->completeness.
    def _status_of(n):
        return (inv[n]["mapping_status"] or "").upper()
    verified_n = sum(1 for n in payload_stores if _status_of(n) == "VERIFIED")
    oos_n = sum(1 for n in payload_stores if _status_of(n) == "OUT_OF_SCOPE")
    other_n = len(payload_stores) - verified_n - oos_n
    if other_n:
        recon["warnings"].append(
            f"{other_n} observed store(s) have a mapping_status other than "
            f"VERIFIED/OUT_OF_SCOPE; counted in store_count only")

    rows_received = sum(len(v) for v in doc["facts"].values())
    scope_col, scope_val = ((", store_scope", ",%s") if scope else ("", ""))
    cur.execute(f"""
        INSERT INTO hme_ingest_run (business_date, requested_date, source, source_reports,
            query_hash, started_at, finished_at, tenant_scope_ok, tenant_scope_detail,
            store_count, verified_store_count, out_of_scope_store_count,
            rows_received, reconciliation_ok, reconciliation_detail,
            status, warnings, extractor_version, loader_version, attempt,
            freshness_ok, freshness_detail{scope_col})
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'running',%s,%s,%s,%s,%s,%s{scope_val})
        RETURNING run_id
    """, (date, doc["requested_date"], doc["source"], doc["source_reports"],
          doc.get("query_hash"), doc["started_at"], doc["finished_at"],
          True, json.dumps(doc.get("tenant_scope_detail")), len(payload_stores),
          verified_n, oos_n,
          rows_received, recon_ok, json.dumps(recon), recon["warnings"],
          doc.get("extractor_version"), LOADER_VERSION, int(doc.get("attempt", 1)),
          doc.get("freshness_ok"),
          json.dumps({"freshness": doc.get("freshness_detail"),
                      "completeness": completeness}))
        + ((scope,) if scope else ()))
    run_id = cur.fetchone()[0]

    # --- per-store grades, decided BEFORE anything is written ----------------
    cur.execute("SELECT id FROM establishments")
    est_ids = [r[0] for r in cur.fetchall()]
    if scope:
        # Results only for the scoped stores' establishments: no row is written
        # for any other store, so their latest per-store status is untouched.
        est_ids = [m["revel_establishment_id"] for m in mapping
                   if m["revel_establishment_id"] is not None]
    store_results = grade_stores(doc, mapping, est_ids, recon)

    # --- never replace VERIFIED figures with figures that did not verify -----
    kept = protect_verified(cur, date, store_results, run_id)
    if kept:
        recon["warnings"].append(
            "kept previously VERIFIED figures (not overwritten by this run) for HME "
            f"store(s) {sorted(kept)}")
    if quarantined_goal_stores:
        recon["warnings"].append(
            "goal observation quarantined by the extractor (goal counts do not match "
            f"Performance Analysis) for HME store(s) {sorted(quarantined_goal_stores)}; "
            "their figures load as PARTIAL, never VERIFIED")

    trend = {r["hme_store_number"]: r for r in doc["facts"].get("trend_store_daily", [])}
    written = 0

    sd_rows = [(r["hme_store_number"], date, r["total_orders"], r["regular_orders"],
                r["disastrous_orders"], r["disastrous_pct"], r["lane_total_avg_seconds"],
                r["lane_queue_avg_seconds"], r["lane_total_2_avg_seconds"],
                r["lane_total_goal_d_seconds"],
                (trend.get(r["hme_store_number"]) or {}).get("total_cars"),
                (trend.get(r["hme_store_number"]) or {}).get("avg_time_seconds"),
                r["hme_store_name_seen"], run_id)
               for r in doc["facts"].get("store_daily", [])
               if str(r["hme_store_number"]) not in kept]
    psycopg2.extras.execute_batch(cur, """
        INSERT INTO hme_store_daily (hme_store_number, business_date, total_orders,
            regular_orders, disastrous_orders, disastrous_pct, lane_total_avg_seconds,
            lane_queue_avg_seconds, lane_total_2_avg_seconds, lane_total_goal_d_seconds,
            total_cars, trend_avg_time_seconds, hme_store_name_seen, run_id)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (hme_store_number, business_date) DO UPDATE SET
            total_orders=EXCLUDED.total_orders, regular_orders=EXCLUDED.regular_orders,
            disastrous_orders=EXCLUDED.disastrous_orders,
            disastrous_pct=EXCLUDED.disastrous_pct,
            lane_total_avg_seconds=EXCLUDED.lane_total_avg_seconds,
            lane_queue_avg_seconds=EXCLUDED.lane_queue_avg_seconds,
            lane_total_2_avg_seconds=EXCLUDED.lane_total_2_avg_seconds,
            lane_total_goal_d_seconds=EXCLUDED.lane_total_goal_d_seconds,
            total_cars=EXCLUDED.total_cars,
            trend_avg_time_seconds=EXCLUDED.trend_avg_time_seconds,
            hme_store_name_seen=EXCLUDED.hme_store_name_seen,
            run_id=EXCLUDED.run_id, ingested_at=now()
    """, sd_rows)
    written += len(sd_rows)

    od_rows = [(r["hme_store_number"], date, r["all_car_records"], r["car_departures"],
                r["total_outliers"], r["outlier_pct"], r["pull_in_pct"], r["pull_out_pct"],
                r["max_over_delete_pct"], r["discard_pct"], r["manual_delete_pct"],
                r["hme_store_name_seen"], run_id)
               for r in doc["facts"].get("outliers_daily", [])
               if str(r["hme_store_number"]) not in kept]
    psycopg2.extras.execute_batch(cur, """
        INSERT INTO hme_outliers_daily (hme_store_number, business_date, all_car_records,
            car_departures, total_outliers, outlier_pct, pull_in_pct, pull_out_pct,
            max_over_delete_pct, discard_pct, manual_delete_pct, hme_store_name_seen, run_id)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (hme_store_number, business_date) DO UPDATE SET
            all_car_records=EXCLUDED.all_car_records,
            car_departures=EXCLUDED.car_departures,
            total_outliers=EXCLUDED.total_outliers, outlier_pct=EXCLUDED.outlier_pct,
            pull_in_pct=EXCLUDED.pull_in_pct, pull_out_pct=EXCLUDED.pull_out_pct,
            max_over_delete_pct=EXCLUDED.max_over_delete_pct,
            discard_pct=EXCLUDED.discard_pct, manual_delete_pct=EXCLUDED.manual_delete_pct,
            hme_store_name_seen=EXCLUDED.hme_store_name_seen,
            run_id=EXCLUDED.run_id, ingested_at=now()
    """, od_rows)
    written += len(od_rows)

    # Goal history, four explicit cases (see apply_goal_observation).
    # An observation whose store failed goal_d_matches_pa_threshold is never
    # folded into history (see reject_goal_observation); it is recorded as a
    # conflict for audit instead.
    goal_stats = {"extended": 0, "opened": 0, "closed": 0,
                  "unchanged": 0, "conflicts": 0, "rejected_failed_check": 0}
    obs_date = datetime.date.fromisoformat(date)
    goal_failed = goal_d_failed_stores(recon)
    for r in doc["facts"].get("goal_observations", []):
        if str(r["hme_store_number"]) in kept:
            continue
        if str(r["hme_store_number"]) in goal_failed:
            outcome = reject_goal_observation(cur, r, obs_date, run_id)
            goal_stats["rejected_failed_check"] += 1
        else:
            outcome = apply_goal_observation(cur, r, obs_date, run_id)
        goal_stats[outcome] = goal_stats.get(outcome, 0) + 1
    goal_written = goal_stats["extended"] + goal_stats["opened"]
    written += goal_written
    if goal_stats["conflicts"]:
        recon["warnings"].append(
            f"{goal_stats['conflicts']} goal observation(s) conflict with recorded "
            f"history; see hme_goal_conflict (history was NOT rewritten)")

    # Run status must reflect reconciliation. A day whose cross-source checks
    # disagree is NOT a successful production ingestion: the facts are loaded and
    # remain idempotently correctable, but the run is recorded 'partial' so no
    # consumer or monitor can later read it as reconciled.
    #   reconciliation_ok = true  -> 'succeeded'
    #   reconciliation_ok = false -> 'partial'
    # (Previously both branches returned 'succeeded' -- a no-op conditional that
    # let the 2026-09-16 Trend/PA divergence be recorded as a clean success.)
    psycopg2.extras.execute_batch(cur, """
        INSERT INTO hme_store_ingest_result (run_id, business_date, revel_establishment_id,
            hme_store_number, status, reason_code, detail)
        VALUES (%s,%s,%s,%s,%s,%s,%s)
    """, [(run_id, date, r["revel_establishment_id"], r["hme_store_number"], r["status"],
           r["reason_code"], json.dumps(r["detail"]) if r["detail"] is not None else None)
          for r in store_results])
    store_failed = [r for r in store_results if r["status"] in ("FAILED", "PARTIAL")]

    final_status = ("succeeded" if (recon_ok and completeness["complete"] and not store_failed)
                    else "partial")
    if store_failed:
        recon["warnings"].append(
            "run marked PARTIAL: per-store results " + json.dumps(summarise_results(store_results)))
    if not recon_ok:
        failed_checks = [c["check"] for c in recon["checks"] if not c["ok"]]
        recon["warnings"].append(
            "run marked PARTIAL: reconciliation failed -> " + ", ".join(failed_checks))
    if not completeness["complete"]:
        # Tenant scope did NOT widen -- the source simply did not report these
        # stores. Recorded as absence, never as zero.
        recon["warnings"].append(
            "run marked PARTIAL: source incomplete; "
            f"missing expected HME stores: {completeness['missing_store_numbers']}; "
            f"missing store names: {completeness['missing_store_names']}; "
            f"mapping statuses: {completeness['missing_mapping_statuses']}; "
            f"observed_store_count: {completeness['observed_store_count']}; "
            f"expected_store_count: {completeness['expected_store_count']}; "
            f"verified {completeness['verified_observed_count']}"
            f"/{completeness['verified_expected_count']} present")
    cur.execute("""UPDATE hme_ingest_run SET rows_written=%s, status=%s, warnings=%s
                   WHERE run_id=%s""",
                (written, final_status, recon["warnings"], run_id))

    if dry_run:
        conn.rollback()
        print("DRY RUN -- rolled back")
    else:
        conn.commit()
    return {"run_id": run_id, "rows_received": rows_received, "rows_written": written,
            "goal_rows": goal_written, "goal_stats": goal_stats,
            "reconciliation_ok": recon_ok, "reconciliation": recon,
            "status": final_status, "completeness": completeness,
            "store_count": len(payload_stores), "store_results": store_results,
            "store_scope": scope}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", required=True)
    ap.add_argument("--file", default=None)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    path = args.file or os.path.join(RAW_DIR, args.date, "querydata-facts.json")
    with open(path) as fh:
        doc = json.load(fh)
    if doc["business_date"] != args.date:
        raise LoadAborted(f"payload business_date {doc['business_date']} != --date {args.date}")

    conn = connect()
    try:
        res = load(doc, conn, dry_run=args.dry_run)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    print(f"run_id={res['run_id']}  status={res['status'].upper()}  "
          f"stores={res['store_count']}  received={res['rows_received']}  "
          f"written={res['rows_written']} (goal rows {res['goal_rows']})")
    c = res["completeness"]
    print(f"completeness: {'COMPLETE' if c['complete'] else 'INCOMPLETE'} "
          f"{c['observed_store_count']}/{c['expected_store_count']} stores "
          f"(observed/expected); "
          f"VERIFIED {c['verified_observed_count']}/{c['verified_expected_count']}; "
          f"OUT_OF_SCOPE {c['out_of_scope_observed_count']}"
          f"/{c['out_of_scope_expected_count']}"
          + (f"; missing {c['missing_store_numbers']} {c['missing_store_names']} "
             f"{c['missing_mapping_statuses']}" if not c['complete'] else ""))
    print(f"goals: {res['goal_stats']}")
    print(f"reconciliation_ok={res['reconciliation_ok']}")
    for c in res["reconciliation"]["checks"]:
        flag = "ok " if c["ok"] else "FAIL"
        print(f"  [{flag}] {c['check']}: observed={c['observed']} expected={c['expected']}"
              + (f"  -- {c['note']}" if c.get("note") else ""))
    for w in res["reconciliation"]["warnings"]:
        print(f"  warning: {w}")
    if res["status"] != "succeeded":
        # Exit non-zero so systemd and the orchestrator show a PARTIAL day as a
        # problem rather than a clean production ingestion. Name the ACTUAL
        # cause: reconciliation and completeness are independent reasons.
        causes = []
        if not res["reconciliation_ok"]:
            causes.append("reconciliation did not pass")
        if not res["completeness"]["complete"]:
            causes.append("source incomplete "
                          f"({res['completeness']['observed_store_count']}"
                          f"/{res['completeness']['expected_store_count']} stores, "
                          f"missing {res['completeness']['missing_store_numbers']})")
        print(f"LOAD COMPLETED AS {res['status'].upper()}: " + "; ".join(causes))
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
