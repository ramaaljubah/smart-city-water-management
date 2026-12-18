"""LOCAL MOCK partner agents (T2, T5, E1, E5, A4, ED1, C1, C3, B2).

They exist only so Water can be developed and tested before partner teams'
services are reachable. They follow the exact V3.0 contracts (fields, ACK then
result, reason codes) and are replaced by ``HubTransport`` in hub mode.
Results produced here are labelled ``local-mock`` and must never be reported as
joint integration evidence.
"""
from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

from .. import contracts as K
from ..clock import clock, parse_time
from ..world import World, haversine_m

if TYPE_CHECKING:  # pragma: no cover
    from .adapter import IntegrationAdapter

USE_SUPPLY_FIXTURE = object()


class MockPartners:
    def __init__(self, adapter: "IntegrationAdapter", fixtures: dict) -> None:
        self.adapter = adapter
        self.fx = fixtures
        self.reset()
        # Resume mock T2 only from an actual approval matching the persisted
        # road version. An unrelated road publication cannot authorize reopening.
        for road in adapter.db.all("SELECT * FROM road_segments"):
            segment = road["segment_id"]
            self.road_versions[segment] = road["road_state_version"]
            if road["state"] == "closed":
                task = adapter.db.one(
                    "SELECT result FROM tasks WHERE task_type='transportation.road.closure.request' "
                    "AND state='completed' AND json_extract(result, '$.payload.segment_id')=? "
                    "AND json_extract(result, '$.payload.approval_ref')=? "
                    "AND json_extract(result, '$.payload.road_state_version')=? ORDER BY rowid DESC LIMIT 1",
                    (segment, road["approval_ref"], road["road_state_version"]))
                if task:
                    self.approved_closures[segment] = task["result"]["payload"]

    def reset(self) -> None:
        self.policy = {
            "T2.closure": "approve_with_evidence",   # approve_with_evidence | reject
            "T5.route": "ok",                        # ok | no_route
            "E5.available_kw": self.fx["energy_fixture"]["available_kw"],
            "E5.source_state": "valid",              # valid | expired | unknown | unavailable
        }
        self.road_versions: dict[str, int] = {s["segment_id"]: 1 for s in self.fx["road_segments"]}
        self.approved_closures: dict[str, dict] = {}
        self.inbox: list[dict] = []
        self.counter = 0

    # ------------------------------------------------------------------ helpers
    def _record(self, partner: str, env: dict, outcome: str, detail: str = "") -> None:
        self.adapter.db.insert("partner_inbox", {"partner": partner, "message_id": env.get("message_id"),
                                                 "msg_key": K.message_key(env), "outcome": outcome, "detail": detail,
                                                 "created_at": clock.iso()})

    def _reply(self, env: dict) -> None:
        self.adapter.enqueue_inbound(env, origin="local-mock")

    def _ack(self, req: dict, provider: str, status: str, reason: str | None = None) -> None:
        payload = {"task_type": K.message_key(req)}
        if reason:
            payload["reason_code"] = reason
        self._reply(self.adapter.envelope(message_type="task_ack", source=provider, target_module="water",
                                          payload=payload, correlation_id=req["correlation_id"],
                                          relationship_id=req["relationship_id"], task_id=req["task_id"],
                                          status=status, incident_id=req.get("incident_id")))

    def _result(self, req: dict, provider: str, result: dict) -> None:
        self._reply(self.adapter.envelope(message_type="task_status", source=provider, target_module="water",
                                          payload={"task_type": K.message_key(req), **result},
                                          correlation_id=req["correlation_id"], relationship_id=req["relationship_id"],
                                          task_id=req["task_id"], status="completed", incident_id=req.get("incident_id")))

    def _event(self, source: str, key: str, payload: dict, correlation_id: str, rid: str,
               incident_id: str | None = None) -> dict:
        location = None
        if key in ("transportation.road.closed", "transportation.road.reopened"):
            segment = next(s for s in self.fx["road_segments"] if s["segment_id"] == payload["segment_id"])
            lon, lat = segment["geometry"]["coordinates"][0]
            location = {"lat": lat, "lon": lon}
        env = self.adapter.envelope(message_type="event", source=source, target_module="water", payload=payload,
                                    correlation_id=correlation_id, relationship_id=rid, event_type=key,
                                    incident_id=incident_id, location=location)
        self._reply(env)
        return env

    def _next_ref(self, prefix: str) -> str:
        self.counter += 1
        return f"{prefix}-MOCK-{self.counter:03d}"

    # ------------------------------------------------------------------ inbound from Water
    def handle(self, env: dict) -> dict:
        mt, key = env.get("message_type"), K.message_key(env)
        if mt == "task_request":
            errs = K.validate_payload(key, {k: v for k, v in env["payload"].items() if k != "task_type"})
            provider = {"transportation.road.closure.request": "T2", "transportation.road.reopen.request": "T2",
                        "transportation.route.plan": "T5", "energy.capacity.assess": "E5"}.get(key)
            if provider is None:
                return {"http_status": 403, "error": "UNAUTHORIZED"}
            if errs:
                self._record(provider, env, "rejected", "; ".join(errs))
                self._ack(env, provider, "rejected", "INVALID_INPUT")
                return {"http_status": 202}
            getattr(self, "_" + key.replace(".", "_"))(env)
            return {"http_status": 202}
        if mt == "event":
            consumer = {"water.irrigation.availability": "A4", "water.consumption.summary": "ED1",
                        "water.incident.verified": "C1", "water.quality.alert": "C1"}.get(key)
            if consumer is None:
                return {"http_status": 403, "error": "UNAUTHORIZED"}
            errs = K.validate_payload(key, env["payload"])
            if key == "water.consumption.summary" and not errs:
                p = env["payload"]
                if not p.get("source_ref") or p.get("data_kind") not in ("observed", "forecast"):
                    errs.append("missing or invalid provenance")
            vu = env["payload"].get("valid_until")
            if vu and not errs and parse_time(vu) <= clock.now():
                errs.append("STALE_DATA")
            self._record(consumer, env, "rejected" if errs else "consumed", "; ".join(errs))
            return {"http_status": 202} if not errs else {"http_status": 422, "error": "INVALID_INPUT"}
        if mt in ("task_ack", "task_status"):
            requester = {"water.hydrant.assess": "C3", "water.irrigation.assess": "A4",
                         "water.report.review": "B2"}.get(key, "?")
            self._record(requester, env, f"{mt}:{env.get('status')}", (env["payload"] or {}).get("reason_code", ""))
            return {"http_status": 202}
        return {"http_status": 400, "error": "INVALID_INPUT"}

    # ------------------------------------------------------------------ T2 Road Status
    def _transportation_road_closure_request(self, req: dict) -> None:
        p = req["payload"]
        seg = p["segment_id"]
        if seg not in self.road_versions:
            self._record("T2", req, "rejected", "unknown segment")
            self._ack(req, "T2", "rejected", "INVALID_INPUT")
            return
        if self.policy["T2.closure"] == "reject" or not p.get("evidence_ref"):
            self._record("T2", req, "rejected", "approval required")
            self._ack(req, "T2", "rejected", "APPROVAL_REQUIRED")
            return
        self._ack(req, "T2", "accepted")
        self.road_versions[seg] += 1
        approval = self._next_ref("APR")
        result = {"segment_id": seg, "road_state_version": self.road_versions[seg],
                  "effective_from": p["effective_from"], "effective_until": p["effective_until"], "approval_ref": approval}
        self.approved_closures[seg] = result
        self._record("T2", req, "approved", approval)
        self._result(req, "T2", result)
        geometry = next(s["geometry"] for s in self.fx["road_segments"] if s["segment_id"] == seg)
        self._event("T2", "transportation.road.closed",
                    {"segment_id": seg, "effective_from": p["effective_from"], "road_state_version": self.road_versions[seg],
                     "approval_ref": approval, "effective_until": p["effective_until"], "geometry": geometry},
                    req["correlation_id"], "R03", req.get("incident_id"))

    def _transportation_road_reopen_request(self, req: dict) -> None:
        seg = req["payload"]["segment_id"]
        closure = self.approved_closures.get(seg)
        if not closure or parse_time(closure["effective_from"]) > clock.instant():
            self._record("T2", req, "rejected", "segment not closed")
            self._ack(req, "T2", "rejected", "CONFLICT")
            return
        self._ack(req, "T2", "accepted")
        approval = self.approved_closures.pop(seg)["approval_ref"]
        self.road_versions[seg] += 1
        self._record("T2", req, "reopened", approval)
        self._result(req, "T2", {"segment_id": seg, "road_state_version": self.road_versions[seg], "approval_ref": approval})
        self._event("T2", "transportation.road.reopened",
                    {"segment_id": seg, "effective_from": clock.iso(), "road_state_version": self.road_versions[seg],
                     "approval_ref": approval}, req["correlation_id"], "R03", req.get("incident_id"))

    # ------------------------------------------------------------------ T5 Coordination (route)
    def _transportation_route_plan(self, req: dict) -> None:
        p = req["payload"]
        if self.policy["T5.route"] == "no_route":
            self._record("T5", req, "rejected", "no route")
            self._ack(req, "T5", "rejected", "NO_ROUTE")
            return
        self._ack(req, "T5", "accepted")
        o, d = p["origin"], p["destination"]
        # detour waypoint offset away from the straight line (avoids the closed segment)
        mid = {"lat": (o["lat"] + d["lat"]) / 2 + 0.003, "lon": (o["lon"] + d["lon"]) / 2 - 0.004}
        dist = haversine_m(o, mid) + haversine_m(mid, d)
        avoid = p.get("avoid_segment_ids", [])
        version = max([self.road_versions.get(s, 1) for s in avoid] or [max(self.road_versions.values())])
        self._record("T5", req, "routed", f"avoid={avoid}")
        self._result(req, "T5", {"route_id": self._next_ref("ROUTE"),
                                 "geometry": {"type": "LineString", "coordinates": [[o["lon"], o["lat"]], [mid["lon"], mid["lat"]], [d["lon"], d["lat"]]]},
                                 "eta_s": int(dist / 8.3) + 60, "road_state_version": version,
                                 "valid_until": clock.iso(clock.now() + timedelta(minutes=10))})

    # ------------------------------------------------------------------ E1 / E5 Energy
    def e1_publish_supply(self, *, available_kw=USE_SUPPLY_FIXTURE, supply_state: str = "available",
                          backup_state: str = "unavailable", valid_minutes: int = 10,
                          observed_offset_minutes: int = 0, correlation_id: str | None = None) -> dict:
        efx = self.fx["energy_fixture"]
        if available_kw is USE_SUPPLY_FIXTURE:
            available_kw = efx["available_kw"] if supply_state == "available" else None
        obs = clock.now() - timedelta(minutes=observed_offset_minutes)
        payload = {"facility_id": efx["facility_id"], "supply_state": supply_state, "backup_state": backup_state,
                   "available_kw": available_kw,
                   "observed_at": clock.iso(obs), "valid_until": clock.iso(obs + timedelta(minutes=valid_minutes)),
                   "source_ref": efx["source_ref"], "asset_id": efx["asset_id"]}
        env = self._event("E1", "energy.supply.status", payload, correlation_id or K.uuid.uuid4().__str__(), "R14")
        self.adapter.drain()
        return env

    def _energy_capacity_assess(self, req: dict) -> None:
        p = req["payload"]
        if self.policy["E5.source_state"] == "unavailable":
            self._record("E5", req, "rejected", "capacity service unavailable")
            self._ack(req, "E5", "rejected", "SERVICE_UNAVAILABLE")
            return
        if self.policy["E5.source_state"] == "expired":
            self._record("E5", req, "rejected", "supply fixture expired")
            self._ack(req, "E5", "rejected", "STALE_DATA")
            return
        self._ack(req, "E5", "accepted")
        efx = self.fx["energy_fixture"]
        supply = self.adapter.db.one(
            "SELECT * FROM energy_status WHERE facility_id=? AND (asset_id=? OR asset_id IS NULL) "
            "ORDER BY asset_id IS NULL", (p["facility_id"], p["asset_id"]))
        limit = self.policy["E5.available_kw"]
        if (self.policy["E5.source_state"] == "unknown" or not K._is_num(limit) or limit < 0
                or not supply or not World.is_fresh(supply) or supply["supply_state"] not in ("available", "limited")
                or not K._is_num(supply["available_kw"]) or supply["available_kw"] < 0):
            state, avail = "unknown", None
        else:
            avail = min(limit, supply["available_kw"])
            state = "available" if p["required_kw"] <= avail else "insufficient"
        self._record("E5", req, state, f"required={p['required_kw']} available={avail}")
        self._result(req, "E5", {"capacity_state": state, "available_kw": avail,
                                 "valid_until": clock.iso(clock.now() + timedelta(minutes=10)),
                                 "source_ref": efx["source_ref"]})

    # ------------------------------------------------------------------ requesters toward Water
    def _request(self, source: str, key: str, payload: dict, correlation_id: str | None = None,
                 incident_id: str | None = None, **overrides) -> dict:
        link = K.find_link(key, source)
        env = self.adapter.envelope(message_type="task_request", source=source, target_module="water",
                                    payload={"task_type": key, **payload},
                                    correlation_id=correlation_id or str(K.uuid.uuid4()),
                                    relationship_id=link.relationship_id if link else "R00",
                                    task_id=str(K.uuid.uuid4()), incident_id=incident_id)
        env.update(overrides)
        receipt = self.adapter.receive(env, origin="local-mock")
        self._record(source, env, f"request:{receipt['http_status']}", receipt.get("error", ""))
        return {"request": env, "receipt": receipt}

    def c3_hydrant_assess(self, point: dict, radius_m: float, **kw) -> dict:
        return self._request("C3", "water.hydrant.assess", {"incident_point": point, "radius_m": radius_m}, **kw)

    def a4_irrigation_assess(self, zone_id: str, required_m3: float, minutes: int = 52, **kw) -> dict:
        now = clock.now()
        return self._request("A4", "water.irrigation.assess",
                             {"zone_id": zone_id, "required_m3": required_m3, "window_start": clock.iso(now),
                              "window_end": clock.iso(now + timedelta(minutes=minutes))}, **kw)

    def b2_report_review(self, report_id: str, zone_id: str, source_ref: str, category: str = "drainage",
                         observed_at: str | None = None, **kw) -> dict:
        return self._request("B2", "water.report.review",
                             {"report_id": report_id, "source_ref": source_ref, "category": category,
                              "observed_at": observed_at or clock.iso(), "zone_id": zone_id}, **kw)

    def status(self) -> dict:
        return {"policy": self.policy, "road_versions": self.road_versions, "closed_segments": list(self.closed)}
