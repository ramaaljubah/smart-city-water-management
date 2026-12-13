"""Capture UI screenshots (requires: pip install playwright && playwright install chromium).
Usage: python scripts/screenshots.py http://localhost:8005 evidence/screenshots"""
import sys, time, json, urllib.request
from playwright.sync_api import sync_playwright

base, out = sys.argv[1], sys.argv[2]

def post(path, data=None):
    req = urllib.request.Request(base + path, data=json.dumps(data or {}).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(req).read())

# Prepare a live-looking state: full R03 run, then an open leak + a quality alert
post("/api/scenarios/SCN-water-road-01/run")
post("/api/mock/e1/supply-status", {"available_kw": 15})
for p in (185, 180):
    post("/api/sensors/pressure-flow", {"asset_id": "PIPE-DEMO-04", "pressure_kpa": p, "flow_lps": 19})
post("/api/sensors/quality", {"asset_id": "PIPE-DEMO-03", "values": {"turbidity_ntu": 8}})
post("/api/mock/c3/hydrant-assess", {"lat": 31.53, "lon": 35.10, "radius_m": 200})
post("/api/mock/b2/report-review", {"report_id": "REPORT-DEMO-01", "zone_id": "ZONE-DEMO-01", "source_ref": "FIX-WATER-01"})
post("/api/citizen/reports", {"category": "low_pressure", "zone_id": "ZONE-DEMO-04", "asset_id": "PIPE-DEMO-04",
                              "description": "very weak flow from taps"})
post("/api/w3/consumption-summary", {"zone_id": "ZONE-DEMO-02"})

with sync_playwright() as p:
    b = p.chromium.launch()
    pg = b.new_page(viewport={"width": 1440, "height": 1000}, device_scale_factor=1)
    pg.goto(base + "/")
    pg.wait_for_timeout(1200)
    for tab in ["dashboard", "map", "agents", "integrations", "citizen", "simulation", "log"]:
        pg.click(f'.tabs button[data-tab="{tab}"]')
        if tab == "map":
            pg.wait_for_timeout(500)
            pg.click('#map [data-k="incident"]', force=True)
        if tab == "simulation":
            pg.click('button[data-scn="SCN-irrigation"][data-v="positive"]')
        pg.wait_for_timeout(1200)
        pg.screenshot(path=f"{out}/{tab}.png", full_page=True)
        print("saved", tab)
    pg.set_viewport_size({"width": 390, "height": 844})
    pg.click("#openMenu")
    pg.click('.tabs button[data-tab="dashboard"]')
    pg.wait_for_timeout(800)
    pg.screenshot(path=f"{out}/mobile_dashboard.png", full_page=False)
    b.close()
