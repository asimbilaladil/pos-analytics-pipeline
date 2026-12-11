# HME store-level validation and automatic recovery

Pipeline: `hme_load` 1.8.0, `hme_daily_ingest` 1.5.0, `hme_reconciliation_retry` 1.2.0,
`hme_gap_sweep` 1.0.0, migration 73.
Downloader: `hme_querydata` 1.10.0 (asimbilaladil/hme-report-downloader): 1.9.0 store-level goal
validation + 1.10.0 Outliers report format change.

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

## 2026-12-06 onward: HME changed the Outliers report

From 2026-12-06 every daily run failed again, for a **different** reason:
- `MANDATORY REPORT FAILED: outliers-client: ambiguous structure: both old and new
  naming present`, followed by extractor rc=1, no facts and a failed run.
- Runs 638–640 (12-06..12-08) were recorded that way.
- 12-09 has **no run row at all**. Attempts 1–2 failed the same way; attempt 3 hung
  until the orchestrator's 30-minute `subprocess` timeout. The uncaught
  `TimeoutExpired` then killed the job before it could record anything.

**What HME changed.** Taken from a read-only structural probe on 2026-12-10 plus the
real captures:
- The Outliers report moved its date control to the renamed model: a `Dim_Date[Date]`
  slicer on the "Outliers CD" page, where it used to be a `Date_Table[Date]`
  report filter.
- User scope moved to `Dim_User_Info[User_EmailAddress]`.
- The fact table kept its old name, `Device Event Statistics`.
- In the queries:
  - the store number is now `Store_Number`;
  - the store name comes from `DIM_Stores.Store_Name`;
  - the breakdown percentages are renamed `%1`. Verified on real data: each is
    component count / All Car Records, the same definition as before.
- Performance Analysis, Trend and Multi did not change.

The downloader's detector correctly refused the unknown old/new mix. What was missing
was a supported, validated reading of this specific shape. Downloader 1.10.0 adds one,
for this report only. See the downloader README, "Outliers report format change".

**Pipeline changes for this incident**
- `run_extractor` catches the timeout. The run is recorded as failed with
  `extractor rc=124 (timed out after 1800s, login ok|not confirmed)`. After a
  confirmed login it is recoverable; without one it counts against the login guard.
- A failed run's reason now carries the extractor's own refusal line (for example
  `MANDATORY REPORT FAILED: outliers-client: ...`), so the day incident names the
  failed rule.
- The store-scoped total recomputation treats a missing value as unknown, never 0.

**Evidence (isolated, no production change).**
- Real captures of 2026-12-04..09 were taken on 2026-12-10 with ONE supervised
  read-only login: no facts written to `/var/lib/laynes/hme/raw`, nothing loaded.
- They are replayed by `tests/test_hme_outliers_recovery.py` through the
  downloader's `build_document()` and this loader, in the isolated database. Results
  are in the "Backfill plan" table below.
- Automatic recovery does **not** pick up 12-06..08 (rc=1 is `MANUAL` by design: it
  needed a code change). They are recovered by the supervised backfill in the
  runbook. 12-09 (no run row) plans `NETWORK`.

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
| old (88e4107) | old (28db02c) | today: one store's goal excess refuses the day; since 2026-12-06 **every** day is refused at the Outliers report |
| **new** | old | as today for extraction; plus audit, login guard and VERIFIED protection |
| old | **new** | safe: a quarantined store has no goal row, so the old loader grades it PARTIAL / FACT_SET_MISSING (never VERIFIED; tested). The new-format Outliers extract loads identically through the old loader (tested on real 12-09). rc 6/7 are still retried 3× by the old loop, as rc 1 is today |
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
   `.venv` is untouched. Run these there (all offline):
   - `tools/test_store_level_validation.py`;
   - `tools/test_goal_consistency.py`;
   - `tools/test_outliers_compat.py`;
   - `tools/test_date_structure_js.py`.

   Then run `tools/replay_capture.py` on one fixture capture. It must print
   `exit 0 -- fresh`.
5. **Plan, read-only**: `venv/bin/python hme_gap_sweep.py --plan`. This logs in nowhere
   and writes nothing. Expected plans:
   - 12-04 and 12-05: `NETWORK`;
   - 12-06..12-08: `MANUAL` (rc=1);
   - 12-09: `NETWORK` (no run row).
6. **Single-date controlled test on production source, 2026-12-09** (one login, nothing
   else running):
   - Command: `venv/bin/python hme_backfill.py --start 2026-12-09 --end 2026-12-09 --max-attempts 1`
   - **Expect in the log:**
     - `outliers-client: ok=True strategy=HYBRID_FACT_PAGE_SLICER target=Dim_Date[Date] page=Outliers CD`;
     - the other three reports as before;
     - `freshness: OK`.
   - **Expect in the database:**
     - one run with `reconciliation_ok = true`;
     - 11 VERIFIED store-days;
     - one `hme_extract_attempt` row (trigger `backfill`, outcome `LOADED`);
     - the facts file's `source_formats.outliers-client.fact_schema = dim_stores`;
     - every other date's rows unchanged.
   - **Stop on any other outcome.** Nothing is retried blindly. This proves the new Outliers
     handling against production source before anything is automated.
7. **2026-12-08, 12-07, 12-06**: the same command, one date at a time, with the same
   expectations.
8. **2026-12-05, then 2026-12-04**: one date at a time. These re-extract the
   Shepherd-goal days with the 1.9.0 store-level goal rule. Expect:
   - 11 VERIFIED; **or**
   - 10 VERIFIED and Shepherd `PARTIAL / GOAL_UNVERIFIED` with the counts.

   Anything else is a stop.
9. **Verify all 11 stores × 6 days** (read-only):
   ```sql
   SELECT business_date, trust_status, count(*)
     FROM v_hme_store_day_trust_llm
    WHERE business_date BETWEEN '2026-12-04' AND '2026-12-09'
    GROUP BY 1, 2 ORDER BY 1, 2;
   ```
10. **Wait for one unattended daily run.** The next 05:30 run (business date 12-10) must load
    11 VERIFIED, using the Outliers hybrid.
    - Until then, **no recovery automation is switched on**.
    - If the 05:30 run fails, stop and investigate. Steps 11–12 do not happen.
11. **Retry recovery**:
    - `systemctl edit hme-reconciliation-retry.service` → `Environment=HME_RETRY_RECOVERY=1`,
      then `daemon-reload`.
    - Watch one 10:15 run.
12. **Gap sweep**, on a later day than step 11:
    - Install `systemd/hme-gap-sweep.{service,timer}` into `/etc/systemd/system`. Do not
      enable it yet.
    - Run `systemctl start hme-gap-sweep.service` once, supervised, and read
      `gap-sweep-<date>.log`.
    - Then `systemctl enable --now hme-gap-sweep.timer`. It must read 18:45 UTC in CST.
    - Add `"hme-gap-sweep" = "HIGH"` to `[services.job_units]` and `hme-gap-sweep.timer` to
      `services.timers` in `/etc/laynes/monitor.toml`.
13. **Monitoring verification**: next data pass.
    - The 12-04..12-09 day incidents resolve when their day reconciles.
    - The old per-store "no ingestion run" incidents resolve store by store as each becomes
      VERIFIED.
    - Shepherd keeps one precise "goal counts do not match" incident while it is PARTIAL.
    - Nothing is closed by hand.

## Backfill plan (none of this runs during development)

| Date | Original cause | Plan |
|---|---|---|
| 2026-12-04 | goal-bucket refusal (Shepherd +15) | runbook step 8. **Replayed from the 2026-12-10 capture: 11 VERIFIED.** Shepherd's PA, Outliers and Trend have since settled at 387, exactly the goal visual's count: the discrepancy was late-arriving source data, not a counting difference |
| 2026-12-05 | goal-bucket refusal (Shepherd +43 → +15, 109 +2) | runbook step 8. **Replayed: 11 VERIFIED.** Shepherd settled at 359 = goal buckets |
| 2026-12-06 | Outliers report format change (rc=1, run 638) | runbook step 7. **Replayed: 11 VERIFIED** (PA = Outliers departures = Trend at every store) |
| 2026-12-07 | same (run 639) | runbook step 7. **Replayed: 11 VERIFIED** |
| 2026-12-08 | same (run 640) | runbook step 7. **Replayed: 11 VERIFIED** |
| 2026-12-09 | same; attempt 3 timed out, **no run row** | runbook step 6, the first controlled date. **Replayed: 11 VERIFIED** |
| 2026-10-02..05 | NEW-model rollout: PA returned **0 store rows** (goals 34), rc 3 on every attempt | recoverable only if HME still serves those dates. Never retried since 10-06. First **one** single-date backfill of 10-02 with `--max-attempts 1`. If PA returns rows that reconcile, do 10-03..05 one at a time |
| 2026-10-07 | `TenantScopeError: no store identifiers in result` (rollout) | after 10-02 succeeds, one single-date backfill. A repeat of the same error means a human decision, not more attempts |
| 2026-11-26 Pasadena / Nederland | genuine absence (Thanksgiving) | **no action**: the incidents stay open until the closures are confirmed in `closures.store_days` |

The replays are from real captures, but the production backfill re-extracts the days. The
loaded figures must therefore match those expectations, or the runbook stops.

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
5. **Monitor**: remove the `monitor.toml` entries from step 12.

No full-database restore is ever needed: no existing row is changed by the migration.
