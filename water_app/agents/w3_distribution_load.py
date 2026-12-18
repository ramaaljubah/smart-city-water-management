"""W3 - Distribution and Load Agent (water.distribution-load)."""
from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal

from .. import contracts as K
from ..clock import clock, parse_time
from ..config import settings
from .base import Agent


class DistributionLoadAgent(Agent):
    short = "W3"
    name = "Distribution and Load"
    responsibilities = [
        "Own simulated water distribution and zone availability",
        "Publish time-bounded water.irrigation.availability to A4 (R22, Phase 1)",
        "Answer water.irrigation.assess from A4 (R22, Phase 2) - assessment, not reservation",
        "Consume energy.supply.status (E1) and request energy.capacity.assess (E5) (R14)",
        "Publish zone-level water.consumption.summary to ED1 (R19)",
        "Plan simulated redistribution only - no physical pump control or power reservation",
    ]
    LEAK_AVAILABILITY_FACTOR = 0.4   # 20 m3 -> 8 m3 in the shared scenario
    REDISTRIBUTION_PUMP = "PUMP-DEMO-01"
    REDISTRIBUTION_KW = 12

    def __init__(self, adapter, world) -> None:
        super().__init__(adapter, world)
        adapter.on("task_request", "water.irrigation.assess", self.on_irrigation_assess)
        adapter.on("event", "energy.supply.status", self.on_supply_status)
        adapter.on_task_update("energy.capacity.assess", self.on_capacity_update)

    # ---------------------------------------------------------------- R22 availability (publisher)
    def publish_irrigation_availability(self, zone_id: str, correlation_id: str | None = None,
                                        window_minutes: int = 52, incident_id: str | None = None) -> dict:
        zone = self.world.zone(zone_id)
        if not zone:
            raise ValueError(f"unknown zone {zone_id}")
        now = clock.now()
        window_end = now + timedelta(minutes=window_minutes)
        quality = self.world.zone_quality_state(zone)
        allocation_fresh = self._allocation_fresh(zone)
        available = zone["available_m3"] if quality == "safe" and allocation_fresh else None
        if not K._is_num(available) or available < 0:
            available = None
        # A fresh advisory can report that an allocation is unknown without renewing its evidence.
        observed = zone["availability_observed_at"] if allocation_fresh else clock.iso(now)
        expiry = parse_time(zone["availability_valid_until"]) if allocation_fresh else now + timedelta(
            seconds=settings.freshness_seconds)
        payload = {"zone_id": zone_id, "available_m3": available,
                   "window_start": clock.iso(now), "window_end": clock.iso(window_end),
                   "quality_state": quality, "observed_at": observed,
                   "valid_until": clock.iso(min(expiry, window_end))}
        if available is None or available == 0:
            reason = "known zero allocation" if available == 0 else f"no usable allocation (quality: {quality})"
            self.decide("HOLD", f"{zone_id}: {reason}",
                        correlation_id=correlation_id)
        env = self.adapter.publish_event(source="W3", key="water.irrigation.availability", payload=payload,
                                         correlation_id=correlation_id or str(uuid.uuid4()), incident_id=incident_id)
        self.mark("active", f"availability {zone_id}: {payload['available_m3']} m3 ({payload['quality_state']})")
        return env

    def _allocation_fresh(self, zone: dict) -> bool:
        if self.db.scalar("SELECT 1 FROM workflow_jobs WHERE zone_id=? AND state!='completed' AND "
                          "((kind='incident' AND agent='W1') OR (kind='handoff' AND agent='W3' "
                          "AND json_extract(envelope,'$.source_agent_id')='water.pressure-flow' AND state!='processing'))",
                          (zone["zone_id"],)):
            return False
        return self._measurement_fresh(zone)

    def _measurement_fresh(self, zone: dict) -> bool:
        return self.world.is_fresh({"observed_at": zone["availability_observed_at"],
                                    "valid_until": zone["availability_valid_until"]})

    def set_availability(self, zone_id: str, available_m3: float | None, correlation_id: str | None = None,
                         incident_id: str | None = None) -> dict:
        if available_m3 is not None and (not K._is_num(available_m3) or available_m3 < 0):
            raise ValueError("available_m3 must be finite and nonnegative or null")
        if not self.world.zone(zone_id):
            raise ValueError(f"unknown zone {zone_id}")
        now = clock.now()
        self.world.update_zone(zone_id, available_m3=available_m3, availability_observed_at=clock.iso(now),
                               availability_valid_until=clock.iso(now + timedelta(seconds=settings.freshness_seconds)))
        return self.publish_irrigation_availability(zone_id, correlation_id, incident_id=incident_id)

    # ---------------------------------------------------------------- R22 assessment (provider)
    def on_irrigation_assess(self, req: dict) -> None:
        p = req["payload"]
        zone = self.world.zone(p["zone_id"])
        ws, we = parse_time(p["window_start"]), parse_time(p["window_end"])
        if not zone or we <= ws or p["required_m3"] <= 0:
            self.adapter.provider_reject(req, "INVALID_INPUT")
            self.decide("REJECTED", f"irrigation assess invalid input for {p['zone_id']}", correlation_id=req["correlation_id"])
            return
        if not self._allocation_fresh(zone) or we <= clock.now() or ws >= parse_time(zone["availability_valid_until"]):
            self.adapter.provider_reject(req, "STALE_DATA")
            self.decide("STALE_DATA", f"{zone['zone_id']}: no valid availability record", correlation_id=req["correlation_id"])
            return
        self.adapter.provider_ack(req, "W3")
        quality = self.world.zone_quality_state(zone)
        available = zone["available_m3"] if quality == "safe" else None
        if not K._is_num(available) or available < 0:
            available = None
        valid_until = min(parse_time(zone["availability_valid_until"]), we)
        result = {"zone_id": zone["zone_id"], "available_m3": available, "quality_state": quality,
                  "window_start": p["window_start"], "window_end": p["window_end"], "valid_until": clock.iso(valid_until),
                  "source_ref": self.world.fx["source_refs"]["water_sensors"]}
        self.adapter.provider_result(req, "W3", result)
        if available is None:
            note = f"no usable allocation (quality: {quality}) - requester must HOLD"
        elif available == 0:
            note = "known zero allocation - requester must HOLD"
        elif available < p["required_m3"]:
            note = f"requested {p['required_m3']} m3 > available {available} m3 - limit to {available} or hold"
        else:
            note = f"requested {p['required_m3']} m3 within available {available} m3"
        self.decide("HOLD" if available is None or available == 0 else "ASSESSED",
                    note + " (assessment only, no reservation)", correlation_id=req["correlation_id"])

    # ---------------------------------------------------------------- R14 energy
    def on_supply_status(self, env: dict) -> None:
        p = env["payload"]
        previous = self.db.one("SELECT observed_at FROM energy_status WHERE facility_id=? AND asset_id IS ?",
                               (p["facility_id"], p.get("asset_id")))
        try:
            older = previous and parse_time(p["observed_at"]) < parse_time(previous["observed_at"])
        except (TypeError, ValueError):
            older = False
        if older:
            self.decide("IGNORED", "E1 observation predates the stored supply for this scope.",
                        correlation_id=env["correlation_id"])
            return
        self.db.insert("energy_status", {"facility_id": p["facility_id"], "asset_id": p.get("asset_id"),
                                         "supply_state": p["supply_state"], "backup_state": p["backup_state"],
                                         "available_kw": p["available_kw"], "observed_at": p["observed_at"],
                                         "valid_until": p["valid_until"], "source_ref": p["source_ref"],
                                         "message_id": env["message_id"]}, replace=True)
        power = "unknown power" if p["available_kw"] is None else f"{p['available_kw']} kW"
        self.mark("active", f"supply status {p['facility_id']}: {p['supply_state']}, {power}")

    def energy_state(self, facility_id: str, asset_id: str | None = None) -> tuple[str, dict | None]:
        if asset_id is None:
            records = self.db.all("SELECT * FROM energy_status WHERE facility_id=? ORDER BY asset_id", (facility_id,))
            row = records[0] if records and (records[0]["asset_id"] is None or len(records) == 1) else None
        else:
            row = self.db.one("SELECT * FROM energy_status WHERE facility_id=? AND (asset_id=? OR asset_id IS NULL) "
                              "ORDER BY asset_id IS NULL", (facility_id, asset_id))
        if not row:
            return "unknown", None
        try:
            if row["valid_until"] and parse_time(row["valid_until"]) <= clock.now():
                return "expired", row
        except (TypeError, ValueError):
            return "unknown", row
        if not self.world.is_fresh(row):
            return "stale", row
        if row["supply_state"] == "unavailable":
            return "unavailable", row
        if row["supply_state"] not in ("available", "limited") or not K._is_num(row["available_kw"]) or row["available_kw"] < 0:
            return "unknown", row
        return "valid", row

    def request_pump_capacity(self, required_kw: float, correlation_id: str, incident_id: str | None = None,
                              asset_id: str | None = None, window_minutes: int = 52, purpose: str = "redistribution",
                              zone_id: str | None = None) -> dict:
        pump = self.world.pump(self.REDISTRIBUTION_PUMP if asset_id is None else asset_id)
        if not pump:
            raise ValueError("unknown pump")
        now = clock.now()
        payload = {"facility_id": pump["facility_id"], "asset_id": pump["asset_id"], "required_kw": required_kw,
                   "window_start": clock.iso(now), "window_end": clock.iso(now + timedelta(minutes=window_minutes))}
        context = {"purpose": purpose, "required_kw": required_kw,
                   "facility_id": pump["facility_id"], "zone_id": zone_id}
        if zone_id:
            # The mock transport can respond before send_task returns. Register
            # the generation first and keep it entirely in local task context.
            context["assessment_id"] = str(uuid.uuid4())
            with self.db.transaction():
                self.db.insert("zone_distribution", {"zone_id": zone_id, "assessment_id": context["assessment_id"],
                                                      "outcome": "pending"}, replace=True)
                self.world.refresh_service(zone_id)
        self.mark("waiting", f"E5 capacity request {required_kw} kW")
        return self.adapter.send_task(source="W3", key="energy.capacity.assess", payload=payload,
                                      correlation_id=correlation_id, incident_id=incident_id,
                                      context=context)

    def on_capacity_update(self, task: dict, env: dict | None) -> None:
        cid, iid = task["correlation_id"], task["incident_id"]
        ctx = task["context"] or {}
        if ctx.get("zone_id"):
            current = self.db.one("SELECT * FROM zone_distribution WHERE zone_id=?", (ctx["zone_id"],))
            if (not current or not current["assessment_id"] or current["outcome"] != "pending"
                    or current["assessment_id"] != ctx.get("assessment_id")):
                self.decide("IGNORED", "Superseded zone capacity assessment", correlation_id=cid, incident_id=iid)
                return
        if task["state"] in ("accepted", "in_progress", "waiting"):
            self.mark("waiting", "E5 accepted - awaiting result")
            return
        if task["state"] in ("rejected", "timeout", "failed", "cancelled", "stale_result"):
            self._hold(f"E5 capacity task {task['state']} ({task['reason_code']})", cid, iid, ctx)
            return
        p = env["payload"]
        request = task["request"]["payload"]
        required = request["required_kw"]
        if parse_time(request["window_end"]) <= clock.now():
            self._hold("The pump capacity request window has ended", cid, iid, ctx)
            return
        energy_state, supply = self.energy_state(request["facility_id"], request["asset_id"])
        if energy_state != "valid":
            self._hold("E1 supply is unknown (missing record)" if supply is None else f"E1 supply status is {energy_state}",
                       cid, iid, ctx)
            return
        if supply["available_kw"] < required:
            self._hold(f"insufficient E1 supply: required {required} kW, available {supply['available_kw']} kW",
                       cid, iid, ctx)
            return
        if p["available_kw"] is None or p["capacity_state"] == "unknown":
            self._hold("E5 pump capacity is unknown", cid, iid, ctx)
            return
        available = min(p["available_kw"], supply["available_kw"])
        if p["capacity_state"] != "available" or available < required:
            self._hold(f"insufficient capacity: required {required} kW, available {available} kW", cid, iid, ctx)
            return
        valid_until = min(p["valid_until"], supply["valid_until"], key=parse_time)
        if parse_time(valid_until) <= parse_time(request["window_start"]):
            self._hold("Power evidence expires before the requested window", cid, iid, ctx)
            return
        self.decide("PLAN_REDISTRIBUTION",
                    f"{required} kW <= {available} kW valid until {valid_until} "
                    f"(simulated plan only; no pump control, no reservation)", ctx, cid, iid, publish=True)
        self._record_distribution(ctx, "ready", "Distribution capacity confirmed (simulation)", cid, iid)

    def _hold(self, reason: str, cid: str, iid: str | None, ctx: dict) -> None:
        self.decide("HOLD", reason, ctx, cid, iid, publish=True)
        self._record_distribution(ctx, "hold", "Redistribution on hold", cid, iid)

    def _record_distribution(self, ctx: dict, outcome: str, message: str, cid: str, iid: str | None) -> None:
        zone_id = ctx.get("zone_id")
        if not zone_id:
            return
        with self.db.transaction():
            changed = self.db.conn.execute(
                "UPDATE zone_distribution SET outcome=? WHERE zone_id=? AND assessment_id=? AND outcome='pending'",
                (outcome, zone_id, ctx["assessment_id"]))
            if not changed.rowcount:
                return
            self.world.refresh_service(zone_id)
        self.handoff("W5", message, {"zone_id": zone_id}, cid, iid)

    # ---------------------------------------------------------------- internal hand-offs
    def on_handoff(self, env: dict, context: dict) -> None:
        cid, iid = env["correlation_id"], env.get("incident_id")
        sender = env["source_agent_id"]
        if sender == "water.pressure-flow":            # W1 leak verified
            if not self.db.scalar("SELECT 1 FROM incidents WHERE incident_id=? AND status NOT IN ('resolved','closed')",
                                  (iid,)):
                return
            pipe = context["pipe"]
            zone = self.world.zone(pipe["zone_id"])
            current = zone["available_m3"]
            if self._measurement_fresh(zone) and K._is_num(current) and current >= 0:
                new_avail = round(current * self.LEAK_AVAILABILITY_FACTOR, 1)
                # A modeled reduction does not extend the validity of the source measurement.
                self.world.update_zone(zone["zone_id"], available_m3=new_avail)
            self.publish_irrigation_availability(zone["zone_id"], cid, incident_id=iid)
            self.handoff("W5", "Distribution status: supply interrupted in zone",
                         {"zone_id": zone["zone_id"]}, cid, iid)
            self.request_pump_capacity(self.REDISTRIBUTION_KW, cid, iid, purpose="leak redistribution",
                                       zone_id=zone["zone_id"])
        elif sender == "water.maintenance-dispatch":
            # Capacity confirms service only. R22 requires independent volume evidence.
            self.request_pump_capacity(self.REDISTRIBUTION_KW, cid, iid, purpose="post-repair reassessment",
                                       zone_id=context["zone_id"])
        elif sender == "water.water-quality":          # W2 quality state change
            zone_id = context["zone_id"]
            if context["quality_state"] != self.world.zone(zone_id)["quality_state"]:
                return  # A newer W2 transition superseded this queued publication.
            self.publish_irrigation_availability(zone_id, cid, incident_id=iid)
            if context["quality_state"] == "unsafe":
                self.decide("HOLD", f"{zone_id}: unsafe quality - allocations held", correlation_id=cid,
                            incident_id=iid, publish=True)
                self.handoff("W5", "Distribution: allocations held for unsafe quality",
                             {"zone_id": zone_id}, cid, iid)

    # ---------------------------------------------------------------- R19 consumption summary
    def publish_consumption_summary(self, zone_id: str, correlation_id: str | None = None,
                                    provenance: dict | None = None) -> dict:
        correlation_id = correlation_id or self.new_correlation()
        rows = self.db.all("SELECT * FROM consumption WHERE zone_id=? ORDER BY id", (zone_id,))
        row_ids = [row["id"] for row in rows]
        try:
            payload = self._consumption_payload(zone_id, rows, provenance)
        except ValueError as exc:
            self.decide("REJECTED", f"{zone_id}: {exc}", {"consumption_ids": row_ids}, correlation_id)
            raise
        env = self.adapter.publish_event(source="W3", key="water.consumption.summary", payload=payload,
                                         correlation_id=correlation_id)
        self.adapter.decision(self.short, "CONSUMPTION_SUMMARY", f"{zone_id}: aggregate prepared for Education",
                              {"consumption_ids": row_ids, "message_id": env["message_id"]}, correlation_id)
        self.mark("active", f"consumption summary {zone_id}: {payload['volume_m3']} m3")
        return env

    @staticmethod
    def _consumption_payload(zone_id: str, rows: list[dict], provenance: dict | None) -> dict:
        if not rows:
            raise ValueError(f"no consumption data for {zone_id}")
        windows = []
        sources = set()
        kinds = set()
        now = clock.instant()
        for row in rows:
            ref, kind = row["source_ref"], row["data_kind"]
            if K._check_type(ref, "str") or not isinstance(kind, str) or kind not in K.ENUMS["data_kind"]:
                raise ValueError(f"missing or invalid data provenance for consumption record {row['id']}")
            if K._check_type(row["volume_m3"], "num"):
                raise ValueError(f"invalid volume for consumption record {row['id']}")
            if any(K._check_type(row[field], "time") for field in ("window_start", "window_end")):
                raise ValueError(f"missing or invalid time window for consumption record {row['id']}")
            start, end = parse_time(row["window_start"]), parse_time(row["window_end"])
            if start >= end or (kind == "observed" and end > now):
                raise ValueError(f"invalid {kind} time window for consumption record {row['id']}")
            windows.append((start, end, row))
            sources.add(ref)
            kinds.add(kind)

        # R19 has one source, kind and period. Sending a subset would misstate the requested zone total.
        if len(sources) != 1 or len(kinds) != 1:
            raise ValueError("incompatible data provenance: a summary requires one source and one data kind")
        metadata = {"source_ref": next(iter(sources)), "data_kind": next(iter(kinds))}
        if provenance is not None and any(field not in metadata or metadata[field] != value
                                          for field, value in provenance.items()):
            raise ValueError("supplied provenance does not match the consumption records")
        windows.sort(key=lambda window: window[0])
        if any(previous[1] != current[0] for previous, current in zip(windows, windows[1:])):
            raise ValueError("consumption time windows must be contiguous and non-overlapping")
        first, last = windows[0][2], windows[-1][2]
        start_label = first["window_start"][:13].replace("-", "").replace("T", "")
        volume = float(sum(Decimal(str(row["volume_m3"])) for row in rows))
        if not K._is_num(volume):
            raise ValueError("consumption volume exceeds the supported numeric range")
        return {"dataset_id": f"DATA-WATER-{zone_id[-2:]}-{start_label}", "zone_id": zone_id,
                "volume_m3": volume,
                "window_start": first["window_start"], "window_end": last["window_end"], **metadata}
