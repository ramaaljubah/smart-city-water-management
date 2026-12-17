"""Synthetic water network state (seeded from fixtures/water_fixtures.json)."""
from __future__ import annotations

import json
import math
from datetime import timedelta
from pathlib import Path

from . import contracts as K
from .clock import clock, parse_time
from .config import ROOT, settings
from .db import Database

FIXTURE_PATH = ROOT / "fixtures" / "water_fixtures.json"
LOCAL_HYDRANT_SOURCE = "fixtures/water_fixtures.json"
QUALITY_RANGES = {"chlorine_mg_l": (0, 20), "turbidity_ntu": (0, 1000), "ph": (0, 14)}


def load_fixtures() -> dict:
    return json.loads(Path(FIXTURE_PATH).read_text(encoding="utf-8"))


def haversine_m(a: dict, b: dict) -> float:
    r = 6371000.0
    p1, p2 = math.radians(a["lat"]), math.radians(b["lat"])
    dp = p2 - p1
    dl = math.radians(b["lon"] - a["lon"])
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(min(h, 1.0)))


class World:
    def __init__(self, db: Database) -> None:
        self.db = db
        self.fx = load_fixtures()

    # ---- seeding ---------------------------------------------------------------------
    def initialize(self) -> None:
        with self.db.transaction():
            if not self.db.scalar("SELECT COUNT(*) FROM zones"):
                self.seed()
            elif self.db.scalar("PRAGMA user_version") == 0:
                self._migrate_hydrant_fixtures()
            if self.db.scalar("PRAGMA user_version") == 0:
                self.db.conn.execute("PRAGMA user_version = 1")

    def _migrate_hydrant_fixtures(self) -> None:
        # Existing databases seeded every map hydrant as an R20 fixture.
        shared_source = self.fx["source_refs"]["hydrants"]
        for fixture in self.fx["hydrants"]:
            hydrant_id = fixture["hydrant_id"]
            self.db.update("hydrants", "hydrant_id", hydrant_id, {"dedicated": int(fixture["dedicated"])})
            if not fixture["dedicated"]:
                self.db.conn.execute(
                    "UPDATE readings SET source_ref=? WHERE kind='hydrant' AND asset_id=? AND source_ref=?",
                    (LOCAL_HYDRANT_SOURCE, hydrant_id, shared_source))
                continue
            original = self.db.one(
                "SELECT * FROM readings WHERE kind='hydrant' AND asset_id=? ORDER BY id LIMIT 1", (hydrant_id,))
            if (original and hydrant_id == "HYD-DEMO-01" and original["source_ref"] == shared_source
                    and original["zone_id"] == fixture["zone_id"]
                    and original["values_json"] == {"pressure_kpa": 350}):
                # Correct the original synthetic seed without refreshing its timestamps.
                self.db.update("readings", "id", original["id"],
                               {"values_json": {"pressure_kpa": fixture["pressure_kpa"]}})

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
                                        "dedicated": int(h["dedicated"]), "status": "in_service"}, replace=True)
            self.record_hydrant_pressure(h["hydrant_id"], h["pressure_kpa"], now)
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
        row["independent_quality"] = int(kind == "quality")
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
        try:
            obs, vu = parse_time(reading.get("observed_at")), parse_time(reading.get("valid_until"))
        except (TypeError, ValueError):
            return False
        return obs <= now < vu and now - obs <= timedelta(seconds=settings.freshness_seconds)

    @staticmethod
    def pressure_flow_values(reading: dict | None) -> dict | None:
        values = reading.get("values_json") if reading else None
        if not isinstance(values, dict) or not all(
                K._is_num(values.get(key)) and values[key] >= 0 for key in ("pressure_kpa", "flow_lps")):
            return None
        return values

    def quality_samples(self, asset_id: str) -> list[dict]:
        now = clock.now()
        cutoff = clock.iso(now - timedelta(seconds=settings.freshness_seconds))
        rows = self.db.all("SELECT * FROM readings WHERE kind='quality' AND independent_quality=1 AND asset_id=? "
                           "AND julianday(observed_at) BETWEEN julianday(?) AND julianday(?)",
                           (asset_id, cutoff, clock.iso(now)))
        return sorted((r for r in rows if isinstance(r["values_json"], dict)),
                      key=lambda r: (parse_time(r["observed_at"]), r["id"]), reverse=True)

    @staticmethod
    def quality_values(samples: list[dict]) -> dict:
        values = {}
        for sample in samples:
            for key in (QUALITY_RANGES.keys() & sample["values_json"].keys()) - values.keys():
                value = sample["values_json"][key]
                # An unusable newer measurement cannot reveal an older value for the same field.
                low, high = QUALITY_RANGES[key]
                values[key] = value if World.is_fresh(sample) and K._is_num(value) and low <= value <= high else None
        return {key: value for key, value in values.items() if value is not None}

    def zone_quality_state(self, zone: dict) -> str:
        if zone["quality_state"] != "safe":
            return "unsafe" if zone["quality_state"] == "unsafe" else "unknown"
        sensors = [q["asset_id"] for q in self.fx["quality_sensors"] if q["zone_id"] == zone["zone_id"]]
        if sensors and all(QUALITY_RANGES.keys() <= self.quality_values(self.quality_samples(asset)).keys()
                           for asset in sensors):
            return "safe"
        return "unknown"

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

    def record_hydrant_pressure(self, hydrant_id: str, pressure_kpa: float, observed_at=None) -> dict:
        hydrant = self.db.one("SELECT * FROM hydrants WHERE hydrant_id=?", (hydrant_id,))
        if hydrant is None:
            raise ValueError("unknown hydrant")
        if not K._is_num(pressure_kpa) or pressure_kpa < 0:
            raise ValueError("hydrant pressure must be finite and nonnegative in kPa")
        source = self.fx["source_refs"]["hydrants"] if hydrant["dedicated"] else LOCAL_HYDRANT_SOURCE
        return self.add_reading("hydrant", hydrant_id, hydrant["zone_id"], {"pressure_kpa": pressure_kpa},
                                observed_at, source_ref=source)

    def hydrant_observation(self, hydrant: dict) -> dict | None:
        reading = self.latest_reading("hydrant", hydrant["hydrant_id"])
        if not reading or reading["zone_id"] != hydrant["zone_id"]:
            return None
        if hydrant["dedicated"] and reading["source_ref"] != self.fx["source_refs"]["hydrants"]:
            return None
        values = reading["values_json"]
        if not isinstance(values, dict) or values.keys() != {"pressure_kpa"}:
            return None
        observation = {"hydrant_id": hydrant["hydrant_id"], "location": hydrant["location"],
                       "pressure_kpa": values["pressure_kpa"], "observed_at": reading["observed_at"],
                       "valid_until": reading["valid_until"]}
        return observation if K._check_type([observation], "Hydrant[]") is None else None

    @staticmethod
    def is_hydrant_fresh(observation: dict | None) -> bool:
        if observation is None:
            return False
        now = clock.now()
        observed = parse_time(observation["observed_at"])
        return (observed <= now < parse_time(observation["valid_until"])
                and now - observed <= timedelta(seconds=settings.freshness_seconds))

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
                     correlation_id: str, location: dict, detail: dict, incident_id: str | None = None) -> dict:
        if incident_id is None:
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
