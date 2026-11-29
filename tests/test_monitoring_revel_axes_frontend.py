#!/usr/bin/env python3
"""PR #52 Revel axes in the real dashboard (built frontend, Chromium, mocked API).

Run:  venv/bin/python tests/test_monitoring_revel_axes_frontend.py   (exit 0 = pass)
Needs frontend/node_modules and Playwright's Chromium (already used by
tests/test_monitoring_dashboard_frontend.py). Screenshots go to $DASHBOARD_SHOTS.

The fixture mirrors production on 2026-11-29 after the first completeness pilot
(real store ids, synthetic incident ids, no business figures):
  * 12/12 Revel stores sync-healthy; completeness VERIFIED except
    Rosenberg (REPAIRED — VERIFIED), Shepherd (PARTIAL), Cypress (no sweep);
  * Beaumont: SYNC FAILED (last attempt failed), no financial incident;
  * the 15 open Revel/HME incidents of that day.
Covers brief cases 1, 3, 4, 6, 8, 10, 11, 13, 15, 17 in the UI.
"""
import asyncio
import copy
import json
import os
import subprocess
import sys
import tempfile
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
os.chdir(ROOT)
from playwright.async_api import async_playwright  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok)))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail and not ok else ""))


DIST = tempfile.mkdtemp(prefix="laynes-axes-")
b = subprocess.run(["npx", "--no-install", "vite", "build", "--outDir", DIST, "--emptyOutDir"],
                   cwd=os.path.join(ROOT, "frontend"), capture_output=True, text=True)
if b.returncode != 0:
    print("frontend build failed:\n" + (b.stderr or b.stdout)[-2000:])
    sys.exit(1)


class Static(SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if not os.path.isfile(os.path.join(DIST, self.path.split("?")[0].lstrip("/"))):
            self.path = "/index.html"
        return super().do_GET()


httpd = ThreadingHTTPServer(("127.0.0.1", 0), partial(Static, directory=DIST))
threading.Thread(target=httpd.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{httpd.server_address[1]}"
SHOTS = os.environ.get("DASHBOARD_SHOTS")

STORES = {6: "LCF Katy", 7: "LCF Ella", 14: "LCF Beaumont", 15: "LCF Shepherd", 20: "LCF Pasadena",
          25: "LCF Mission Bend", 26: "LCF Nederland", 32: "LCF Airtex", 36: "LCF Missouri City",
          40: "LCF Rosenberg", 48: "LCF Downtown Houston", 54: "LCF Cypress"}
HME_MAPPED = [s for s in STORES if s != 48]
NOW = "2026-11-29T18:30:00+00:00"
SWEPT = "2026-11-29T17:53:14+00:00"


def inc(iid, source, check_name, store, date, sev, cat, title, diff=None):
    return {"id": iid, "dedup_key": f"{source}:{check_name}:{store}:{date}", "source": source,
            "check_name": check_name, "store_id": store, "store_name": STORES.get(store), "business_date": date,
            "qualifier": None, "severity": sev, "status": "OPEN", "title": title, "category": cat,
            "expected": "within tolerance", "actual": "outside tolerance", "difference": diff,
            "evidence": {"note": "synthetic"}, "actions": ["Check the source."], "fingerprint": "f",
            "first_detected_at": "2026-11-27T16:02:01+00:00", "last_checked_at": NOW,
            "last_changed_at": "2026-11-27T16:02:01+00:00", "check_count": 9, "acknowledged_at": None,
            "acknowledged_by": None, "ack_note": None, "resolved_at": None, "resolution": None, "notified": 0}


PT = "Sales reconciliation outside tolerance: payment timing, not data loss"
INCIDENTS = [
    inc("INC-HPAS", "hme", "store_day_trust", 20, "2026-11-26", "HIGH", "no_data", "HME store-day has no data"),
    inc("INC-HNED", "hme", "store_day_trust", 26, "2026-11-26", "HIGH", "no_data", "HME store-day has no data"),
    inc("INC-MC22", "revel", "sales_reconciliation", 36, "2026-11-22", "WARNING", "payment_timing", PT, "+5.42%"),
    inc("INC-KA23", "revel", "sales_reconciliation", 6, "2026-11-23", "WARNING", "payment_timing", PT, "-0.57%"),
    inc("INC-SH25", "revel", "sales_reconciliation", 15, "2026-11-25", "WARNING", "payment_timing", PT, "+3.79%"),
    inc("INC-MC25", "revel", "sales_reconciliation", 36, "2026-11-25", "WARNING", "payment_timing", PT, "+1.32%"),
    inc("INC-NE26", "revel", "sales_reconciliation", 26, "2026-11-26", "HIGH", "no_data", "No Revel orders or payments for the day"),
    inc("INC-DH26", "revel", "sales_reconciliation", 48, "2026-11-26", "HIGH", "no_data", "No Revel orders or payments for the day"),
    inc("INC-SH26", "revel", "sales_reconciliation", 15, "2026-11-26", "WARNING", "payment_timing", PT, "-1.97%"),
    inc("INC-PA27", "revel", "sales_reconciliation", 20, "2026-11-27", "WARNING", "payment_timing", PT, "+0.84%"),
    inc("INC-NE27", "revel", "sales_reconciliation", 26, "2026-11-27", "WARNING", "open_unpaid_tickets",
        "Sales reconciliation outside tolerance: open/unpaid tickets in Revel", "+0.51%"),
    inc("INC-MC27", "revel", "sales_reconciliation", 36, "2026-11-27", "WARNING", "payment_timing", PT, "-2.60%"),
    inc("INC-CY27", "revel", "sales_reconciliation", 54, "2026-11-27", "WARNING", "payment_timing", PT, "+0.80%"),
    inc("INC-PA28", "revel", "sales_reconciliation", 20, "2026-11-28", "WARNING", "payment_timing", PT, "-0.68%"),
    inc("INC-MC28", "revel", "sales_reconciliation", 36, "2026-11-28", "WARNING", "payment_timing", PT, "+2.30%"),
]
BUSINESS = ("no_data", "open_unpaid_tickets")
FIN_OF = {"payment_timing": "PAYMENT_TIMING_REVIEW", "open_unpaid_tickets": "OPEN_TICKET", "no_data": "NO_DATA"}
BEAUMONT_FAILED = [True]
FIN_RANK = ["RECONCILED", "UNKNOWN", "PENDING", "PAYMENT_TIMING_REVIEW", "OPEN_TICKET", "NO_DATA", "MISMATCH"]


def completeness(est):
    base = {"run_id": "20261129T174018Z", "window_start": "2026-11-22T06:00:00+00:00", "window_end": SWEPT,
            "started_at": SWEPT, "finished_at": SWEPT, "last_verified_at": SWEPT, "orders_repaired": 0,
            "payments_repaired": 0, "pending_repairs": 0, "reason": None, "raw_status": "VERIFIED",
            "older_unresolved": []}
    if est == 40:
        return {**base, "status": "REPAIRED_VERIFIED", "orders_repaired": 5, "payments_repaired": 1}
    if est == 15:
        return {**base, "status": "PARTIAL", "raw_status": "PARTIAL", "pending_repairs": 2,
                "reason_code": "REPAIR_NOT_VERIFIED",
                "reason": "Records were repaired but the repair is not fully verified yet (dependent items/history "
                          "or the Revel re-check are outstanding); the next scheduled sync retries automatically. "
                          "(2 repaired order(s) awaiting verification)",
                "last_verified_at": "2026-11-28T15:16:00+00:00"}
    if est == 54:
        return {"status": "NOT_VERIFIED", "reason": "No completeness sweep recorded."}
    return {**base, "status": "VERIFIED"}


def axes(incs):
    stores = {}
    for est in STORES:
        mine = [i for i in incs if i["source"] == "revel" and i["store_id"] == est]
        fin = [i for i in mine if i["category"] not in BUSINESS]
        bus = [i for i in mine if i["category"] in BUSINESS]
        fstat = max([FIN_OF.get(i["category"], "MISMATCH") for i in mine] or ["RECONCILED"], key=FIN_RANK.index)
        failed = est == 14 and BEAUMONT_FAILED[0]
        stores[str(est)] = {
            "technical": "FAILED" if failed else "HEALTHY", "connectivity": "FAILED" if failed else "HEALTHY",
            "freshness": "FRESH",
            "technical_detail": {"reason": "last sync attempt failed for orders_v2, payments_v2" if failed else None,
                                 "last_success_at": "2026-11-29T17:51:06+00:00",
                                 "last_attempt_at": "2026-11-29T17:51:06+00:00", "window_end": "2026-11-29T17:49:00+00:00"},
            "completeness": completeness(est), "financial": fstat,
            "financial_dates": sorted({i["business_date"] for i in mine}),
            "exceptions": {"financial": len(fin), "business": len(bus), "total": len(mine),
                           "worst_severity": max((i["severity"] for i in mine), key=["WARNING", "HIGH"].index, default=None),
                           "incident_ids": [i["id"] for i in mine]},
            "other_incident_ids": []}
    v = sum(1 for s in stores.values() if s["completeness"]["status"] in ("VERIFIED", "REPAIRED_VERIFIED"))
    summary = {"stores": 12, "sync_healthy": 11, "sync_failed": 1, "sync_unknown": 0, "completeness_verified": v,
               "completeness_attention": 1, "completeness_not_verified": 1, "completeness_as_of": SWEPT,
               "completeness_available": True,
               "financial_exceptions": sum(1 for i in incs if i["source"] == "revel" and i["category"] not in BUSINESS),
               "financial_network_level": 0,
               "business_exceptions": sum(1 for i in incs if i["category"] in BUSINESS),
               "business_by_source": {"revel": sum(1 for i in incs if i["source"] == "revel" and i["category"] in BUSINESS),
                                      "hme": sum(1 for i in incs if i["source"] == "hme" and i["category"] in BUSINESS)}}
    return {"stores": stores, "summary": summary}


def overview(with_axes=True):
    incs = copy.deepcopy(INCIDENTS)
    cell = lambda st, d, sev="WARNING": {"business_date": d, "state": st, "severity": sev, "title": "",  # noqa: E731
                                         "difference": None, "check": "x"}
    stores = []
    for sid, name in STORES.items():
        srcs = {"revel": cell("OK", "2026-11-28"), "r365": cell("OK", "2026-11-26")}
        if sid in HME_MAPPED:
            srcs["hme"] = cell("OK", "2026-11-28")
        stores.append({"store_id": sid, "store_name": name, "sources": srcs})
    srcs = []
    for src, label in [("revel", "Revel POS"), ("hme", "HME drive-thru"), ("r365", "R365 operations"),
                       ("r365_financial", "R365 financials"), ("ai_chat", "AI Chat"), ("mcp", "MCP server"),
                       ("infrastructure", "Infrastructure"), ("monitor", "Data monitor")]:
        mine = [i for i in incs if i["source"] == src]
        worst = "HIGH" if any(i["severity"] == "HIGH" for i in mine) else ("WARNING" if mine else None)
        data = "FAILED" if worst == "HIGH" else "DEGRADED" if worst else "HEALTHY"
        srcs.append({"source": src, "label": label, "data_state": data, "monitoring_state": "HEALTHY", "state": data,
                     "worst_open_severity": worst, "open_incidents": len(mine), "counts": {"OK": 10},
                     "last_success_at": "2026-11-29T18:02:02+00:00", "detail": None,
                     "last_successful_check_at": NOW, "oldest_successful_check_at": None,
                     "last_attempted_check_at": NOW, "checks": []})
    tier = {"state": "HEALTHY", "disabled": False, "max_minutes": 45, "last_success_at": NOW, "last_attempt_at": NOW,
            "last_attempt_status": "SUCCESS", "last_attempt_error": None, "last_run_id": 7}
    counts = {}
    for i in incs:
        counts[i["severity"]] = counts.get(i["severity"], 0) + 1
    ov = {"generated_at": NOW, "sources": srcs, "stores": stores, "open_incidents": incs, "open_counts": counts,
          "reconciliation_differences": [], "last_runs": {}, "checks": [],
          "monitor": {"state": "HEALTHY", "tiers": {"health": tier, "data": tier},
                      "notifications": {"state": "HEALTHY", "QUEUED": 0, "RETRYING": 0, "SENT": 0, "DRY_RUN": 4,
                                        "FAILED": 0, "failed_24h": 0, "oldest_undelivered_at": None}},
          "states": ["HEALTHY", "PENDING", "DEGRADED", "UNKNOWN", "STALE", "FAILED"], "freshness": [],
          "coverage": {k: {"basis": "mapping", "as_of": NOW, "store_ids": ids,
                           "stores": [{"id": i, "name": STORES[i]} for i in ids]}
                       for k, ids in (("revel", list(STORES)), ("hme", HME_MAPPED), ("r365", list(STORES)))}}
    if with_axes:
        ov["revel_axes"] = axes(incs)
    return ov


class Api:
    def __init__(self, ov):
        self.ov = ov

    async def handle(self, route):
        req = route.request
        p = req.url.split("/api", 1)[1].split("?")[0]

        def ok(body, status=200):
            return route.fulfill(status=status, content_type="application/json", body=json.dumps(body))
        if p == "/auth/me":
            return await ok({"id": 1, "email": "admin@example.com", "full_name": "Admin", "role": "super_admin",
                             "is_admin": True})
        if p == "/models":
            return await ok({"models": ["m1"], "default": "m1"})
        if p == "/conversations":
            return await ok([])
        if p == "/admin/monitoring/overview":
            return await ok(self.ov)
        if p == "/admin/monitoring/incidents":
            return await ok([])
        if p.startswith("/admin/monitoring/incidents/"):
            iid = p.split("/")[4]
            i = next((x for x in self.ov["open_incidents"] if x["id"] == iid), None)
            return await ok({"incident": i, "events": [{"id": 1, "at": i["first_detected_at"], "event": "OPENED",
                                                       "actor": "monitor", "detail": {}}]})
        if p == "/admin/monitoring/notifications":
            return await ok([])
        return await ok({"detail": "unmocked " + p}, 404)


VIEWPORTS = {"desktop": {"viewport": {"width": 1440, "height": 900}},
             "tablet": {"viewport": {"width": 820, "height": 1180}, "has_touch": True},
             "mobile": {"viewport": {"width": 390, "height": 844}, "is_mobile": True, "has_touch": True}}


async def main():
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()

        async def open_dash(ov, vp="desktop"):
            ctx = await browser.new_context(**VIEWPORTS[vp])
            await ctx.route("**/api/**", Api(ov).handle)
            p = await ctx.new_page()
            await p.goto(BASE + "/")
            await p.get_by_label("Account menu").click()
            await p.get_by_role("menuitem", name="Data monitoring").or_(p.get_by_text("Data monitoring")).first.click()
            await p.wait_for_selector("[data-testid=store-matrix]")
            return ctx, p

        txt = lambda p, sel: p.locator(sel).first.inner_text()  # noqa: E731
        cellsel = lambda est: f'[data-cell="{est}:revel"]'  # noqa: E731

        print("1. Revel overview counts (from revel_axes, not hardcoded)")
        ctx, p = await open_dash(overview())
        check("Revel sync 11/12 healthy", "11/12" in await txt(p, "[data-testid=revel-sync-tile]"))
        comp = await txt(p, "[data-testid=revel-completeness-tile]")
        check("Completeness 10/12 verified, '1 needs attention' badge, 1 not verified, with the sweep time",
              "10/12" in comp and "1 needs attention" in comp and "1 not verified" in comp and "as of" in comp, comp)
        check("Data freshness chip for Revel follows technical sync (Beaumont SYNC FAILED -> FAILED), not reconciliation",
              (await p.locator("[data-testid=freshness-chips] li").first.locator("[data-badge]").get_attribute("data-badge")) == "FAILED")
        check("Financial exceptions 10 open", "10" in await txt(p, "[data-testid=revel-financial-tile]"))
        bus = await txt(p, "[data-testid=revel-business-tile]")
        check("Business exceptions 5 (3 Revel + 2 HME no-data)", [x for x in bus.split("\n") if x.strip()][1] == "5" and "2 HME" in bus, bus)

        print("2. store cells keep the dimensions apart")
        attr = lambda est, a: p.locator(cellsel(est)).get_attribute(a)  # noqa: E731
        check("Ella: SYNC HEALTHY · VERIFIED · no issue count (everything healthy)",
              await attr(7, "data-tech") == "HEALTHY" and await attr(7, "data-completeness") == "VERIFIED"
              and await p.locator("[data-testid=revel-issues-7]").count() == 0)
        ned = await txt(p, cellsel(26))
        check("Nederland: SYNC HEALTHY, completeness VERIFIED, 2 open issues (1)", "SYNC HEALTHY" in ned
              and "VERIFIED" in ned and "2 open issues" in ned, ned)
        mc = await txt(p, cellsel(36))
        check("Missouri City: healthy sync with 4 open financial issues still prominent (1, 10)",
              "SYNC HEALTHY" in mc and "4 open issues" in mc, mc)
        check("Downtown Houston: no-data incident stays visible (1 open issue, HIGH colour)",
              "1 open issue" in await txt(p, cellsel(48)) and
              "text-red-700" in (await p.locator("[data-testid=revel-issues-48]").get_attribute("class")))
        check("Shepherd: PARTIAL completeness, never green (4)",
              await attr(15, "data-completeness") == "PARTIAL"
              and await p.locator(f"{cellsel(15)} [data-testid=revel-completeness]").get_attribute("data-tone") != "good")
        check("Cypress: NOT VERIFIED (no sweep record), neutral not green (6)",
              "NOT VERIFIED" in await txt(p, cellsel(54))
              and await p.locator(f"{cellsel(54)} [data-testid=revel-completeness]").get_attribute("data-tone") == "neutral")
        check("Rosenberg: REPAIRED — VERIFIED (8)", "REPAIRED — VERIFIED" in await txt(p, cellsel(40)))
        check("Beaumont: SYNC FAILED with no financial incident (2)",
              await attr(14, "data-tech") == "FAILED" and await p.locator("[data-testid=revel-issues-14]").count() == 0)
        check("HME healthy while Revel is financially degraded: HME/R365 cells keep the legacy logic (13)",
              await p.locator('[data-cell="36:hme"]').get_attribute("data-state") == "HEALTHY"
              and await p.locator('[data-cell="36:r365"]').get_attribute("data-state") == "HEALTHY"
              and await p.locator('[data-cell="36:hme"] [data-badge]').count() == 1)
        check("Pasadena: HME cell still shows its own Thanksgiving no-data (11)",
              await p.locator('[data-cell="20:hme"]').get_attribute("data-state") == "FAILED")

        print("3. drill-down")
        await p.locator("[data-testid=revel-toggle-15]").click()
        d = await txt(p, "[data-testid=revel-detail-15]")
        check("Shepherd detail: last successful + last attempted sync, sweep window, run id, last verified",
              all(k in d for k in ("Last successful", "Last attempted", "Window", "20261129T174018Z", "Last verified")), d[:400])
        check("Shepherd detail: repaired counts, pending repairs 2, reason shown",
              "0 orders · 0 payments" in d and "Pending repairs\n2" in d and "not fully verified" in d
              and "2 repaired order(s) awaiting verification" in d, d[:500])
        check("Shepherd detail: financial status and both payment-timing incidents with severity",
              "PAYMENT TIMING REVIEW" in d and await p.locator("[data-testid=revel-incidents-15] [data-incident]").count() == 2)
        check("toggle reports aria-expanded", await p.locator("[data-testid=revel-toggle-15]").get_attribute("aria-expanded") == "true")
        await p.locator("[data-testid=revel-incidents-15] [data-incident]").first.click()
        await p.wait_for_selector("[data-testid=incident-detail]")
        check("clicking an incident in the drill-down opens its detail (original id and severity)",
              "INC-SH" in await txt(p, "[data-testid=incident-detail]"))
        await p.locator("[data-testid=revel-toggle-40]").click()
        check("Rosenberg detail: 5 orders · 1 payments repaired", "5 orders · 1 payment" in
              await txt(p, "[data-testid=revel-detail-40]"))

        print("4. click-to-filter preserved (15)")
        await p.locator("[data-testid=revel-issues-36]").click()
        lc = await txt(p, "[data-testid=list-count]")
        check("'4 open issues' filters the incident list to Missouri City's 4 records", "4 matching incident records" in lc, lc)
        check("store filter selected", await p.get_by_label("Filter by store").input_value() == "36")
        await ctx.close()

        print("5. responsive layouts and legibility (17)")
        for vp in ("desktop", "tablet", "mobile"):
            ctx, p = await open_dash(overview(), vp)
            m = await p.evaluate("""() => {
                const doc = document.documentElement;
                const badges = [...document.querySelectorAll('[data-cell$=":revel"] [data-tone]')];
                const clipped = badges.filter(b => b.scrollWidth > b.clientWidth + 1).length;
                let overlap = 0;
                for (const c of document.querySelectorAll('[data-cell$=":revel"]')) {
                  const bs = [...c.querySelectorAll('[data-tone], [data-testid^=revel-issues]')].map(e => e.getBoundingClientRect());
                  for (let i = 0; i < bs.length; i++) for (let j = i + 1; j < bs.length; j++) {
                    const a = bs[i], b = bs[j];
                    if (a.left < b.right - 1 && b.left < a.right - 1 && a.top < b.bottom - 1 && b.top < a.bottom - 1) overlap++;
                  }
                }
                const rows = [...document.querySelectorAll('[data-testid=store-matrix] tbody tr[data-store]')].map(r => r.getBoundingClientRect().height);
                const lum = (rgb) => { const v = rgb.match(/\\d+(\\.\\d+)?/g).slice(0, 3).map(Number).map(c => { c /= 255; return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4 });
                  return 0.2126 * v[0] + 0.7152 * v[1] + 0.0722 * v[2] };
                const ratios = badges.map(b => { const s = getComputedStyle(b); const L1 = lum(s.color), L2 = lum(s.backgroundColor);
                  return (Math.max(L1, L2) + 0.05) / (Math.min(L1, L2) + 0.05) });
                return {pageOverflow: doc.scrollWidth - doc.clientWidth, clipped, overlap, maxRow: Math.max(...rows),
                        minContrast: Math.min(...ratios), badges: badges.length};
            }""")
            check(f"{vp}: no horizontal page overflow (table scrolls in its own container)", m["pageOverflow"] <= 0, m)
            check(f"{vp}: no clipped or overlapping Revel badges ({m['badges']} badges)",
                  m["clipped"] == 0 and m["overlap"] == 0 and m["badges"] >= 24, m)
            check(f"{vp}: compact rows (tallest store row {m['maxRow']:.0f}px <= 72px)", m["maxRow"] <= 72, m)
            check(f"{vp}: badge text contrast >= 4.5:1 (min {m['minContrast']:.2f})", m["minContrast"] >= 4.5, m)
            if SHOTS:
                os.makedirs(SHOTS, exist_ok=True)
                await p.locator("[data-testid=revel-overview]").scroll_into_view_if_needed()
                await p.screenshot(path=os.path.join(SHOTS, f"after-{vp}-store-health.png"), full_page=False)
                if vp == "desktop":
                    for est, name in ((36, "financial"), (15, "partial"), (54, "no-evidence"), (7, "healthy")):
                        await p.locator(f"[data-testid=revel-toggle-{est}]").click()
                        row_ = p.locator(f'[data-store="{est}"]')
                        det_ = p.locator(f'[data-revel-detail="{est}"]')
                        await det_.scroll_into_view_if_needed()
                        box1, box2 = await row_.bounding_box(), await det_.bounding_box()
                        await p.screenshot(path=os.path.join(SHOTS, f"after-desktop-detail-{name}.png"),
                                           clip={"x": box1["x"], "y": box1["y"], "width": box1["width"],
                                                 "height": box2["y"] + box2["height"] - box1["y"]})
                        await p.locator(f"[data-testid=revel-toggle-{est}]").click()
                    await p.locator("[data-testid=store-matrix]").screenshot(path=os.path.join(SHOTS, "after-desktop-matrix.png"))
                if vp == "mobile":
                    await p.locator("[data-testid=revel-toggle-26]").click()
                    await p.locator("[data-revel-detail=\"26\"]").scroll_into_view_if_needed()
                    await p.screenshot(path=os.path.join(SHOTS, "after-mobile-detail.png"))
            await ctx.close()

        print("5b. healthy sync with open HIGH financial/business incidents")
        BEAUMONT_FAILED[0] = False
        ov_ok = overview()
        ov_ok["revel_axes"]["summary"].update(sync_healthy=12, sync_failed=0)
        ctx, p = await open_dash(ov_ok)
        chip = await p.locator("[data-testid=freshness-chips] li").first.locator("[data-badge]").get_attribute("data-badge")
        check("Revel freshness chip HEALTHY while HIGH no-data incidents stay open (and Overall still flags them)",
              chip == "HEALTHY" and await p.locator("[data-testid=data-health] [data-badge]").get_attribute("data-badge") == "FAILED",
              chip)
        check("Revel sync tile 12/12 healthy", "12/12" in await txt(p, "[data-testid=revel-sync-tile]"))
        check("HIGH issues shown as a red pill next to a healthy badge (Nederland)",
              "bg-red-50" in (await p.locator("[data-testid=revel-issues-26]").get_attribute("class")))
        if SHOTS:
            await p.screenshot(path=os.path.join(SHOTS, "after-desktop-top.png"))
            await p.locator("[data-testid=revel-overview]").scroll_into_view_if_needed()
            await p.screenshot(path=os.path.join(SHOTS, "after-desktop-overview-and-matrix.png"))
        await ctx.close()
        BEAUMONT_FAILED[0] = True

        print("6. older server without revel_axes: legacy cells unchanged")
        ctx, p = await open_dash(overview(with_axes=False))
        check("no Revel overview strip", await p.locator("[data-testid=revel-overview]").count() == 0)
        check("legacy badge rendered in the Revel cell", await p.locator(f"{cellsel(7)} [data-badge]").count() == 1)
        if SHOTS:
            await p.locator("[data-testid=store-matrix]").scroll_into_view_if_needed()
            await p.locator("[data-testid=store-matrix]").screenshot(path=os.path.join(SHOTS, "before-desktop-matrix.png"))
        await ctx.close()
        await browser.close()


asyncio.run(main())
httpd.shutdown()
passed = sum(1 for _, ok in results if ok)
print(f"\n{passed}/{len(results)} passed")
sys.exit(0 if passed == len(results) else 1)
