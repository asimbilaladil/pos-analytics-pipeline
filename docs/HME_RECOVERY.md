# HME store-level validation and automatic recovery

Pipeline: `hme_load` 1.8.0, `hme_daily_ingest` 1.5.0, `hme_reconciliation_retry` 1.2.0,
`hme_gap_sweep` 1.0.0, migration 73.
Downloader: `hme_querydata` 1.9.0 (asimbilaladil/hme-report-downloader).

## Why

2026-12-04 and 2026-12-05 were lost for **all 11 stores**. HME login worked, all
11 VERIFIED stores returned data and every tenant check passed. Then one store's
goal report disagreed with its own Performance Analysis:

| Capture (Chicago) | Shepherd (HME 115) PA orders | Outliers departures | Trend cars | Goal buckets A–E |
|---|---|---|---|---|
| 12-04 05:36 | 372 | 372 | 329 | **387** |
| 12-04 06:08 | 372 | 372 | 372 | **387** |
| 12-05 05:37 | 316 | 316 | 296 | **359** |
| 12-05 06:09 | 344 | 344 | 296 | **359** |

`goal_buckets_within_day_totals` (hme_querydata 1.8.0, built to catch wrong-date-range
captures) refused the **whole extract** for any single-store excess. All three attempts
were identical, the run was recorded `failed`, and a failed day had no automatic way
back: the 10:15 retry skips `failed` and only looks at yesterday. That is the same dead
end every earlier HME incident reached (2026-10-02..05 empty PA facts, 10-07 no store
identifiers, 10-15..11-11 rejected password, 11-23 wrong-range goals).

**What the discrepancy is (Phase 1).** On 12-04 at 06:08, three independent reports agreed
at 372: PA, Outliers departures, and Trend once it had caught up. The goal visual stayed
at 387 across all three attempts. On 12-05, PA rose 316 → 344 between attempts while the
goal visual stayed at 359. Both days end 15 cars apart. This is consistent with the Multi
goal visual counting differently, or settling ahead of the other reports. It is **not**
missing data in the other ten stores, which reconciled exactly. It is not proven to be
timing either. No later capture exists, because nothing re-extracted the dates. So the
design does **not** pick a winner: the goal data is untrusted, the PA figures are kept but
not served as final, and the store is re-extracted later, with bounded attempts.

## What changes

### Downloader: store-level goal validation (`hme/facts.py`)

| Verdict | Pattern | Effect |
|---|---|---|
| `OK` | every comparable store equal | normal |
| `STORE_LEVEL` | 1–2 stores differ, fewer than half of the comparable stores, goal/PA ratio 0.5–1.5 | those stores' goal rows are **quarantined**: removed from `facts.goal_observations`, kept in `quarantined_facts`, listed in `store_validation` (UNVERIFIED, reason, counts, rule) |
| `WRONG_RANGE` | 3+ stores, or half or more, or any store outside 0.5–1.5 | the extract is refused (exit 3), as before |

The thresholds were validated against all 176 stored extracts. Every wrong-range capture
moved 9–11 stores by 1.88× or more, or by 0.005× or less in the case of the 2026-11-26
Performance Analysis wide-range capture, which is now refused on the pattern itself. Every
isolated discrepancy touched at most 2 stores, within 0.95–1.14×. **Verification has no
tolerance:** goal data is VERIFIED only when the counts are equal.

Undated captures, coverage gaps and every tenant guard are unchanged.

**Login** is one attempt per run, and its failure is classified:
- rc 6: the password was submitted and the login did not complete. This counts toward
  HME's 5-attempt lockout.
- rc 7: the login failed before the password was submitted. No attempt was consumed.

### Pipeline

- **Loader**
  - A quarantined store is `PARTIAL / GOAL_UNVERIFIED` when everything else about it
    passed. Any other problem at the same store takes precedence.
  - Its PA, Trend and Outliers rows are **stored**. Its goal observation never reaches
    goal history.
  - Quarantined rows pass the same tenant check as facts. An inconsistent
    `store_validation` section refuses the load.
  - **VERIFIED figures are never overwritten** by a run whose result for that store is not
    SUCCESS. The store is recorded as `SKIPPED / VERIFIED_KEPT`, with the would-be grade in
    the detail.
  - A store-scoped load with several stores loads the ones that returned.
- **Trust view** (`v_hme_store_day_trust_llm`): `trust_status` is `VERIFIED`, `PARTIAL`
  (GOAL_UNVERIFIED) or `UNVERIFIED`. AI Chat and MCP serve **only VERIFIED**, unchanged,
  and every consumer that knows only VERIFIED fails closed.
- **Attempt audit** (`hme_extract_attempt`): every extractor invocation by daily, retry,
  sweep or backfill, with its outcome, recoverability, `login_failed` and run id.
- **Login guard**, checked before every extraction:
  - A rejected login blocks all automatic logins until the credentials file changes. The
    documented override is to update it after checking the account.
  - Two failed logins in 24 h block every job.
  - A failed login also ends the daily backoff loop immediately.
- **Daily ingest**: unchanged schedule and exit codes. Attempts are audited, and the failed
  run names its class (e.g. `[NOT_FRESH: not fresh: goal_buckets_no_wrong_range_pattern]`).
- **10:15 retry** (1.2.0): the reconciliation retry is unchanged. A new recovery path
  re-extracts yesterday when it failed recoverably, or loads only its recoverable
  unverified stores. This path is **off until `HME_RETRY_RECOVERY=1`** (staged
  activation). Off, it logs the plan and exits 75.
- **Gap sweep** (`hme_gap_sweep.py`, `systemd/hme-gap-sweep.{service,timer}`, 12:45 Chicago,
  **not installed**):
  - **Window:** the previous 14 dates, oldest first.
  - **Planning:** each date is planned from the database (`hme_recovery.plan_date`):

    | Situation | Action |
    |---|---|
    | every VERIFIED-mapped store-day is VERIFIED | `NONE`, no download |
    | no loaded day and a recoverable failure, or a failed day-level check | `NETWORK` |
    | recoverable store reasons (GOAL_UNVERIFIED, RECONCILIATION_MISMATCH, FACT_SET_MISSING, NO_DATA, NO_ACCESS) | `STORES`, loading only those stores |
    | a day lost to a login failure | `NETWORK`, but only once the login guard is open again (credentials changed) |
    | safety aborts, unmapped stores, unknown failures | `MANUAL` |

  - **Limits:**
    - at most 3 extractions per run, one attempt each;
    - at most 4 automatic attempts per date, at least 20 h apart;
    - then `ESCALATED` once.
  - **Locking:** it uses the shared lock (exit 75) and `--plan` is read-only.
- **Monitoring**
  - **A day with no loaded run is ONE day incident.** It names the failure class
    (`extract_refused` with the rule, `login_rejected`, `ingestion_failed`,
    `missing_ingestion`) and lists every affected store. The stores report `PENDING`
    ("covered by the day-level incident"), which neither opens nor closes a store
    incident.
  - **Store incidents only for stores with missing or untrusted data.** A GOAL_UNVERIFIED
    store is reported as "HME goal counts do not match Performance Analysis", with the
    counts, the rule, the data state and the retry status, plus "automatic recovery
    exhausted" after escalation.
  - Incidents resolve only when the store-day is VERIFIED, or when the network day
    reconciles.
- **AI Chat**: GOAL_UNVERIFIED store-days are explained as "goal report counted a different
  number of cars than Performance Analysis … provisional, not final". They are still
  excluded from every figure by the server-side rewrite.

## Compatibility

| Pipeline | Downloader | Result |
|---|---|---|
| old (88e4107) | old (28db02c) | today: one store's goal excess refuses the day |
| **new** | old | as today for extraction; plus audit, login guard and VERIFIED protection |
| old | **new** | safe: a quarantined store has no goal row, so the old loader grades it PARTIAL / FACT_SET_MISSING (never VERIFIED; tested). rc 6/7 are still retried 3× by the old loop, as rc 1 is today |
| **new** | **new** | full behaviour |

**Deployment order: migration 73 → pipeline → downloader.**

## Deployment runbook (after both PRs pass independent review)

Do not start inside 05:25–06:45, 10:10–10:45 or 12:40–13:15 Chicago.

1. **Preflight (read-only)**
   - Approved merge SHAs recorded for both repositories. Each merge tree equals the reviewed
     head.
   - `/root/pos-analytics-pipeline-release` is clean at 88e4107.
   - `/opt/hme-report-downloader` is clean at 28db02c, and `git diff --stat HEAD..<merge>`
     shows only the reviewed files.
   - No HME job active, and `/var/lib/laynes/hme/state/ingest.lock` is free.
   - The newest nightly backup is under 26 h old and its last restore test passed.
   - Evidence directory `/root/deploy-backups/<ts>-hme-store-level/`:
     - `pg_dump -t 'hme_*'`, restore-tested into a scratch database;
     - hashes of `v_hme_store_day_trust_llm`, `v_hme_store_status_llm` and
       `hme_store_ingest_result`;
     - `systemctl list-timers 'hme-*'`;
     - the open HME incident list.
2. **Migration 73** as `laynes_user` (owner), with `lock_timeout 5s`. Verify:
   - the three hashes are unchanged;
   - `laynes_ro` still reads both views;
   - `laynes_monitor` can read `hme_extract_attempt`, and `laynes_ro` cannot.
3. **Pipeline code**
   - `git -C /root/pos-analytics-pipeline-release checkout --detach <pipeline merge>`.
   - Restart **`laynes-api` only**, with no chat job active (`chat_sql` wording). No
     frontend change.
   - The MCP app copy follows its own deploy step. Its HME serving is unchanged
     (VERIFIED-only).
   - The HME timers run from the release checkout, so the next 05:30 run uses 1.5.0.
4. **Downloader**: `git -C /opt/hme-report-downloader merge --ff-only <downloader merge>`. The
   `.venv` is untouched. Run `tools/test_store_level_validation.py` and
   `tools/test_goal_consistency.py` there.
5. **Single-date controlled test, 2026-12-04** (one login):
   - `venv/bin/python hme_gap_sweep.py --plan` (read-only): expect 12-04 and 12-05 `NETWORK`.
   - `venv/bin/python hme_backfill.py --start 2026-12-04 --end 2026-12-04 --max-attempts 1`
   - **Expect:**
     - 10 stores VERIFIED;
     - Shepherd either VERIFIED (if HME's goal visual now matches PA) or `PARTIAL /
       GOAL_UNVERIFIED` with the counts;
     - one `hme_extract_attempt` row (trigger backfill);
     - other dates' hashes unchanged.
   - Stop if anything else happens.
6. **2026-12-05**: the same, one date.
7. **Retry recovery**:
   - `systemctl edit hme-reconciliation-retry.service` → `Environment=HME_RETRY_RECOVERY=1`,
     then `daemon-reload`.
   - Watch one 10:15 run.
8. **Gap sweep**:
   - Install `systemd/hme-gap-sweep.{service,timer}` into `/etc/systemd/system`. Do not
     enable it yet.
   - Run `systemctl start hme-gap-sweep.service` once, supervised, and read
     `gap-sweep-<date>.log`.
   - Then `systemctl enable --now hme-gap-sweep.timer`. It must read 18:45 UTC in CST.
   - Add `"hme-gap-sweep" = "HIGH"` to `[services.job_units]` and `hme-gap-sweep.timer` to
     `services.timers` in `/etc/laynes/monitor.toml`.
9. **Monitoring verification**: next data pass.
   - The 12-04/12-05 day incidents resolve when their day reconciles.
   - The old per-store "no ingestion run" incidents resolve store by store as each becomes
     VERIFIED.
   - Shepherd keeps one precise "goal counts do not match" incident while it is PARTIAL.
   - Nothing is closed by hand.

## Backfill plan (none of this runs during development)

| Date | Original cause | Plan |
|---|---|---|
| 2026-12-04 | goal-bucket refusal (Shepherd +15) | runbook step 5. The 06:08 capture already reconciled every store except Shepherd's goal |
| 2026-12-05 | goal-bucket refusal (Shepherd +43 → +15, 109 +2) | runbook step 6. No stored capture had settled (Trend lagged at 7 stores), so this needs a fresh extract |
| 2026-10-02..05 | NEW-model rollout: PA returned **0 store rows** (goals 34), rc 3 on every attempt | recoverable only if HME still serves those dates. Never retried since 10-06. First **one** single-date backfill of 10-02 with `--max-attempts 1`. If PA returns rows that reconcile, do 10-03..05 one at a time |
| 2026-10-07 | `TenantScopeError: no store identifiers in result` (rollout) | after 10-02 succeeds, one single-date backfill. A repeat of the same error means a human decision, not more attempts |
| 2026-11-26 Pasadena / Nederland | genuine absence (Thanksgiving) | **no action**: the incidents stay open until the closures are confirmed in `closures.store_days` |

Shepherd: if a re-extract still differs, the sweep retries it (up to 4 automatic attempts,
≥ 20 h apart), then escalates. A persistent difference is a question for HME, by comparing
the two reports in the portal, not something to accept automatically.

## Rollback

1. **Stop new jobs**:
   - `systemctl disable --now hme-gap-sweep.timer`, if it was enabled;
   - remove the `HME_RETRY_RECOVERY` drop-in, then `daemon-reload`;
   - wait for the HME lock to be free.
2. **Downloader**: `git -C /opt/hme-report-downloader checkout --detach 28db02c`.
3. **Pipeline**: `git -C /root/pos-analytics-pipeline-release checkout --detach 88e4107`,
   then restart `laynes-api`.
4. **Data**: run `migrations/73_hme_store_level_validation_rollback.sql` as the owner,
   after a `pg_dump -t 'hme_*'`.
   - It relabels `GOAL_UNVERIFIED` → `FACT_SET_MISSING` (the trust view then shows those
     store-days as UNVERIFIED, still never served).
   - It relabels `VERIFIED_KEPT` → `FAILED / INGEST_ERROR` on the non-writing run, which does
     not change served trust.
   - It restores both views and keeps the attempt audit.
   - Tested: the old loader works afterwards, and migration 73 re-applies.
5. **Monitor**: remove the `monitor.toml` entries from step 8.

No full-database restore is ever needed: no existing row is changed by the migration.
