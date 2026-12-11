#!/usr/bin/env python3
"""HME failure classification, attempt audit, login guard and recovery planning.

Shared by the daily ingest, the 10:15 reconciliation retry and the 14-day gap
sweep. Pure functions plus small, read-mostly database helpers; nothing here
extracts or loads (hme_daily_ingest.ingest_date does that).

Why
---
Every HME failure so far ended as hme_ingest_run.status = 'failed', and a
failed day had no automatic way back: the retry deliberately skipped it and
only ever looked at yesterday. 2026-12-04/05 (one store's goal counts refused
the whole day) waited for a human although a later re-extract was all it
needed -- while a password rejection (2026-10-15) must NEVER be retried
automatically, because HME locks the account after 5 failed logins.

So every extractor invocation is classified and recorded (hme_extract_attempt,
migration 73), and recovery is planned per date and per store from what the
database says is actually missing or untrusted.
"""
import datetime
import json
import os

# ── extractor exit contract (hme_querydata >= 1.9.0) ───────────────────────
RC_OK = 0
RC_NOT_FRESH = 3
RC_LOGIN_REJECTED = 6       # password submitted, login did not complete
RC_LOGIN_UNAVAILABLE = 7    # failed before the password was submitted
RC_EXTRACTOR_TIMEOUT = 124  # killed by the orchestrator after EXTRACTOR_TIMEOUT_S (not an extractor code)

LOADED = "LOADED"
NOT_FRESH = "NOT_FRESH"
LOGIN_REJECTED = "LOGIN_REJECTED"
LOGIN_UNAVAILABLE = "LOGIN_UNAVAILABLE"
EXTRACT_ERROR = "EXTRACT_ERROR"
LOAD_ABORTED = "LOAD_ABORTED"
DATE_MISMATCH = "DATE_MISMATCH"
SKIPPED_LOGIN_GUARD = "SKIPPED_LOGIN_GUARD"
ESCALATED = "ESCALATED"

# Attempt outcomes a later automatic re-extract can plausibly fix.
RECOVERABLE_OUTCOMES = frozenset({NOT_FRESH, LOGIN_UNAVAILABLE})
# Per-store reasons a later re-extract can plausibly fix (source settling, a
# store's goal report catching up, a store that reported late or was briefly
# invisible -- Rosenberg 2026-11-19). UNMAPPED and INGEST_ERROR need a human.
RECOVERABLE_STORE_REASONS = frozenset({"GOAL_UNVERIFIED", "RECONCILIATION_MISMATCH",
                                       "FACT_SET_MISSING", "NO_DATA", "NO_ACCESS"})
# Network checks that name stores. Any OTHER failed check is a day-level
# (network total) failure: only a NETWORK re-extract can prove it, never a
# store-scoped load (whose totals are recomputed over the scoped rows).
PER_STORE_CHECKS = frozenset({"trend_total_cars_matches_pa_total_orders_per_store",
                              "goal_d_matches_pa_threshold"})

AUTO_TRIGGERS = ("retry", "sweep")
MAX_AUTO_ATTEMPTS_PER_DATE = int(os.environ.get("HME_RECOVERY_MAX_ATTEMPTS", "4"))
MIN_HOURS_BETWEEN_AUTO_ATTEMPTS = float(os.environ.get("HME_RECOVERY_MIN_HOURS", "20"))
# At most this many failed logins by ANY HME job in a rolling 24 h before every
# job stops logging in. HME locks the account at 5; a rejection blocks at once.
MAX_FAILED_LOGINS_24H = 2
ATTEMPT_TABLE = "hme_extract_attempt"


# Lines in which the extractor names WHY it refused a day (most specific first).
_RULE_MARKERS = ("MANDATORY REPORT FAILED:", "MANDATORY REPORT NEVER RAN:", "unknown fact schema:",
                 "unknown Multi schema:", "TenantScopeError:", "IncompleteSourceError:")


def failure_rule(stdout):
    """The extractor's own one-line reason for a refused day, trimmed to 200
    characters, or None. It never carries credentials: the extractor only
    prints report names, field names and store numbers."""
    lines = (stdout or "").splitlines()
    for marker in _RULE_MARKERS:
        for line in lines:
            if marker in line:
                return line[line.index(marker):].strip()[:200]
    return None


def classify_extractor_result(rc, stdout="", facts_doc=None):
    """(outcome, recoverable, login_failed, detail) for one extractor run that
    did NOT produce a loadable fresh extract (rc != 0). Fail closed: anything
    unrecognised is a non-recoverable EXTRACT_ERROR, and an unexplained failure
    without "login: ok" is counted as a possibly consumed login."""
    out = stdout or ""
    login_ok = "login: ok" in out
    detail = {"login_ok": login_ok}
    rule = failure_rule(out)
    if rule:
        detail["failure_rule"] = rule
    if rc == RC_NOT_FRESH:
        flags = (facts_doc or {}).get("freshness_detail") or {}
        failed = sorted(k for k, v in flags.items() if k != "ok" and v is False)
        detail["failed_freshness_flags"] = failed
        gc = ((facts_doc or {}).get("goal_consistency") or {}).get("classification") or {}
        if gc:
            detail["goal_validation"] = {k: gc.get(k) for k in
                                         ("verdict", "reasons", "discrepant_store_count",
                                          "stores_checked")}
        return NOT_FRESH, True, False, detail
    if rc == RC_LOGIN_REJECTED:
        return LOGIN_REJECTED, False, True, detail
    if rc == RC_LOGIN_UNAVAILABLE:
        return LOGIN_UNAVAILABLE, True, False, detail
    if rc == RC_EXTRACTOR_TIMEOUT:
        # Killed by the orchestrator's ceiling. After a confirmed login this is a
        # transport/render hang: recoverable. Without one, whether a password was
        # consumed is unknown, so it counts against the login guard.
        detail["timed_out"] = True
        return EXTRACT_ERROR, login_ok, (not login_ok), detail
    if not login_ok and ("wait_for_url" in out or "/welcome" in out):
        # extractor < 1.9.0: a post-submit login timeout surfaced as a traceback.
        return LOGIN_REJECTED, False, True, dict(detail, legacy_login_traceback=True)
    return EXTRACT_ERROR, False, (not login_ok), detail


def attempt_table_exists(conn):
    cur = conn.cursor()
    cur.execute("SELECT to_regclass(%s)", (ATTEMPT_TABLE,))
    return cur.fetchone()[0] is not None


def record_attempt(conn, business_date, *, trigger, attempt, started_at, outcome,
                   recoverable, login_failed=False, extractor_rc=None, run_id=None,
                   store_scope=None, dry_run=False, detail=None):
    """One audit row per extractor invocation (or guard skip / escalation).
    Committed immediately: the audit must survive a later failure. A database
    without migration 73 records nothing (returns None)."""
    if not attempt_table_exists(conn):
        conn.rollback()
        return None
    cur = conn.cursor()
    cur.execute(f"""
        INSERT INTO {ATTEMPT_TABLE} (business_date, trigger, store_scope, attempt, started_at,
            extractor_rc, outcome, recoverable, login_failed, run_id, dry_run, detail)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING attempt_id""",
                (business_date, trigger,
                 sorted(str(s) for s in store_scope) if store_scope else None,
                 attempt, started_at, extractor_rc, outcome, bool(recoverable),
                 bool(login_failed), run_id, bool(dry_run),
                 json.dumps(detail) if detail is not None else None))
    aid = cur.fetchone()[0]
    conn.commit()
    return aid


def login_guard(conn, *, trigger, env_file=None, now=None):
    """(allowed, reason). May this job submit an HME login now?

    Blocked when:
      * a LOGIN_REJECTED attempt is newer than the last successful login AND the
        credentials file has not changed since -- a rejected password stays
        rejected; only a human updating it re-opens automation (touching the
        file after checking the account is the documented override);
      * MAX_FAILED_LOGINS_24H or more failed logins in the last 24 h.
    Without migration 73 there is no attempt history: the daily job keeps its
    pre-73 behaviour; automatic recovery (retry/sweep) is refused."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    if not attempt_table_exists(conn):
        conn.rollback()
        if trigger in AUTO_TRIGGERS:
            return False, f"{ATTEMPT_TABLE} missing: automatic recovery cannot prove login safety"
        return True, "no attempt history (migration 73 not applied): guard inactive"
    cur = conn.cursor()
    cur.execute(f"""SELECT max(finished_at) FILTER (WHERE outcome = %s),
                           max(finished_at) FILTER (WHERE detail ->> 'login_ok' = 'true'),
                           count(*) FILTER (WHERE login_failed
                                              AND finished_at > %s - interval '24 hours')
                      FROM {ATTEMPT_TABLE}""", (LOGIN_REJECTED, now))
    last_rej, last_ok, failed_24h = cur.fetchone()
    conn.rollback()
    if last_rej is not None and (last_ok is None or last_rej > last_ok):
        changed = None
        if env_file and os.path.exists(env_file):
            changed = datetime.datetime.fromtimestamp(os.path.getmtime(env_file),
                                                      datetime.timezone.utc)
        if changed is None or changed <= last_rej:
            return False, (f"HME rejected the login at {last_rej.isoformat(timespec='minutes')} "
                           "and the credentials have not changed since: no automatic login "
                           "until they are checked (HME locks the account after 5 failures)")
    if failed_24h >= MAX_FAILED_LOGINS_24H:
        return False, (f"{failed_24h} failed HME logins in the last 24 h "
                       f"(limit {MAX_FAILED_LOGINS_24H}): no automatic login")
    return True, "ok"


# ── recovery planning (read-only) ──────────────────────────────────────────
NONE, NETWORK, STORES, ESCALATE, MANUAL, WAIT = (
    "NONE", "NETWORK", "STORES", "ESCALATE", "MANUAL", "WAIT")


def _failure_class_from_run(run):
    """Recoverability of a failed network run recorded BEFORE attempts were
    audited (e.g. runs 636/637), from its warning text. Fail closed."""
    w = " ".join(run.get("warnings") or [])
    if "rc=3" in w or "rc=7" in w:
        return True, "extractor reported the source not fresh / login page unavailable"
    if f"rc={RC_EXTRACTOR_TIMEOUT} (timed out" in w and "login ok" in w:
        return True, "extractor timed out after a successful login"
    if "rc=6" in w or "LOGIN" in w.upper():
        return True, LOGIN_BEHIND_GUARD
    return False, f"unclassified failure ({w[:120] or 'no detail'})"


# A day lost to a login failure is re-extracted ONLY through the login guard:
# while the guard is closed (rejected password, credentials unchanged) no job
# logs in at all; once the credentials are updated, the sweep recovers the day.
LOGIN_BEHIND_GUARD = ("login failure: retried only when the login guard allows "
                      "(after the credentials are updated)")


def read_date_state(conn, d):
    """Everything plan_date needs for one business date, read-only."""
    cur = conn.cursor()
    cur.execute("""SELECT hme_store_number, revel_establishment_id FROM hme_store_mapping
                    WHERE active AND mapping_status = 'VERIFIED'
                      AND revel_establishment_id IS NOT NULL""")
    mapped = {str(n): e for n, e in cur.fetchall()}
    cur.execute("""SELECT run_id, status, reconciliation_ok, reconciliation_detail, warnings,
                          finished_at
                     FROM hme_ingest_run
                    WHERE business_date = %s AND store_scope IS NULL
                    ORDER BY run_id""", (d,))
    cols = ("run_id", "status", "reconciliation_ok", "reconciliation_detail", "warnings",
            "finished_at")
    runs = [dict(zip(cols, r)) for r in cur.fetchall()]
    cur.execute("""SELECT establishment_id, trust_status, store_result_reason
                     FROM v_hme_store_day_trust_llm WHERE business_date = %s""", (d,))
    trust = {e: (t, r) for e, t, r in cur.fetchall()}
    cur.execute("""SELECT DISTINCT ON (revel_establishment_id)
                          revel_establishment_id, status, reason_code
                     FROM hme_store_ingest_result
                    WHERE business_date = %s AND revel_establishment_id IS NOT NULL
                      AND reason_code <> 'VERIFIED_KEPT'
                    ORDER BY revel_establishment_id, run_id DESC""", (d,))
    results = {e: (s, r) for e, s, r in cur.fetchall()}
    attempts = []
    if attempt_table_exists(conn):
        cur.execute(f"""SELECT trigger, outcome, recoverable, finished_at, store_scope
                          FROM {ATTEMPT_TABLE} WHERE business_date = %s
                         ORDER BY attempt_id""", (d,))
        attempts = [dict(zip(("trigger", "outcome", "recoverable", "finished_at",
                              "store_scope"), r)) for r in cur.fetchall()]
    conn.rollback()
    return {"mapped": mapped, "runs": runs, "trust": trust, "results": results,
            "attempts": attempts}


def plan_date(d, state, *, now=None):
    """What, if anything, automatic recovery should do for business date d. Pure.

    Returns {"date", "action", "stores", "reason", "unverified": {hme: reason},
             "manual": {hme: reason}, "auto_attempts", "last_auto_attempt_at"}.
      NONE      every VERIFIED-mapped store-day is VERIFIED (nothing downloaded)
      NETWORK   re-extract the whole day (no loaded day, or a day-level check failed)
      STORES    re-extract, load ONLY the listed HME stores (store-scoped run)
      WAIT      recoverable, but the last automatic attempt is too recent
      ESCALATE  recoverable, but MAX_AUTO_ATTEMPTS_PER_DATE is used up
      MANUAL    not recoverable automatically (safety abort, unmapped, unknown ...)
    A day lost to a LOGIN failure plans NETWORK, but every executor consults
    login_guard() first, so it is only ever re-extracted after the credentials
    changed -- never in a loop against a rejected password.
    """
    now = now or datetime.datetime.now(datetime.timezone.utc)
    mapped, runs, trust, results = (state["mapped"], state["runs"], state["trust"],
                                    state["results"])
    auto = [a for a in state["attempts"] if a["trigger"] in AUTO_TRIGGERS
            and a["outcome"] not in (SKIPPED_LOGIN_GUARD, ESCALATED)]
    last_auto = max((a["finished_at"] for a in auto), default=None)
    out = {"date": str(d), "action": NONE, "stores": [], "reason": "", "unverified": {},
           "manual": {}, "auto_attempts": len(auto),
           "last_auto_attempt_at": last_auto.isoformat() if last_auto else None}

    unverified = {}
    for sn, est in sorted(mapped.items()):
        t = trust.get(est)
        if t and t[0] == "VERIFIED":
            continue
        reason = (t[1] if t and t[1] else None) or (results.get(est) or (None, None))[1]
        unverified[sn] = reason or ("NO_ROW" if t is None else "UNGRADED")
    out["unverified"] = unverified
    if not unverified:
        out["reason"] = "every VERIFIED-mapped store-day is VERIFIED"
        return out

    loaded = [r for r in runs if r["status"] in ("succeeded", "partial")]
    latest = loaded[-1] if loaded else None
    if latest is None:
        if not runs:
            action, why = NETWORK, "no ingestion run recorded for the date"
            recoverable = True
        else:
            day_att = [a for a in state["attempts"]
                       if a["outcome"] not in (SKIPPED_LOGIN_GUARD, ESCALATED)]
            if day_att and day_att[-1]["outcome"] == LOGIN_REJECTED:
                recoverable, why = True, LOGIN_BEHIND_GUARD
            elif day_att:
                recoverable = bool(day_att[-1]["recoverable"])
                why = f"latest attempt {day_att[-1]['outcome']}"
            else:
                recoverable, why = _failure_class_from_run(runs[-1])
            action = NETWORK if recoverable else MANUAL
            why = f"no loaded run; {why}"
    else:
        checks = (latest.get("reconciliation_detail") or {}).get("checks") or []
        day_failed = [c.get("check") for c in checks
                      if c.get("ok") is False and c.get("check") not in PER_STORE_CHECKS]
        rec = {sn: r for sn, r in unverified.items() if r in RECOVERABLE_STORE_REASONS
               or r == "NO_ROW"}
        out["manual"] = {sn: r for sn, r in unverified.items() if sn not in rec}
        if day_failed:
            action, recoverable = NETWORK, True
            why = f"day-level check(s) failed: {', '.join(day_failed)}"
        elif rec:
            action, recoverable = STORES, True
            out["stores"] = sorted(rec)
            why = "store-day(s) not verified: " + ", ".join(f"{s}={r}" for s, r in sorted(rec.items()))
        else:
            action, recoverable = MANUAL, False
            why = "unverified store-day(s) not automatically recoverable: " + ", ".join(
                f"{s}={r}" for s, r in sorted(out["manual"].items()))
    out["reason"] = why
    if action in (NETWORK, STORES):
        if len(auto) >= MAX_AUTO_ATTEMPTS_PER_DATE:
            out["action"] = ESCALATE
            out["reason"] = (f"{why}; automatic recovery exhausted "
                             f"({len(auto)}/{MAX_AUTO_ATTEMPTS_PER_DATE} attempts): needs review")
            return out
        if last_auto is not None and (now - last_auto).total_seconds() < \
                MIN_HOURS_BETWEEN_AUTO_ATTEMPTS * 3600:
            out["action"] = WAIT
            out["reason"] = (f"{why}; last automatic attempt {last_auto.isoformat(timespec='minutes')}"
                             f" is under {MIN_HOURS_BETWEEN_AUTO_ATTEMPTS:g} h ago")
            return out
    out["action"] = action
    return out


def already_escalated(state):
    """True when an ESCALATED row is newer than every automatic attempt, so the
    escalation is recorded once, not on every sweep."""
    att = state["attempts"]
    esc = [a for a in att if a["outcome"] == ESCALATED]
    auto = [a for a in att if a["trigger"] in AUTO_TRIGGERS
            and a["outcome"] not in (SKIPPED_LOGIN_GUARD, ESCALATED)]
    if not esc:
        return False
    return not auto or esc[-1]["finished_at"] >= auto[-1]["finished_at"]
