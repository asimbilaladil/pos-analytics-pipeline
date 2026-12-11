#!/usr/bin/env python3
"""Bounded, idempotent HME gap sweep over the previous 14 Chicago business days.

    venv/bin/python hme_gap_sweep.py --plan          # read-only: what would be done
    venv/bin/python hme_gap_sweep.py                 # recover what is recoverable
    venv/bin/python hme_gap_sweep.py --dry-run       # extract + load in a rolled-back txn

For every date in the window it asks the database what is actually missing or
untrusted (hme_recovery.plan_date), store by store:

  * every VERIFIED-mapped store-day VERIFIED       -> nothing (no download)
  * no loaded day, and the failure is recoverable  -> re-extract the whole day
  * a day-level (network total) check failed       -> re-extract the whole day
  * some stores PARTIAL / unverified / missing     -> re-extract, load ONLY those
                                                      stores (store-scoped run)
  * a login failure, a safety abort, an unmapped
    store                                          -> nothing; left for a human

Safety:
  * the shared HME ingest lock (exit 75 if any other HME job holds it);
  * the login guard before EVERY extraction: a rejected password, or 2 failed
    logins in 24 h, stops all automatic logins (HME locks after 5);
  * at most MAX_DATES_PER_RUN extractions per run, one attempt each, a pause
    between dates; MAX_AUTO_ATTEMPTS_PER_DATE automatic attempts per date,
    at least MIN_HOURS_BETWEEN_AUTO_ATTEMPTS apart; then ESCALATED once;
  * every attempt, skip and escalation is recorded in hme_extract_attempt;
  * the loader never overwrites VERIFIED figures with figures that did not
    verify, and a store-scoped run never changes a day's network verdict;
  * source date and store identity come from the extract and the mapping,
    exactly as in the daily job (same extractor, guards and loader).

Exit: 0 nothing left that this run could fix; 4 something was attempted and is
still not verified; 1 an extraction failed or the login guard blocked; 75 lock.
"""
import argparse
import datetime
import fcntl
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hme_daily_ingest as ingest  # noqa: E402
import hme_load  # noqa: E402
import hme_recovery as recovery  # noqa: E402

SWEEP_VERSION = "hme_gap_sweep/1.0.0"
WINDOW_DAYS = int(os.environ.get("HME_SWEEP_WINDOW_DAYS", "14"))
MAX_DATES_PER_RUN = int(os.environ.get("HME_SWEEP_MAX_DATES", "3"))
PAUSE_SECONDS = int(os.environ.get("HME_SWEEP_PAUSE_SECONDS", "120"))
# Chicago wall-clock time before which the sweep leaves YESTERDAY alone.
YESTERDAY_OWNED_UNTIL = datetime.time(11, 0)
EXIT_OK, EXIT_HARD, EXIT_STILL = ingest.EXIT_OK, ingest.EXIT_HARD_FAILURE, ingest.EXIT_PARTIAL_STORES
EXIT_NOOP = ingest.EXIT_NOOP


def window(today, days=WINDOW_DAYS):
    """The previous `days` completed Chicago business dates, oldest first."""
    return [today - datetime.timedelta(days=i) for i in range(days, 0, -1)]


def plan_all(conn, dates, *, now=None):
    out = []
    for d in dates:
        st = recovery.read_date_state(conn, d)
        p = recovery.plan_date(d, st, now=now)
        p["_already_escalated"] = recovery.already_escalated(st)
        out.append(p)
    return out


def execute(plan, *, trigger, env, fh, dry_run=False, ingest_fn=None):
    """Run ONE planned recovery (NETWORK or STORES), one attempt. Returns
    (exit_code, result_or_None, reason). The caller holds the lock."""
    fn = ingest_fn or ingest.ingest_date
    kw = {"only_stores": plan["stores"]} if plan["action"] == recovery.STORES else {}
    return fn(plan["date"], env=env, fh=fh, max_attempts=1, dry_run=dry_run,
              trigger=trigger, **kw)


def run(plans, *, trigger, env, fh, dry_run=False, ingest_fn=None, pause=PAUSE_SECONDS,
        max_dates=MAX_DATES_PER_RUN, record=None, say=None):
    """Execute the plans in order, bounded. Pure orchestration (testable with a
    fake ingest_fn / record). Returns (exit_code, summary list)."""
    say = say or (lambda m: None)
    rec = record or (lambda **kw: None)
    summary, done, worst = [], 0, EXIT_OK
    for p in plans:
        act = p["action"]
        if act == recovery.ESCALATE and not p.get("_already_escalated"):
            rec(business_date=p["date"], outcome=recovery.ESCALATED, reason=p["reason"],
                stores=p["stores"] or None)
            say(f"{p['date']}: ESCALATED for review -- {p['reason']}")
        if act not in (recovery.NETWORK, recovery.STORES):
            summary.append((p["date"], act, None, p["reason"]))
            if act not in (recovery.NONE,):
                say(f"{p['date']}: {act} -- {p['reason']}")
            continue
        if done >= max_dates:
            summary.append((p["date"], "DEFERRED", None, "per-run limit reached"))
            say(f"{p['date']}: deferred to the next run (limit {max_dates} per run)")
            continue
        if done and pause:
            time.sleep(pause)
        done += 1
        say(f"{p['date']}: {act}{' ' + ','.join(p['stores']) if p['stores'] else ''} -- {p['reason']}")
        try:
            code, res, why = execute(p, trigger=trigger, env=env, fh=fh, dry_run=dry_run,
                                     ingest_fn=ingest_fn)
        except Exception as e:  # noqa: BLE001 -- one date never stops the sweep
            code, res, why = EXIT_HARD, None, f"{type(e).__name__}: {e}"
        summary.append((p["date"], act, code, why))
        say(f"{p['date']}: exit {code} ({why})")
        if code == EXIT_HARD:
            worst = EXIT_HARD
            if "LOGIN" in str(why).upper():
                say("login failed or guarded: no further dates in this run")
                break
        elif code not in (EXIT_OK, ingest.EXIT_ACCEPTED_PARTIAL) and worst == EXIT_OK:
            worst = EXIT_STILL
    return worst, summary


def _record_escalation(business_date, outcome, reason, stores, dry_run):
    conn = hme_load.connect()
    try:
        recovery.record_attempt(conn, business_date, trigger="sweep", attempt=0,
                                started_at=datetime.datetime.now(datetime.timezone.utc),
                                outcome=outcome, recoverable=False, store_scope=stores,
                                dry_run=dry_run, detail={"reason": reason})
    finally:
        conn.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan", action="store_true", help="print the plan; no lock, no login")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--today", default=None, help="Chicago date to sweep back from (testing)")
    args = ap.parse_args()

    now_chi = datetime.datetime.now(ingest.CHICAGO)
    today = datetime.date.fromisoformat(args.today) if args.today else now_chi.date()
    dates = window(today)
    if not args.today and now_chi.time() < YESTERDAY_OWNED_UNTIL:
        # Yesterday belongs to the 05:30 ingest and the 10:15 retry until then.
        dates = dates[:-1]
    os.makedirs(ingest.LOG_DIR, mode=0o700, exist_ok=True)
    log_path = os.path.join(ingest.LOG_DIR, f"gap-sweep-{today.isoformat()}.log")
    with open(log_path, "a") as fh:
        os.chmod(log_path, 0o600)

        def say(m):
            ingest.log(m, fh)

        say(f"=== HME gap sweep {SWEEP_VERSION} === window {dates[0]}..{dates[-1]} "
            f"(max {MAX_DATES_PER_RUN} extractions, {recovery.MAX_AUTO_ATTEMPTS_PER_DATE} "
            f"automatic attempts per date)")
        if args.plan:
            conn = hme_load.connect()
            try:
                plans = plan_all(conn, dates)
            finally:
                conn.close()
            for p in plans:
                say(f"{p['date']}: {p['action']:8s} attempts={p['auto_attempts']} "
                    f"stores={p['stores'] or '-'} -- {p['reason']}")
            return EXIT_OK

        lock = ingest.acquire_lock(fh)
        if lock is None:
            return EXIT_NOOP
        lock.write(f"{os.getpid()} sweep {today}\n")
        lock.flush()
        try:
            conn = hme_load.connect()
            try:
                plans = plan_all(conn, dates)
                allowed, why = recovery.login_guard(conn, trigger="sweep",
                                                    env_file=ingest.ENV_FILE)
            finally:
                conn.close()
            todo = [p for p in plans if p["action"] in (recovery.NETWORK, recovery.STORES)]
            guard_blocked = bool(todo) and not allowed
            if guard_blocked:
                say(f"LOGIN GUARD: {why}; {len(todo)} recoverable date(s) left for later")
                _record_escalation(todo[0]["date"], recovery.SKIPPED_LOGIN_GUARD, why,
                                   None, args.dry_run)
                plans = [dict(p, action=recovery.WAIT, reason=f"{p['reason']}; login guard")
                         if p in todo else p for p in plans]
                todo = []
            env = ingest.load_env_file(ingest.ENV_FILE) if todo else None
            if todo:
                conn = hme_load.connect()
                try:
                    ingest.refresh_tenant_inventory(conn, fh)
                finally:
                    conn.close()
            code, summary = run(
                plans, trigger="sweep", env=env, fh=fh, dry_run=args.dry_run,
                record=lambda **kw: _record_escalation(kw["business_date"], kw["outcome"],
                                                       kw["reason"], kw["stores"], args.dry_run),
                say=say)
            if guard_blocked:
                code = EXIT_HARD        # recoverable work is waiting on the login guard
            say("summary: " + json.dumps([{"date": d, "action": a, "exit": c} for d, a, c, _ in summary]))
            say(f"exit {code}")
            return code
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
            lock.close()


if __name__ == "__main__":
    sys.exit(main())
