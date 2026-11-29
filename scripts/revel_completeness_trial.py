#!/usr/bin/env python3
"""Read-only trial of the Revel completeness sweep (PR #51) against production.

Runs exactly the sweep's read path for every establishment -- created_date
window fetch with order_by=id, the completeness proof (check_complete), the
local comparison (diff_orders / diff_payments) and the linked-order lookup by
id -- and REPORTS what the sweep would repair. It writes nothing:

  * the database session is opened read-only (SET SESSION ... READ ONLY), so
    any write would fail;
  * Revel is only read (HTTP GET); the saved session file is loaded, never
    saved, and an expired session aborts the trial instead of logging in;
  * raw pages go to RAW_ARCHIVE_DIR, which this script requires to be set to a
    scratch directory (never the production archive).

Differences whose source updated_date is at or after the store's own sync
watermark are reported separately: the regular sync has not run over them yet
(in production the sweep runs minutes after the sync, so this set is tiny).

Usage:
  RAW_ARCHIVE_DIR=/tmp/x python scripts/revel_completeness_trial.py \
      --days 7 --establishments 6,7,14,15,20,25,26,32,36,40,48,54 --out trial.json
"""
import argparse
import json
import os
import resource
import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
os.chdir(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(".env")
if not os.environ.get("RAW_ARCHIVE_DIR") or os.environ["RAW_ARCHIVE_DIR"].startswith("/var/lib/laynes"):
    sys.exit("set RAW_ARCHIVE_DIR to a scratch directory (never the production raw archive)")

import pipeline as P  # noqa: E402
import revel_completeness as C  # noqa: E402
import sync_updated as S  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402


class CountingContext:
    """Wraps a Playwright APIRequestContext: counts GETs, refuses everything else."""

    def __init__(self, api):
        self._api, self.gets = api, 0
        self.request = self

    def get(self, url, params=None):
        self.gets += 1
        return self._api.get(url, params=params)

    def new_page(self):              # reauthenticate() would log in and SAVE the session
        raise RuntimeError("session expired: the read-only trial never logs in")


def rss_mb():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--establishments", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    ests = [int(x) for x in args.establishments.split(",")]

    conn = P.db_connect()
    conn.set_session(readonly=True, autocommit=False)
    run_id = "trial_" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    report = {"run_id": run_id, "days": args.days, "stores": {}, "started_utc": None}
    t_all = time.monotonic()
    report["started_utc"] = datetime.now(timezone.utc).isoformat()
    with sync_playwright() as p:
        api = p.request.new_context(storage_state=P.STATE_FILE)
        ctx = CountingContext(api)
        for est in ests:
            t0, g0 = time.monotonic(), ctx.gets
            start, end = C.sweep_window(datetime.now(timezone.utc), args.days)
            lo_s, hi_s = S.format_revel_dt(start), S.format_revel_dt(end)
            common = dict(run_id=run_id, establishment_id=est, date_window=(lo_s, hi_s),
                          archive_date=datetime.now(timezone.utc).date(), window_key="completeness")
            params = {"establishment": est, "created_date__gte": lo_s, "created_date__lt": hi_s,
                      "order_by": "id"}
            r = {"window": [lo_s, hi_s]}
            try:
                so, om = C.fetch_complete(P.fetch_all_pages, ctx, "Order", params, "orders", "orders", common)
                sp, pm = C.fetch_complete(P.fetch_all_pages, ctx, "Payment", params, "payments", "payments", common)
            except Exception as exc:
                r.update(status="SOURCE_INCOMPLETE", error=str(exc), api_requests=ctx.gets - g0)
                report["stores"][est] = r
                print(est, r, flush=True)
                continue
            lo = C._rows(conn, C._LOCAL_ORDERS_SQL.format(table="orders_v2"), (est, start, end))
            lp = C._rows(conn, C._LOCAL_PAYMENTS_SQL.format(table="payments_v2"), (est, start, end))
            wm = C._rows(conn, "SELECT resource, window_end FROM sync_state WHERE establishment_id = %s "
                               "AND resource IN ('orders_v2', 'payments_v2')", (est,))
            conn.rollback()
            d_o, d_p = C.diff_orders(so, lo), C.diff_payments(sp, lp)
            src_ids = {o["id"] for o in so}
            linked_ids = sorted({oid for x, _ in d_p if (oid := P.extract_id(x.get("order"))) and oid not in src_ids})
            linked = C.fetch_orders_by_id(ctx, est, linked_ids, run_id) if linked_ids else {}
            ll = C._rows(conn, C._LOCAL_ORDERS_BY_ID_SQL.format(table="orders_v2"), (list(linked),)) if linked else {}
            conn.rollback()
            d_l = C.diff_orders(list(linked.values()), ll)
            wmo = (wm.get("orders_v2") or {}).get("window_end")
            wmp = (wm.get("payments_v2") or {}).get("window_end")

            def split(diffs, mark):
                genuine, pending = [], []
                for rec, why in diffs:
                    u = P.parse_dt(rec.get("updated_date"))
                    (pending if mark and u and u >= mark else genuine).append(
                        {"id": rec["id"], "why": why, "created": rec.get("created_date"),
                         "updated": rec.get("updated_date"),
                         "order": P.extract_id(rec.get("order")) if "order" in rec else None,
                         "amount": rec.get("amount"), "final_total": rec.get("final_total")})
                return genuine, pending

            go, po = split(d_o + d_l, wmo)
            gp, pp = split(d_p, wmp)
            # Business dates the sweep would assign to the genuine (pre-watermark) repairs.
            g_ids_o, g_ids_p = {x["id"] for x in go}, {x["id"] for x in gp}
            fdates, rdates = C.classify_dates([o for o, _ in d_o + d_l if o["id"] in g_ids_o],
                                              [x for x, _ in d_p if x["id"] in g_ids_p],
                                              {**lo, **ll, **{o["id"]: o for o in so}, **linked})
            unresolved = sorted(x["id"] for x, _ in d_p
                                if P.extract_id(x.get("order")) not in src_ids | set(linked))
            r.update(status="OK", source_orders=len(so), local_orders=len(lo), source_payments=len(sp),
                     local_payments=len(lp), pages={"orders": om["pages"], "payments": pm["pages"]},
                     total_count={"orders": om["total_count"], "payments": pm["total_count"]},
                     linked_orders_fetched=len(linked),
                     would_repair={"orders": go, "payments": gp},
                     would_queue_feature_dates=sorted(map(str, fdates)),
                     reconciliation_dates=sorted(map(str, rdates)),
                     post_watermark={"orders": len(po), "payments": len(pp)},
                     unresolved_payments=unresolved,
                     local_only={"orders": sorted(set(lo) - src_ids)[:50],
                                 "payments": sorted(set(lp) - {x["id"] for x in sp})[:50]},
                     api_requests=ctx.gets - g0, seconds=round(time.monotonic() - t0, 1),
                     peak_rss_mb=round(rss_mb(), 1))
            report["stores"][est] = r
            print(est, {k: r[k] for k in ("source_orders", "source_payments", "api_requests", "seconds")},
                  "repair:", len(go), len(gp), "post-wm:", len(po), len(pp), "unresolved:", len(unresolved),
                  flush=True)
        api.dispose()
    report.update(total_api_requests=ctx.gets, total_seconds=round(time.monotonic() - t_all, 1),
                  peak_rss_mb=round(rss_mb(), 1), finished_utc=datetime.now(timezone.utc).isoformat())
    conn.close()
    with open(args.out, "w") as f:
        json.dump(report, f, indent=1, default=str)
    print("TOTAL requests", ctx.gets, "seconds", report["total_seconds"], "peak RSS MB", report["peak_rss_mb"])


if __name__ == "__main__":
    main()
