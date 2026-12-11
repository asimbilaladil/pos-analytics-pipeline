# R365 daily sales & labour sync (PROVISIONAL)

The weekly R365 operational load is unchanged. It runs Thursday 20:00 America/Chicago, loads the latest **two** completed Thursday→Wednesday weeks, and grades each week **COMPLETE** (verified) or **PARTIAL** after the daily-vs-weekly reconciliation.

The daily sync adds the days of weeks the weekly job has **not graded yet**, as **PROVISIONAL** daily rows. It runs at 06:30 Chicago.

The financial GL pipeline (`r365_financial_*`) is not touched.

## Upstream contract (`GET /weekly-data?week=<Thursday>`)

Traced in the upstream service, `asimbilaladil/r365-weekly-report` @ `12102ea`: `server.js`, `src/reportEngine.js`, `src/completeness/operational.js` and `src/dateUtils.js`. Nothing on the source server was changed.

- **The source serves whole weeks only.** There is no day or range parameter. `week` must be a Thursday, otherwise HTTP 400. `mode=current` is the in-progress week.
- **Every request asks R365 for all 7 dates.** Dates R365 has not posted are returned as zero-filled rows with `noData: true`, listed in `missingDays`, and `complete` is `false`.
- **An in-progress week is accepted.** Future days come back as `noData`. **Today** comes back as a real row if R365 already holds a daily sales summary for it (a partial day).
- **The source caches every day it fetches** in its own `daily_sales` table. For a week that ended less than 7 days ago, it re-fetches only the **last 3 days of that week** (Mon–Wed). Earlier days are served from that cache.
  - So a partial day cached by an early request is not refreshed by later `/weekly-data` calls during that week.
  - The source's own daily completeness heal (after its 06:00 Chicago sync, latest 8 weeks) re-fetches **every** store-day of every **completed** week and corrects drifted values. Any early, partial day is therefore corrected once its week ends, before the Thursday 20:00 weekly load.

**Answer: yes, `/weekly-data` supports daily synchronisation, with two conditions this design enforces:**
1. Never load today or later. The cut-off is the last completed Chicago day.
2. Treat everything in an ungraded week as **provisional**. Only the Thursday weekly load, after the source's heal, may verify a week.

A daily request does cause the source to cache days of the current week, exactly as the existing `/report` and weekly calls already do. Its own heal corrects them after the week ends.

## What the daily run does (`r365_weekly_ingest.py --daily`)

- **Targets.** The current week to date, plus the latest **3** completed business days. On Thursday–Saturday that window reaches into the previous week. Each target week is fetched whole, then cut at **yesterday** (Chicago). Today and future days are never loaded, even when the source returns a row for them.
- **Graded weeks are skipped.** A week already graded (COMPLETE/PARTIAL) gets no fetch and no run row. Graded weeks change only through the weekly path, whose two-week overlap picks up later corrections.
- **Daily rows only.** The official weekly row is never written by the daily run.
- **Each run writes:**
  - one `r365_ingest_run` row per target week, with `trigger = 'daily'` and `status = 'PROVISIONAL'`, or `FAILED` with an error code;
  - the verbatim raw archive and its sha256, as the weekly run does;
  - missing store-days counted over the window, never as zero rows.
- **Idempotent.** It upserts on `(establishment_id, business_date)`. A re-run changes 0 rows; a correction updates the row in place.
- **One lock.** Daily and weekly share `/var/lib/laynes/r365/state/ingest.lock`. Daily waits up to 30 minutes (`--lock-wait 1800`), then exits 75.
- **Retries.** The same bounded HTTP retries as weekly: 3 attempts with 30 s / 120 s backoff, and no retry on 400/401/403.
- **Exit codes.** 0 = every target loaded PROVISIONAL or skipped as graded. A late store-day is recorded, not an error. 1 = a target FAILED. 75 = lock busy.

## Statuses

| `week_status` | Set by | Meaning |
|---|---|---|
| `PROVISIONAL` | daily run | Days of an ungraded week. They may still change and have no official weekly row. Never final or verified. |
| `COMPLETE` | weekly / manual / backfill | Verified: all expected stores, all 7 days, source complete, daily sums reconcile to the official weekly row |
| `PARTIAL` | weekly / manual / backfill | A finished week with gaps or a failed reconciliation |

**Guards (migration 72 and `r365_load._guard_week`, inside the write transaction, serialised per week):**
- **A daily run can never be COMPLETE or PARTIAL**, and PROVISIONAL is only ever a daily run (CHECK constraints).
- **A graded run always outranks a PROVISIONAL run** in `v_r365_completeness_llm`, whatever their ids.
- **A daily load into a graded week is refused** (`WeekAlreadyGraded`).
- **A verified week is never replaced with incomplete data.** A re-fetch that would turn a COMPLETE week into PARTIAL is refused (`DowngradeRefused`): nothing is written, and the run is recorded FAILED `DOWNGRADE_REFUSED`. The week stays COMPLETE with `latest_refresh_failed = true`, which the monitor reports.
  - **This is the one behaviour change to the weekly path.** Previously such a re-fetch overwrote the present days and demoted the week to PARTIAL.

## Views (migration 72; columns appended, grants unchanged)

- **`v_r365_completeness_llm`:** `week_status` may be `PROVISIONAL`, and there is a new `data_through` column (newest loaded day). For every existing graded week the output is byte-identical to before. This was verified on a copy of production.
- **`v_r365_store_daily_llm`:** a new `week_status` column on every daily row.
- **Unchanged:** `v_r365_store_weekly_llm` and `v_r365_store_period_llm` read only official weekly rows, so a provisional week never enters weekly or period figures.

## AI Chat and MCP

- **Gate.** `latest_daily_date` is the newest loaded day. For a provisional week that is `data_through`, never the future week end, and covered dates stop there.
  - A provisional-only scope is **allowed**, with a warning: label figures provisional with their dates, never call them final, and never compare a week-to-date total with a full week.
  - A PARTIAL-only scope still fails, as before.
  - "Last week" is still the latest COMPLETE week.
- **Guidance and semantics** describe PROVISIONAL.
- **MCP** passes `provisional_weeks_in_scope` and `latest_provisional_date` through. Each R365 day carries `provisional: true/false`, and period totals carry `provisional_days_included`. It uses the same `chat_sql` gate.
- **Financial GL figures and their verified meaning are unchanged.**

## Monitoring

**`r365.weekly`** is unchanged for graded weeks. A week that is due but held only as PROVISIONAL fails as incomplete (HIGH), exactly as a missing week would.

**New `daily_sync` result**, judged only once `r365-daily-ingest.timer` is installed (WARNING severity):
- timer disabled or inactive;
- no daily run in 30 h;
- latest daily run FAILED;
- newest loaded day more than 2 days behind yesterday.

The result has no business date, so it never moves the dashboard's "latest verified" date.

**Source detail and dashboard:**
- The source detail carries `latest_verified_week_end`, `latest_provisional_date` and the last daily run.
- The dashboard shows "provisional through <date> (daily, not yet verified)" beside "Latest verified", and "· provisional <date>" on the R365 chip.

## Rollout (after independent review and merge; nothing below has been run)

1. **Preflight (read-only):**
   - release clean at the previous commit and merge tree equals the reviewed head;
   - no R365 ingest running and the lock free;
   - outside 06:00–07:30 and 19:30–21:00 Chicago;
   - newest backup under 26 h old and restorable;
   - `pg_dump -t 'r365*'` to the evidence directory.
2. **Migration 72** as the table owner, with `lock_timeout` 5 s. Verify:
   - every existing week's `v_r365_completeness_llm` row is unchanged (hash of the old columns before and after);
   - the four views are still granted to `laynes_ro`;
   - `laynes_monitor` can still read the completeness view.
3. **Deploy code.** `git checkout --detach <merge>` in the release checkout.
   - Rebuild the frontend (`npm ci && npm run build`, then publish `dist` as before).
   - Restart **`laynes-api` only**, with no chat job active. `chat_sql` is imported by the API.
   - The MCP app copy (`/opt/laynes-mcp/app`) picks up the `mcp_server`/`chat_sql` change on its own documented deploy step and restart. Until then, MCP keeps the old gate, which refuses provisional-only scopes: fail-closed.
4. **Controlled first run.** `r365_weekly_ingest.py --daily --dry-run`, then one real `--daily` run with the unit's environment. Verify:
   - one PROVISIONAL run per target week;
   - no row dated today or later;
   - no weekly row for the in-progress week;
   - the graded weeks untouched (hash).
5. **Install** `systemd/r365-daily-ingest.{service,timer}` into `/etc/systemd/system`, then `daemon-reload` and `enable --now r365-daily-ingest.timer`.
   - Check `systemd-analyze calendar '*-*-* 06:30:00 America/Chicago'`; it must read 12:30 UTC during CST.
6. **Monitor config.** Add `"r365-daily-ingest" = "WARNING"` to `[services.job_units]` and `r365-daily-ingest.timer` to `services.timers` in `/etc/laynes/monitor.toml`. Not in the defaults, so nothing alerts before the timer exists.
7. **Observe.** For the first two weeks, compare each Thursday's weekly result with the provisional days: `daily_rows_changed` on the weekly run is the correction volume.

## Rollback

1. **Stop daily loading.** `systemctl disable --now r365-daily-ingest.timer`, and wait for any running daily unit to finish.
2. **Code.** `git -C /root/pos-analytics-pipeline-release checkout --detach <previous>`. Rebuild and publish the previous frontend, restart `laynes-api`, and roll back the MCP app copy the same way if it was updated.
3. **Data and views.** `migrations/72_r365_daily_provisional_rollback.sql` as the table owner, after a `pg_dump -t 'r365*'`.
   - It deletes **only** daily rows of weeks with no graded run (provisional-only data, reloaded by the next weekly run).
   - It returns `v_r365_completeness_llm` to graded runs only.
   - The appended columns and widened constraints stay (inert for older code).
   - Tested on a production copy: verified weeks byte-identical, and the base weekly suite passes 92/92 afterwards.
4. **Monitor config.** Remove the two `monitor.toml` entries from rollout step 6.

Never restore the full database for this change. Verified weeks are never modified by the daily sync, so rolling back never needs to touch them.
