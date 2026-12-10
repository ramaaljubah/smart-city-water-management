"""Synthetic water network state (seeded from fixtures/water_fixtures.json)."""
from __future__ import annotations

import json
import math
from datetime import timedelta
from pathlib import Path

from .clock import clock, parse_time
from .config import ROOT, settings
from .db import Database

FIXTURE_PATH = ROOT / "fixtures" / "water_fixtures.json"


def load_fixtures() -> dict:
    return json.loads(Path(FIXTURE_PATH).read_text(encoding="utf-8"))


def haversine_m(a: dict, b: dict) -> float:
    r = 6371000.0
    p1, p2 = math.radians(a["lat"]), math.radians(b["lat"])
    dp = p2 - p1
    dl = math.radians(b["lon"] - a["lon"])
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


class World:
    def __init__(self, db: Database) -> None:
        self.db = db
        self.fx = load_fixtures()

    # ---- seeding ---------------------------------------------------------------------
    def seed(self) -> None:
        fx = self.fx = load_fixtures()
        now = clock.now()
        valid = now + timedelta(seconds=settings.freshness_seconds)
        for z in fx["zones"]:
            self.db.insert("zones", {
                "zone_id": z["zone_id"], "name": z["name"], "polygon": z["polygon"], "center": z["center"],
                "available_m3": z["irrigation_m3"], "quality_state": "safe", "service_state": "normal",
                "restoration_eta": None, "availability_observed_at": clock.iso(now),
                "availability_valid_until": clock.iso(valid)}, replace=True)
        for s in fx["road_segments"]:
            self.db.insert("road_segments", {"segment_id": s["segment_id"], "geometry": s["geometry"], "state": "open",
                                             "road_state_version": 1, "approval_ref": None,
                                             "effective_from": None, "effective_until": None}, replace=True)
        for p in fx["pipes"]:
            self.db.insert("pipes", {**{k: p[k] for k in ("asset_id", "zone_id", "geometry", "segment_id", "baseline_kpa",
                                                         "baseline_lps", "diameter_mm")}, "status": "normal"}, replace=True)
            self.add_reading("pressure_flow", p["asset_id"], p["zone_id"],
                             {"pressure_kpa": p["baseline_kpa"], "flow_lps": p["baseline_lps"]}, now)
        for t in fx["tanks"]:
            self.db.insert("tanks", t, replace=True)
            self.add_reading("tank", t["tank_id"], t["zone_id"], {"level_m3": t["level_m3"]}, now,
                             source_ref=fx["source_refs"]["tanks"])
        for h in fx["hydrants"]:
            self.db.insert("hydrants", {"hydrant_id": h["hydrant_id"], "zone_id": h["zone_id"], "location": h["location"],
                                        "dedicated": 1, "status": "in_service"}, replace=True)
            self.add_reading("hydrant", h["hydrant_id"], h["zone_id"], {"pressure_kpa": h["pressure_kpa"]}, now,
                             source_ref=fx["source_refs"]["hydrants"])
        for p in fx["pumps"]:
            self.db.insert("pumps", p, replace=True)
        for q in fx["quality_sensors"]:
            self.add_reading("quality", q["asset_id"], q["zone_id"], dict(fx["quality_baseline"]), now)
        # last 3 hourly consumption windows per zone (observed aggregate meter data)
        end = now.replace(minute=0, second=0)
        for zone_id, rate in fx["consumption_m3_per_hour"].items():
            for i in range(3, 0, -1):
                ws, we = end - timedelta(hours=i), end - timedelta(hours=i - 1)
                self.db.insert("consumption", {"zone_id": zone_id, "volume_m3": round(rate * (1 + 0.04 * i), 1),
                                               "window_start": clock.iso(ws), "window_end": clock.iso(we),
                                               "source_ref": fx["source_refs"]["consumption"], "data_kind": "observed"})

    # ---- readings --------------------------------------------------------------------
    def add_reading(self, kind: str, asset_id: str, zone_id: str, values: dict, observed_at=None,
                    valid_seconds: int | None = None, source_ref: str | None = None) -> dict:
        observed_at = observed_at or clock.now()
        valid_until = observed_at + timedelta(seconds=valid_seconds if valid_seconds is not None else settings.freshness_seconds)
        row = {"kind": kind, "asset_id": asset_id, "zone_id": zone_id, "values_json": values,
               "observed_at": clock.iso(observed_at), "valid_until": clock.iso(valid_until),
               "source_ref": source_ref or self.fx["source_refs"]["water_sensors"]}
        row["id"] = self.db.insert("readings", row)
        return row

    def latest_reading(self, kind: str, asset_id: str) -> dict | None:
        return self.db.one("SELECT * FROM readings WHERE kind=? AND asset_id=? ORDER BY id DESC LIMIT 1", (kind, asset_id))

    def recent_readings(self, kind: str, asset_id: str, n: int) -> list[dict]:
        return self.db.all("SELECT * FROM readings WHERE kind=? AND asset_id=? ORDER BY id DESC LIMIT ?", (kind, asset_id, n))

    @staticmethod
    def is_fresh(reading: dict | None) -> bool:
        if not reading:
            return False
        now = clock.now()
        obs, vu = parse_time(reading["observed_at"]), parse_time(reading["valid_until"])
        return obs <= now + timedelta(seconds=5) and vu > now and (now - obs).total_seconds() <= settings.freshness_seconds

    # ---- lookups ---------------------------------------------------------------------
    def zone(self, zone_id: str) -> dict | None:
        return self.db.one("SELECT * FROM zones WHERE zone_id=?", (zone_id,))

    def zones(self) -> list[dict]:
        return self.db.all("SELECT * FROM zones ORDER BY zone_id")

    def pipe(self, asset_id: str) -> dict | None:
        return self.db.one("SELECT * FROM pipes WHERE asset_id=?", (asset_id,))

    def pipes(self) -> list[dict]:
        return self.db.all("SELECT * FROM pipes ORDER BY asset_id")

    def hydrants(self) -> list[dict]:
        return self.db.all("SELECT * FROM hydrants ORDER BY hydrant_id")

    def tanks(self) -> list[dict]:
        return self.db.all("SELECT * FROM tanks ORDER BY tank_id")

    def pump(self, asset_id: str) -> dict | None:
        return self.db.one("SELECT * FROM pumps WHERE asset_id=?", (asset_id,))

    def segment(self, segment_id: str) -> dict | None:
        return self.db.one("SELECT * FROM road_segments WHERE segment_id=?", (segment_id,))

    def update_zone(self, zone_id: str, **changes) -> None:
        self.db.update("zones", "zone_id", zone_id, changes)

    def known_source_refs(self) -> set[str]:
        return set(self.fx["source_refs"].values())

    # ---- incidents -------------------------------------------------------------------
    def new_incident(self, *, kind: str, asset_id: str | None, zone_id: str, severity: str, detected_by: str,
                     correlation_id: str, location: dict, detail: dict) -> dict:
        n = (self.db.scalar("SELECT COUNT(*) FROM incidents") or 0) + 1
        incident_id = f"INC-{clock.now():%Y%m%d}-W{n:03d}"
        row = {"incident_id": incident_id, "kind": kind, "asset_id": asset_id, "zone_id": zone_id,
               "severity": severity, "status": "verified", "location": location, "detected_by": detected_by,
               "correlation_id": correlation_id, "detail": detail, "created_at": clock.iso(), "updated_at": clock.iso()}
        self.db.insert("incidents", row)
        return row

    def open_incident(self, kind: str, asset_id: str | None = None, zone_id: str | None = None) -> dict | None:
        sql = "SELECT * FROM incidents WHERE kind=? AND status NOT IN ('resolved','closed')"
        params: list = [kind]
        if asset_id:
            sql += " AND asset_id=?"
            params.append(asset_id)
        if zone_id:
            sql += " AND zone_id=?"
            params.append(zone_id)
        return self.db.one(sql + " ORDER BY created_at DESC LIMIT 1", params)

    def set_incident_status(self, incident_id: str, status: str) -> None:
        self.db.update("incidents", "incident_id", incident_id, {"status": status, "updated_at": clock.iso()})

    def pipe_midpoint(self, asset_id: str) -> dict:
        coords = self.pipe(asset_id)["geometry"]["coordinates"]
        lon = sum(c[0] for c in coords) / len(coords)
        lat = sum(c[1] for c in coords) / len(coords)
        return {"lat": round(lat, 5), "lon": round(lon, 5)}
