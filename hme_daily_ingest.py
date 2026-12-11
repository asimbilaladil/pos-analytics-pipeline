#!/usr/bin/env python3
"""Production HME daily ingest orchestrator (extract -> guard -> reconcile -> load).

    venv/bin/python hme_daily_ingest.py                   # Chicago yesterday
    venv/bin/python hme_daily_ingest.py --date 2026-09-14 # explicit backfill of one day
    venv/bin/python hme_daily_ingest.py --dry-run

One process, two applications: the extractor lives in the separate downloader
repo (/opt/hme-report-downloader) and is invoked as a subprocess; the load and
the run record live here. A single orchestration service is simpler and more
reliable than two units with ordering, because a failed extract must prevent the
load rather than merely be sequenced before it.

Canonical source is Power BI explore/querydata. PDFs are never parsed.

Safety posture:
  * target date is computed ONLY from America/Chicago (zoneinfo), never from the
    host's UTC date, a filename, a folder name, or a PDF's printed range;
  * flock prevents overlapping runs;
  * extraction failure, tenant-scope failure, or a stale/incomplete source all
    end the run as failed/partial -- never SUCCESS;
  * the loader independently re-checks tenant safety before writing;
  * bounded backoff retries a transient failure a few times, then gives up.
"""
import argparse
import datetime
import fcntl
import json
import os
import subprocess
import sys
import time
import zoneinfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hme_load  # noqa: E402
import hme_recovery as recovery  # noqa: E402

CHICAGO = zoneinfo.ZoneInfo("America/Chicago")
DOWNLOADER = os.environ.get("HME_DOWNLOADER_DIR", "/opt/hme-report-downloader")
RAW_DIR = os.environ.get("HME_RAW_DIR", "/var/lib/laynes/hme/raw")
LOG_DIR = os.environ.get("HME_LOG_DIR", "/var/lib/laynes/hme/logs")
LOCK_PATH = os.environ.get("HME_LOCK_PATH", "/var/lib/laynes/hme/state/ingest.lock")
ENV_FILE = os.environ.get("HME_ENV_FILE", "/etc/laynes/hme-downloader.env")
ORCHESTRATOR_VERSION = "hme_daily_ingest/1.5.0"

# --- process exit contract (shared with hme_reconciliation_retry.py) --------
# systemd's SuccessExitStatus decides which of these light the unit red. The
# unit lists "0 3 5 75" and deliberately omits 2.
#
#   0  complete AND reconciled -- a fully clean production day.
#   1  hard failure: extraction exhausted, safety/tenant abort, missing
#      VERIFIED store, unknown model/schema. Always red, never retried here.
#   2  reconciliation FAILED. The day loaded and is idempotently correctable,
#      but cross-source checks disagree, so it needs attention or a delayed
#      retry once the source settles. Red on purpose.
#   3  ACCEPTED PARTIAL: tenant security passed, all VERIFIED stores present,
#      reconciliation passed, and the only absent stores are OUT_OF_SCOPE.
#      This is the policy working, not a fault -- a chronically absent
#      OUT_OF_SCOPE store (e.g. Frisco) must not leave the unit red daily,
#      because a unit that fails every morning stops being a signal.
#   4  PARTIAL STORES: the day loaded for every store HME returned, but at
#      least one VERIFIED store FAILED (no access / no data) or is PARTIAL.
#      Red on purpose: a stale or inaccessible location must keep alerting.
#      Per-store outcomes are in hme_store_ingest_result.
#   5  RECONCILIATION PENDING SCHEDULED RETRY (scheduled primary run only).
#      Exactly the exit-2 shape, narrowed: the ONLY failed checks are the
#      source-settling cross-checks (Trend or Outliers still behind
#      Performance Analysis), every other gate passed, the run is precisely
#      the one hme_reconciliation_retry will judge eligible, and that retry
#      is still due today. The database is unchanged by this code: the run
#      stays status='partial', reconciliation_ok=false, and the lagging
#      store-days stay PARTIAL / UNVERIFIED (excluded by the trust gate)
#      until a reconciled run exists. Not red, because the verdict belongs
#      to the retry: if the source has not settled by then, the retry exits
#      2 and ITS unit goes red. See assess_pending_retry().
#   75 EX_TEMPFAIL: harmless no-op -- another run holds the lock, or the
#      retry found nothing eligible to do.
#
# The DATABASE remains authoritative for succeeded/partial. Exit 3 never means
# "complete"; it means "safe to leave until the absent OUT_OF_SCOPE store is
# resolved". Monitoring that cares about completeness must read
# hme_ingest_run, not systemd.
EXIT_OK = 0
EXIT_HARD_FAILURE = 1
EXIT_RECONCILIATION_FAILED = 2
EXIT_ACCEPTED_PARTIAL = 3
EXIT_PARTIAL_STORES = 4
EXIT_RECONCILIATION_PENDING_RETRY = 5
EXIT_NOOP = 75

# Cross-checks whose failure is the observed "source has not settled yet"
# signature: HME's Trend dashboard (Oct-Nov 2026) or Outliers report (Sep
# 2026) lagging Performance Analysis for a store for hours after close, then
# catching up to an exact match by the 10:15 retry. Any other failed check --
# goal_d_matches_pa_threshold, store_rows_sum_vs_source_total -- is not a lag
# and keeps exit 2.
SETTLING_CHECKS = frozenset({
    "trend_total_cars_matches_pa_total_orders_per_store",
    "pa_total_orders_vs_outliers_car_departures",
})
# Latest America/Chicago wall-clock time at which a morning run may still
# defer to the same day's retry. hme-reconciliation-retry.timer fires at
# 10:15 Chicago (+ up to 180 s randomized delay) and retries Chicago-
# yesterday, i.e. this run's business date. A primary run that finishes
# later than this (a Persistent= catch-up, a long backoff) keeps exit 2,
# because no retry is guaranteed to revisit its date.
RETRY_DEFER_DEADLINE = datetime.time(10, 0)

# Per-store partial policy: one absent VERIFIED store no longer refuses the
# whole day. Set HME_PARTIAL_STORES=0 to restore the all-or-nothing behaviour.
PARTIAL_STORES = os.environ.get("HME_PARTIAL_STORES", "1") != "0"

MAX_ATTEMPTS = int(os.environ.get("HME_MAX_ATTEMPTS", "3"))
BACKOFF_SECONDS = [0, 300, 900]   # bounded: immediate, +5 min, +15 min


def chicago_target_date(now=None):
    """The most recent COMPLETED America/Chicago calendar date.

    Calendar arithmetic in the Chicago zone, so it stays correct across both DST
    transitions: this is a daily-calendar job, not a fixed UTC offset.
    """
    now = now or datetime.datetime.now(CHICAGO)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    return now.astimezone(CHICAGO).date() - datetime.timedelta(days=1)


def classify_partial_exit(res, log=None):
    """Map a PARTIAL load result onto the exit contract. Fail-closed.

    Only one shape earns EXIT_ACCEPTED_PARTIAL: reconciliation passed, every
    VERIFIED store is present, and the sole reason the day is incomplete is
    absent OUT_OF_SCOPE stores. Anything else -- a failed check, a missing
    VERIFIED store, a missing store of unknown status -- is EXIT_RECONCILIATION_
    FAILED, so an unfamiliar partial is escalated rather than quietly accepted.
    """
    say = log or (lambda m: None)
    if not res.get("reconciliation_ok"):
        say("exit 2: reconciliation failed -- needs attention or a delayed retry")
        return EXIT_RECONCILIATION_FAILED

    c = res.get("completeness") or {}
    missing_statuses = set(c.get("missing_mapping_statuses") or [])
    v_obs = c.get("verified_observed_count")
    v_exp = c.get("verified_expected_count")

    if v_obs is None or v_exp is None or v_obs != v_exp:
        say(f"exit 2: VERIFIED coverage is {v_obs}/{v_exp}, not full")
        return EXIT_RECONCILIATION_FAILED
    if not missing_statuses:
        # Reconciled and nothing identifiably missing, yet not 'succeeded'.
        # Unexplained: escalate rather than accept.
        say("exit 2: partial with no identified missing store -- unexplained")
        return EXIT_RECONCILIATION_FAILED
    if missing_statuses - {"OUT_OF_SCOPE"}:
        say(f"exit 2: missing stores include non-OUT_OF_SCOPE {sorted(missing_statuses)}")
        return EXIT_RECONCILIATION_FAILED

    say(f"exit 3: accepted partial -- reconciled, VERIFIED {v_obs}/{v_exp} present, "
        f"only OUT_OF_SCOPE absent {c.get('missing_store_numbers')}")
    return EXIT_ACCEPTED_PARTIAL


def assess_pending_retry(res, run, *, target, now):
    """May a scheduled morning run defer its reconciliation verdict to the
    same day's hme-reconciliation-retry? Pure and fail-closed.

    Returns (defer: bool, reason: str). This never changes what was loaded or
    how it is graded; it only decides whether exit 2 (red now) becomes exit 5
    (verdict owned by the retry later today). Every condition must hold:

      * the load is partial and NOT reconciled;
      * the only failed checks are SETTLING_CHECKS (a source lag signature);
      * every non-SUCCESS store result is PARTIAL / RECONCILIATION_MISMATCH,
        so no FAILED, NO_ACCESS or missing VERIFIED store hides behind it;
      * the latest network-wide run for the date IS this run, and the retry's
        own assess_retry_eligibility() accepts it -- the decision the retry
        will actually make, not a re-implementation of it;
      * it is still the morning after the business date, before
        RETRY_DEFER_DEADLINE, so the scheduled retry will revisit this date.

    The caller (_maybe_defer_to_retry) additionally requires the retry timer
    to be active in systemd.
    """
    if not res or not run:
        return False, "no load result or run record"
    if res.get("status") != "partial" or res.get("reconciliation_ok") is not False:
        return False, "not an unreconciled partial load"
    checks = (res.get("reconciliation") or {}).get("checks") or []
    failed = {c.get("check") for c in checks if not c.get("ok")}
    if not failed:
        return False, "reconciliation failed but no failed check is identified"
    if failed - SETTLING_CHECKS:
        return False, ("failed check(s) are not a source-settling lag: "
                       + ", ".join(sorted(failed - SETTLING_CHECKS)))
    for r in res.get("store_results") or []:
        if r.get("status") in ("SUCCESS", "SKIPPED"):
            continue
        if (r.get("status"), r.get("reason_code")) != ("PARTIAL", "RECONCILIATION_MISMATCH"):
            return False, (f"store {r.get('revel_establishment_id')} is "
                           f"{r.get('status')}/{r.get('reason_code')}, not a lag")
    if run.get("run_id") != res.get("run_id"):
        return False, (f"latest network run for {target} is {run.get('run_id')}, "
                       f"not this run {res.get('run_id')}")
    import hme_reconciliation_retry as retry     # local: retry imports this module
    eligible, why = retry.assess_retry_eligibility(run)
    if not eligible:
        return False, f"the retry would not revisit it: {why}"
    if now.tzinfo is None:
        return False, "now must be timezone-aware"
    local = now.astimezone(CHICAGO)
    due = datetime.date.fromisoformat(str(target)) + datetime.timedelta(days=1)
    if local.date() != due or local.time() >= RETRY_DEFER_DEADLINE:
        return False, (f"no retry is still scheduled for {target} "
                       f"(Chicago now {local.isoformat(timespec='minutes')})")
    return True, ("source-settling lag only (" + ", ".join(sorted(failed))
                  + "); today's 10:15 Chicago retry owns the verdict")


def log(msg, fh=None):
    line = f"{datetime.datetime.now(CHICAGO).isoformat(timespec='seconds')} {msg}"
    print(line, flush=True)
    if fh:
        fh.write(line + "\n")
        fh.flush()


def load_env_file(path):
    """Read HME credentials for the child process only. Values are never logged."""
    if not os.path.exists(path):
        raise SystemExit(f"env file not found: {path}")
    env = {}
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            env[k.strip()] = v.strip().strip('"').strip("'")
    for required in ("HME_USERNAME", "HME_PASSWORD"):
        if not env.get(required):
            raise SystemExit(f"{required} missing or empty in {path}")
    return env


def refresh_tenant_inventory(conn, fh):
    """Re-export the allowlist so the extractor guards against current truth."""
    path = os.environ.get("HME_TENANT_INVENTORY",
                          "/var/lib/laynes/hme/state/tenant_inventory.json")
    cur = conn.cursor()
    # mapping_status travels with the allowlist so the extractor can tell a
    # missing VERIFIED store (hard stop) from a missing OUT_OF_SCOPE one
    # (incomplete, but loadable).
    cur.execute("""SELECT hme_store_number, hme_store_name, mapping_status
                   FROM hme_store_mapping WHERE active ORDER BY hme_store_number""")
    inv = [{"hme_store_number": a, "hme_store_name": b, "mapping_status": c}
           for a, b, c in cur.fetchall()]
    if not inv:
        raise SystemExit("refusing to run: hme_store_mapping has no active stores")
    tmp = path + ".tmp"
    with open(tmp, "w") as out:
        json.dump(inv, out, indent=1)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    log(f"tenant inventory refreshed: {len(inv)} active stores", fh)
    return len(inv)


# stdout of the most recent extractor run, used only to classify a failure
# (e.g. whether the login completed). Never contains credentials.
LAST_EXTRACTOR_OUTPUT = {"stdout": ""}


# Hard ceiling on one extractor invocation; a normal run takes 5-6 minutes.
EXTRACTOR_TIMEOUT_S = 1800
RC_EXTRACTOR_TIMEOUT = recovery.RC_EXTRACTOR_TIMEOUT


def run_extractor(date, env, fh):
    """Returns (returncode, facts_path_or_None). The extractor's stdout is kept
    in LAST_EXTRACTOR_OUTPUT for failure classification."""
    LAST_EXTRACTOR_OUTPUT["stdout"] = ""
    cmd = [os.path.join(DOWNLOADER, ".venv/bin/python"),
           os.path.join(DOWNLOADER, "hme_querydata.py"), "--date", date]
    if PARTIAL_STORES:
        cmd.append("--partial-stores")
    child = dict(os.environ)
    child.update(env)
    child["HME_RAW_DIR"] = RAW_DIR
    try:
        proc = subprocess.run(cmd, cwd=DOWNLOADER, env=child,
                              capture_output=True, text=True, timeout=EXTRACTOR_TIMEOUT_S)
    except subprocess.TimeoutExpired as e:
        # 2026-12-10: attempt 3 for 12-09 hung for the full 30 min; the uncaught
        # TimeoutExpired killed the orchestrator before any run row was written,
        # so the day showed "no ingestion run" instead of a recorded failure.
        # The killed extractor writes no facts. Its partial output is kept so the
        # classifier can tell whether the login had completed.
        def _txt(b):
            return b.decode("utf-8", "replace") if isinstance(b, bytes) else (b or "")
        so, se = _txt(e.stdout), _txt(e.stderr)
        LAST_EXTRACTOR_OUTPUT["stdout"] = so + "\n" + se[-4000:]
        for line in so.splitlines():
            log(f"  [extract] {line}", fh)
        log(f"  [extract] TIMED OUT after {EXTRACTOR_TIMEOUT_S}s; extractor killed", fh)
        return RC_EXTRACTOR_TIMEOUT, None
    LAST_EXTRACTOR_OUTPUT["stdout"] = (proc.stdout or "") + "\n" + (proc.stderr or "")[-4000:]
    for line in (proc.stdout or "").splitlines():
        log(f"  [extract] {line}", fh)
    if proc.returncode != 0:
        # stderr can carry a traceback; it never carries credentials because the
        # extractor only ever reads them from the environment.
        for line in (proc.stderr or "").splitlines()[-15:]:
            log(f"  [extract:err] {line}", fh)
    candidates = sorted(
        (os.path.join(RAW_DIR, date, f) for f in os.listdir(os.path.join(RAW_DIR, date))
         if f.startswith("querydata-facts") and f.endswith(".json")),
        key=os.path.getmtime, reverse=True) if os.path.isdir(os.path.join(RAW_DIR, date)) else []
    return proc.returncode, (candidates[0] if candidates else None)


def _read_doc_since(path, since_epoch):
    """The facts document at `path` if THIS attempt wrote it (mtime >= start)."""
    try:
        if path and os.path.getmtime(path) >= since_epoch:
            with open(path) as f:
                return json.load(f)
    except (OSError, ValueError):
        pass
    return None


def _record(target, *, trigger, attempt, started, outcome, recoverable, login_failed=False,
            rc=None, run_id=None, only_stores=None, dry_run=False, detail=None, fh=None):
    """Audit one extractor invocation. Never lets an audit failure hide the
    ingest outcome: a database problem here is logged, not raised."""
    try:
        conn = hme_load.connect()
        try:
            recovery.record_attempt(conn, target, trigger=trigger, attempt=attempt,
                                    started_at=started, outcome=outcome,
                                    recoverable=recoverable, login_failed=login_failed,
                                    extractor_rc=rc, run_id=run_id, store_scope=only_stores,
                                    dry_run=dry_run, detail=detail)
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001
        log(f"warning: could not record the attempt ({type(e).__name__}: {e})", fh)


def _login_allowed(trigger, fh):
    try:
        conn = hme_load.connect()
        try:
            return recovery.login_guard(conn, trigger=trigger, env_file=ENV_FILE)
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001
        # Automatic recovery fails closed. The scheduled daily run keeps its
        # pre-guard behaviour (one attempt; a failed login still ends the loop).
        why = f"login guard could not be evaluated ({type(e).__name__})"
        return trigger not in recovery.AUTO_TRIGGERS, why


def classify_store_results(res, log=None):
    """Exit code for a loaded day, store results first. Fail-closed."""
    say = log or (lambda m: None)
    if res["status"] == "succeeded":
        return EXIT_OK
    bad = [r for r in res.get("store_results") or []
           if r["status"] in ("FAILED", "PARTIAL")]
    if not res.get("reconciliation_ok"):
        say("exit 2: reconciliation failed -- needs attention or a delayed retry")
        return EXIT_RECONCILIATION_FAILED
    if bad:
        say("exit 4: partial stores -- " + ", ".join(
            f"{r['revel_establishment_id']}={r['status']}/{r['reason_code']}" for r in bad))
        return EXIT_PARTIAL_STORES
    return classify_partial_exit(res, log=log)


def ingest_date(target, *, env, fh, max_attempts=MAX_ATTEMPTS, dry_run=False,
                backoff=None, only_stores=None, trigger="daily"):
    """Extract -> load ONE business date. Caller holds the lock.

    Returns (exit_code, load_result_or_None, reason). Retries only a failed
    extraction (no facts produced); a loaded day is never re-extracted here,
    so a store that is absent for a structural reason (no access) does not
    burn three attempts and 37 minutes.

    Every extractor invocation is classified and audited (hme_extract_attempt).
    Before each one the login guard is consulted; a failed LOGIN ends the loop
    at once -- HME locks the account after 5 failed logins, so a rejected
    password is never re-submitted by a backoff loop.
    """
    backoff = BACKOFF_SECONDS if backoff is None else backoff
    scope_kw = {"only_stores": list(only_stores)} if only_stores else {}
    started = datetime.datetime.now(datetime.timezone.utc)
    last_reason = "no attempt ran"
    for attempt in range(1, max(1, max_attempts) + 1):
        delay = backoff[min(attempt - 1, len(backoff) - 1)]
        if delay and attempt > 1:
            log(f"backoff {delay}s before attempt {attempt}", fh)
            time.sleep(delay)
        log(f"--- attempt {attempt}/{max_attempts} ---", fh)

        allowed, why = _login_allowed(trigger, fh)
        if not allowed:
            last_reason = f"LOGIN GUARD: {why}"
            log(f"attempt {attempt} not started: {last_reason}", fh)
            _record(target, trigger=trigger, attempt=attempt,
                    started=datetime.datetime.now(datetime.timezone.utc),
                    outcome=recovery.SKIPPED_LOGIN_GUARD, recoverable=False,
                    only_stores=only_stores, dry_run=dry_run, detail={"reason": why}, fh=fh)
            break
        a_started = datetime.datetime.now(datetime.timezone.utc)
        LAST_EXTRACTOR_OUTPUT["stdout"] = ""
        rc, facts_path = run_extractor(target, env, fh)
        out = LAST_EXTRACTOR_OUTPUT["stdout"]
        if rc != 0 or not facts_path:
            fdoc = _read_doc_since(facts_path, a_started.timestamp()) if rc == 3 else None
            outcome, recoverable, login_failed, det = recovery.classify_extractor_result(
                rc, out, fdoc)
            last_reason = (f"extractor rc={rc}"
                           + (f" (timed out after {EXTRACTOR_TIMEOUT_S}s, login "
                              f"{'ok' if det.get('login_ok') else 'not confirmed'})"
                              if det.get("timed_out") else "")
                           + ("" if facts_path else "; no facts file produced")
                           + f" [{outcome}"
                           + (": not fresh: " + ", ".join(det["failed_freshness_flags"])
                              if det.get("failed_freshness_flags") else "")
                           + (": " + det["failure_rule"] if det.get("failure_rule") else "")
                           + "]")
            log(f"attempt {attempt} failed: {last_reason}", fh)
            _record(target, trigger=trigger, attempt=attempt, started=a_started,
                    outcome=outcome, recoverable=recoverable, login_failed=login_failed,
                    rc=rc, only_stores=only_stores, dry_run=dry_run, detail=det, fh=fh)
            if login_failed:
                log("login failed: no further attempt in this run (HME locks the "
                    "account after 5 failed logins)", fh)
                break
            continue

        with open(facts_path) as f:
            doc = json.load(f)
        doc["attempt"] = attempt
        if doc.get("business_date") != target:
            last_reason = (f"facts business_date {doc.get('business_date')} "
                           f"!= target {target}")
            log(f"attempt {attempt} aborted: {last_reason}", fh)
            _record(target, trigger=trigger, attempt=attempt, started=a_started,
                    outcome=recovery.DATE_MISMATCH, recoverable=False, rc=rc,
                    only_stores=only_stores, dry_run=dry_run,
                    detail={"login_ok": True, "reason": last_reason}, fh=fh)
            break

        conn = hme_load.connect()
        try:
            # The scope is passed ONLY for a store-scoped run, so the normal
            # path calls the loader exactly as before migration 64.
            res = hme_load.load(doc, conn, dry_run=dry_run,
                                allow_partial_stores=PARTIAL_STORES, **scope_kw)
        except hme_load.LoadAborted as e:
            conn.rollback()
            last_reason = f"load aborted: {e}"
            log(f"attempt {attempt}: {last_reason}", fh)
            if isinstance(e, hme_load.StoreNotInExtract):
                status = "failed"           # missing source data, not a scope breach
            else:
                status = ("aborted_tenant_scope"
                          if "tenant" in str(e).lower() or "store" in str(e).lower()
                          else "partial")
            rid = hme_load.record_failed_run(
                conn, target, status=status, reason=str(e), attempt=attempt,
                started_at=started, tenant_scope_ok=doc.get("tenant_scope_ok"),
                freshness=doc.get("freshness_detail"),
                extractor_version=doc.get("extractor_version"),
                **({"store_scope": only_stores} if only_stores else {}))
            log(f"recorded failed run_id={rid} status={status}", fh)
            conn.close()
            _record(target, trigger=trigger, attempt=attempt, started=a_started,
                    outcome=recovery.LOAD_ABORTED,
                    recoverable=isinstance(e, hme_load.StoreNotInExtract), rc=rc,
                    run_id=rid, only_stores=only_stores, dry_run=dry_run,
                    detail={"login_ok": True, "reason": str(e)[:300]}, fh=fh)
            return EXIT_HARD_FAILURE, None, last_reason   # never retry a safety abort
        finally:
            if not conn.closed:
                conn.close()

        _record(target, trigger=trigger, attempt=attempt, started=a_started,
                outcome=recovery.LOADED, recoverable=False, rc=rc,
                run_id=None if dry_run else res["run_id"], only_stores=only_stores,
                dry_run=dry_run,
                detail={"login_ok": True, "status": res["status"],
                        "reconciliation_ok": res["reconciliation_ok"],
                        "store_results": loader_summary(res)}, fh=fh)
        verdict = "SUCCESS" if res["status"] == "succeeded" else "PARTIAL"
        log(f"{verdict} run_id={res['run_id']} status={res['status']} "
            f"stores={res['store_count']} "
            f"received={res['rows_received']} written={res['rows_written']} "
            f"goals={res['goal_stats']} recon_ok={res['reconciliation_ok']}", fh)
        for c in res["reconciliation"]["checks"]:
            log(f"  recon [{'ok' if c['ok'] else 'FAIL'}] {c['check']}: "
                f"observed={c['observed']} expected={c['expected']}", fh)
        for w in res["reconciliation"]["warnings"]:
            log(f"  warning: {w}", fh)
        for r in res.get("store_results") or []:
            log(f"  store {r['revel_establishment_id']:>3} "
                f"hme={r['hme_store_number'] or '-':>8} {r['status']:8s} {r['reason_code']}", fh)
        if res["status"] != "succeeded":
            c = res.get("completeness") or {}
            why = []
            if not res["reconciliation_ok"]:
                why.append("not reconciled")
            if c and not c.get("complete"):
                why.append(
                    f"source incomplete {c.get('observed_store_count')}"
                    f"/{c.get('expected_store_count')} stores, missing "
                    f"{c.get('missing_store_numbers')} "
                    f"{c.get('missing_store_names')} "
                    f"{c.get('missing_mapping_statuses')} "
                    f"(VERIFIED {c.get('verified_observed_count')}"
                    f"/{c.get('verified_expected_count')} present)")
            log(f"run {res['run_id']} is PARTIAL: facts are loaded and remain "
                f"idempotently correctable, but " + "; ".join(why or ["store results"]), fh)
        return classify_store_results(res, log=lambda m: log(m, fh)), res, res["status"]

    # every attempt exhausted
    log(f"all {max_attempts} attempt(s) failed: {last_reason}", fh)
    if not dry_run:
        conn = hme_load.connect()
        try:
            rid = hme_load.record_failed_run(
                conn, target, status="failed", reason=last_reason,
                attempt=max_attempts, started_at=started,
                **({"store_scope": only_stores} if only_stores else {}))
            log(f"recorded failed run_id={rid} status=failed", fh)
        finally:
            conn.close()
    return EXIT_HARD_FAILURE, None, last_reason


def loader_summary(res):
    """{status/reason: [establishment ids]} -- compact, for the attempt audit."""
    by = {}
    for r in res.get("store_results") or []:
        by.setdefault(f"{r['status']}/{r['reason_code']}", []).append(r["revel_establishment_id"])
    return {k: sorted(v) for k, v in sorted(by.items())}


def acquire_lock(fh):
    """The single HME ingest lock (shared with the retry and backfill jobs).
    Returns the open lock file, or None if another run holds it."""
    os.makedirs(os.path.dirname(LOCK_PATH), mode=0o700, exist_ok=True)
    lock = open(LOCK_PATH, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        log("another HME ingest run holds the lock; exiting without action", fh)
        return None
    os.chmod(LOCK_PATH, 0o600)
    return lock


RETRY_TIMER = "hme-reconciliation-retry.timer"


def retry_timer_active():
    """True only if systemd reports the retry timer active. Exit 5 hands the
    verdict to that timer's run, so without it the morning must stay red.
    Any error (no systemctl, not systemd, timeout) is False."""
    try:
        return subprocess.run(["systemctl", "is-active", "--quiet", RETRY_TIMER],
                              timeout=15, check=False).returncode == 0
    except Exception:  # noqa: BLE001
        return False


def _maybe_defer_to_retry(code, res, target, fh):
    """Exit 5 instead of 2 when assess_pending_retry() allows it. Any error
    while deciding keeps exit 2 -- the red, attention-needed answer."""
    if not retry_timer_active():
        log(f"exit 2 kept: {RETRY_TIMER} is not active, so no retry will revisit {target}", fh)
        return code
    try:
        import hme_reconciliation_retry as retry
        conn = hme_load.connect()
        try:
            run = retry.latest_run(conn, target)
        finally:
            conn.close()
        defer, why = assess_pending_retry(res, run, target=target,
                                          now=datetime.datetime.now(CHICAGO))
    except Exception as e:  # noqa: BLE001 -- fail closed to exit 2
        log(f"exit 2 kept: could not assess a pending retry ({type(e).__name__}: {e})", fh)
        return code
    if not defer:
        log(f"exit 2 kept: {why}", fh)
        return code
    log(f"exit 5: reconciliation pending scheduled retry -- {why}. The run stays "
        f"partial/unreconciled and its lagging store-days stay UNVERIFIED.", fh)
    return EXIT_RECONCILIATION_PENDING_RETRY


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=None,
                    help="YYYY-MM-DD; default = America/Chicago yesterday")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--max-attempts", type=int, default=MAX_ATTEMPTS)
    args = ap.parse_args()

    target = args.date or chicago_target_date().isoformat()
    datetime.date.fromisoformat(target)

    os.makedirs(LOG_DIR, mode=0o700, exist_ok=True)
    log_path = os.path.join(LOG_DIR, f"daily-ingest-{target}.log")

    with open(log_path, "a") as fh:
        os.chmod(log_path, 0o600)
        now_chi = datetime.datetime.now(CHICAGO)
        log(f"=== HME daily ingest {ORCHESTRATOR_VERSION} ===", fh)
        log(f"chicago now      : {now_chi.isoformat(timespec='seconds')}", fh)
        log(f"host utc now     : {datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds')}", fh)
        log(f"target business_date (Chicago yesterday): {target}", fh)
        log(f"partial-store policy: {'on' if PARTIAL_STORES else 'off'}", fh)

        lock = acquire_lock(fh)
        if lock is None:
            return EXIT_NOOP
        lock.write(f"{os.getpid()} {target}\n")
        lock.flush()
        try:
            env = load_env_file(ENV_FILE)
            conn = hme_load.connect()
            try:
                inv_n = refresh_tenant_inventory(conn, fh)
            finally:
                conn.close()
            code, _res, _why = ingest_date(target, env=env, fh=fh,
                                           max_attempts=args.max_attempts,
                                           dry_run=args.dry_run)
            if (code == EXIT_RECONCILIATION_FAILED and _res is not None
                    and args.date is None and not args.dry_run):
                code = _maybe_defer_to_retry(code, _res, target, fh)
            log(f"tenant inventory used: {inv_n} stores; exit {code}", fh)
            return code
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
            lock.close()


if __name__ == "__main__":
    sys.exit(main())
