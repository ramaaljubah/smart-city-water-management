"""W4 - Maintenance Dispatch Agent (water.maintenance-dispatch).

Transportation (T2) owns road-closure approval and publication. W4 only
*requests* closure review, requests routes from T5, tracks T2's events and
requests reopening. It never approves or publishes a closure itself.
"""
from __future__ import annotations

from datetime import timedelta

from ..clock import clock, parse_time
from ..config import settings
from ..integration.adapter import Rejection
from .base import Agent


class MaintenanceDispatchAgent(Agent):
    short = "W4"
    name = "Maintenance Dispatch"
    responsibilities = [
        "Receive verified incidents from W1 and assess repair requirements",
        "Request road closure review from T2 and repair routes from T5 (R03)",
        "Track transportation.road.closed / road.reopened events (versioned)",
        "Request reopening after repair completion or closure expiry",
        "Maintain maintenance request status; inform W5",
    ]

    def __init__(self, adapter, world) -> None:
        super().__init__(adapter, world)
        adapter.on("event", "transportation.road.closed", self.on_road_closed)
        adapter.on("event", "transportation.road.reopened", self.on_road_reopened)
        adapter.on_task_update("transportation.road.closure.request", self.on_closure_update)
        adapter.on_task_update("transportation.route.plan", self.on_route_update)
        adapter.on_task_update("transportation.road.reopen.request", self.on_reopen_update)

    # ---------------------------------------------------------------- helpers
    def _mr(self, request_id: str) -> dict:
        mr = self.db.one("SELECT * FROM maintenance_requests WHERE request_id=?", (request_id,))
        if not mr:
            raise KeyError(request_id)
        return mr

    def _set(self, request_id: str, note: str, **changes) -> None:
        mr = self._mr(request_id)
        status = changes.get("status", mr["status"])
        timeline = (mr["timeline"] or []) + [{"at": clock.iso(), "status": status, "note": note}]
        self.db.update("maintenance_requests", "request_id", request_id, {**changes, "timeline": timeline,
                                                                          "updated_at": clock.iso()})
        self.mark("waiting" if status == "route_unavailable" else "active", f"{request_id}: {note}")

    def requests(self) -> list[dict]:
        return self.db.all("SELECT * FROM maintenance_requests ORDER BY created_at DESC")

    @staticmethod
    def _repair_recorded(mr: dict) -> bool:
        return mr["status"] == "repair_completed" or any(
            step["status"] == "repair_completed" for step in (mr["timeline"] or [])
        )

    @staticmethod
    def _repair_status(mr: dict) -> str:
        if not mr["status"].startswith("reopen_"):
            return mr["status"]
        # Older requests may have lost their repair status when expiry requested reopening.
        return next((step["status"] for step in reversed(mr["timeline"] or [])
                     if not step["status"].startswith("reopen_")), "assessing")

    def _reopen_in_progress(self, mr: dict) -> bool:
        task = self.db.one("SELECT state, context FROM tasks WHERE task_type='transportation.road.reopen.request' "
                           "AND incident_id=? ORDER BY rowid DESC LIMIT 1", (mr["incident_id"],))
        # T2 can complete the task before publishing road.reopened.
        if not task or task["state"] not in ("requested", "accepted", "completed"):
            return False
        context = task["context"] or {}
        return (context.get("request_id") == mr["request_id"]
                and context.get("road_state_version", mr["road_state_version"]) == mr["road_state_version"])

    # ---------------------------------------------------------------- W1 -> W4
    def on_handoff(self, env: dict, context: dict) -> None:
        if env["source_agent_id"] != "water.pressure-flow":
            return
        incident, pipe = context["incident"], context["pipe"]
        n = (self.db.scalar("SELECT COUNT(*) FROM maintenance_requests") or 0) + 1
        request_id = f"MR-{clock.now():%Y%m%d}-{n:03d}"
        crew_hours = 4 if incident["severity"] == "critical" else 3
        self.db.insert("maintenance_requests", {
            "request_id": request_id, "incident_id": incident["incident_id"], "asset_id": pipe["asset_id"],
            "zone_id": pipe["zone_id"], "segment_id": pipe["segment_id"], "status": "assessing",
            "closure_state": "none" if not pipe["segment_id"] else "not_requested", "road_state_version": None,
            "approval_ref": None, "effective_until": None, "route": None, "reason_code": None,
            "correlation_id": env["correlation_id"],
            "timeline": [{"at": clock.iso(), "status": "assessing",
                          "note": f"{incident['severity']} leak on {pipe['asset_id']}; est. repair {crew_hours} h"}],
            "created_at": clock.iso(), "updated_at": clock.iso()})
        self.decide("REPAIR_REQUIRED", f"{request_id}: {pipe['asset_id']} ({incident['severity']})",
                    correlation_id=env["correlation_id"])
        if pipe["segment_id"]:
            self.request_closure(request_id, evidence=True)
        else:
            self.request_route(request_id)

    # ---------------------------------------------------------------- R03 closure
    def request_closure(self, request_id: str, evidence: bool = True, minutes: int | None = None) -> dict:
        mr = self._mr(request_id)
        now = clock.now()
        payload = {"segment_id": mr["segment_id"], "effective_from": clock.iso(now),
                   "effective_until": clock.iso(now + timedelta(minutes=minutes or settings.closure_window_minutes)),
                   "reason": f"water main repair {mr['asset_id']} ({mr['incident_id']})"}
        if evidence:
            payload["evidence_ref"] = mr["incident_id"]
        self._set(request_id, f"closure review requested for {mr['segment_id']}", status="closure_requested",
                  closure_state="requested")
        return self.adapter.send_task(source="W4", key="transportation.road.closure.request", payload=payload,
                                      correlation_id=mr["correlation_id"], incident_id=mr["incident_id"],
                                      context={"request_id": request_id})

    def on_closure_update(self, task: dict, env: dict | None) -> None:
        rid = (task["context"] or {}).get("request_id")
        if not rid:
            return
        if task["state"] == "accepted":
            self._set(rid, "T2 accepted closure review", status="closure_under_review")
        elif task["state"] == "rejected":
            self._set(rid, f"T2 rejected closure ({task['reason_code']}) - no route requested", status="closure_rejected",
                      closure_state="rejected", reason_code=task["reason_code"])
            self.decide("HOLD", f"{rid}: closure rejected ({task['reason_code']}); no dependent action",
                        correlation_id=task["correlation_id"], incident_id=task["incident_id"], publish=True)
        elif task["state"] in ("timeout", "failed", "stale_result"):
            self._set(rid, f"closure task {task['state']}", status="closure_" + task["state"], reason_code=task["reason_code"])
        elif task["state"] == "completed":
            p = env["payload"]
            self._set(rid, f"T2 approved closure {p['approval_ref']} v{p['road_state_version']}", status="closure_approved",
                      approval_ref=p["approval_ref"], road_state_version=p["road_state_version"],
                      effective_until=p["effective_until"])
            self.request_route(rid)

    def on_road_closed(self, env: dict) -> None:
        p = env["payload"]
        seg = self.world.segment(p["segment_id"])
        if seg and seg["road_state_version"] and p["road_state_version"] <= seg["road_state_version"]:
            self.decide("IGNORED", f"stale road.closed v{p['road_state_version']} for {p['segment_id']}")
            return
        self.db.update("road_segments", "segment_id", p["segment_id"], {
            "state": "closed", "road_state_version": p["road_state_version"], "approval_ref": p["approval_ref"],
            "effective_from": p["effective_from"], "effective_until": p["effective_until"]})
        for mr in self.db.all("SELECT * FROM maintenance_requests WHERE segment_id=? AND status NOT IN ('completed')",
                              (p["segment_id"],)):
            self._set(mr["request_id"], f"T2 published road.closed v{p['road_state_version']}", closure_state="closed",
                      road_state_version=p["road_state_version"])

    # ---------------------------------------------------------------- R03 route
    def request_route(self, request_id: str) -> dict:
        mr = self._mr(request_id)
        depot = self.world.fx["depot"]["location"]
        payload = {"origin": depot, "destination": self.world.pipe_midpoint(mr["asset_id"]), "mode": "repair",
                   "purpose": f"water maintenance crew to {mr['asset_id']}"}
        if mr["segment_id"]:
            payload["avoid_segment_ids"] = [mr["segment_id"]]
        self._set(request_id, "repair route requested from T5", status="route_requested")
        return self.adapter.send_task(source="W4", key="transportation.route.plan", payload=payload,
                                      correlation_id=mr["correlation_id"], incident_id=mr["incident_id"],
                                      context={"request_id": request_id})

    def on_route_update(self, task: dict, env: dict | None) -> None:
        rid = (task["context"] or {}).get("request_id")
        if not rid or task["state"] == "accepted":
            return
        if task["state"] != "completed":
            self._set(rid, f"route task {task['state']} ({task['reason_code']})", status="route_unavailable",
                      reason_code=task["reason_code"])
            self.decide("HOLD", f"{rid}: no valid route ({task['reason_code']})", correlation_id=task["correlation_id"],
                        incident_id=task["incident_id"], publish=True)
            return
        p = env["payload"]
        mr = self._mr(rid)
        if mr["road_state_version"] and p["road_state_version"] < mr["road_state_version"]:
            self._set(rid, f"route used stale road version v{p['road_state_version']}", status="route_unavailable",
                      reason_code="STALE_DATA")
            return
        self._set(rid, f"crew route {p['route_id']} ETA {p['eta_s']} s (simulated dispatch)", status="crew_en_route",
                  route=p)
        eta = clock.now() + timedelta(seconds=p["eta_s"]) + timedelta(hours=3)
        self.world.update_zone(mr["zone_id"], restoration_eta=clock.iso(eta))
        self.handoff("W5", "Maintenance scheduled - crew en route",
                     {"zone_id": mr["zone_id"], "request_id": rid, "service_state": "repair_in_progress",
                      "restoration_eta": clock.iso(eta)}, mr["correlation_id"], mr["incident_id"])

    # ---------------------------------------------------------------- repair completion / reopening
    def _require_dispatch(self, mr: dict) -> None:
        status = self._repair_status(mr)
        if status == "route_unavailable":
            raise Rejection("CONFLICT", "Repair cannot be marked completed while crew dispatch is on hold.", 409)
        if mr["segment_id"] and (mr["closure_state"] not in ("closed", "reopened") or not mr["approval_ref"]):
            raise Rejection("CONFLICT", f"Repair requires T2 closure approval ({mr['reason_code'] or status}).", 409)
        if status != "crew_en_route":
            raise Rejection("CONFLICT", f"Repair requires a dispatched crew (maintenance state: {status}).", 409)
        if not any(step["status"] == "crew_en_route" for step in mr["timeline"] or []):
            raise Rejection("CONFLICT", "No crew dispatch recorded for this repair.", 409)

        # Match the assignment to the validated T5 result, even if T2 has since reopened the road.
        task = self.db.one("SELECT state, context, result FROM tasks WHERE incident_id=? "
                           "AND task_type='transportation.route.plan' ORDER BY rowid DESC LIMIT 1",
                           (mr["incident_id"],))
        route = mr["route"]
        if (not isinstance(route, dict) or not route.get("route_id")
                or not task or task["state"] != "completed"
                or (task["context"] or {}).get("request_id") != mr["request_id"]
                or (task["result"] or {}).get("payload") != route):
            raise Rejection("CONFLICT", "Repair requires a valid route assigned by T5.", 409)

    def complete_repair(self, request_id: str) -> dict:
        mr = self._mr(request_id)
        if mr["status"] == "completed":
            return {"request_id": request_id, "status": "completed"}
        if not self._repair_recorded(mr):
            self._require_dispatch(mr)
            self._set(request_id, "repair completed (synthetic)", status="repair_completed")
            self.db.update("pipes", "asset_id", mr["asset_id"], {"status": "repaired"})
        if mr["closure_state"] == "closed":
            if self._reopen_in_progress(mr):
                return {"request_id": request_id, "status": self._mr(request_id)["status"]}
            return self.request_reopen(request_id, "repair completed")
        self._close_out(mr)
        return {"request_id": request_id, "status": "completed"}

    def request_reopen(self, request_id: str, reason: str) -> dict:
        mr = self._mr(request_id)
        status = "reopen_requested" if self._repair_recorded(mr) else self._repair_status(mr)
        self._set(request_id, f"reopen requested ({reason})", status=status)
        return self.adapter.send_task(source="W4", key="transportation.road.reopen.request",
                                      payload={"segment_id": mr["segment_id"], "reason": reason,
                                               "observed_at": clock.iso(), "evidence_ref": request_id},
                                      correlation_id=mr["correlation_id"], incident_id=mr["incident_id"],
                                      context={"request_id": request_id, "road_state_version": mr["road_state_version"]})

    def on_reopen_update(self, task: dict, env: dict | None) -> None:
        context = task["context"] or {}
        rid = context.get("request_id")
        if not rid or task["state"] == "accepted":
            return
        mr = self._mr(rid)
        if (mr["closure_state"] != "closed"
                or context.get("road_state_version", mr["road_state_version"]) != mr["road_state_version"]):
            return
        repaired = self._repair_recorded(mr)
        if task["state"] == "completed":
            status = "reopen_approved" if repaired else self._repair_status(mr)
            self._set(rid, f"T2 approved reopening v{env['payload']['road_state_version']}", status=status)
        else:
            status = "reopen_" + task["state"] if repaired else self._repair_status(mr)
            reason_code = task["reason_code"] if repaired else mr["reason_code"]
            self._set(rid, f"reopen {task['state']} ({task['reason_code']})", status=status, reason_code=reason_code)

    def on_road_reopened(self, env: dict) -> None:
        p = env["payload"]
        seg = self.world.segment(p["segment_id"])
        if seg and seg["road_state_version"] and p["road_state_version"] <= seg["road_state_version"]:
            self.decide("IGNORED", f"stale road.reopened v{p['road_state_version']} for {p['segment_id']}")
            return
        self.db.update("road_segments", "segment_id", p["segment_id"], {
            "state": "open", "road_state_version": p["road_state_version"], "approval_ref": p["approval_ref"],
            "effective_from": p["effective_from"], "effective_until": None})
        for mr in self.db.all("SELECT * FROM maintenance_requests WHERE segment_id=? AND status NOT IN ('completed')",
                              (p["segment_id"],)):
            repaired = self._repair_recorded(mr)
            self._set(mr["request_id"], f"T2 published road.reopened v{p['road_state_version']}", closure_state="reopened",
                      road_state_version=p["road_state_version"], status=mr["status"] if repaired else self._repair_status(mr))
            if repaired:
                self._close_out(mr)

    def _close_out(self, mr: dict) -> None:
        self._set(mr["request_id"], "maintenance closed out", status="completed")
        self.world.set_incident_status(mr["incident_id"], "resolved")
        self.db.update("pipes", "asset_id", mr["asset_id"], {"status": "normal"})
        self.handoff("W5", "Repair complete - service restoration", {"zone_id": mr["zone_id"], "request_id": mr["request_id"],
                                                                     "service_state": "normal", "restoration_eta": None},
                     mr["correlation_id"], mr["incident_id"])

    def check_closure_expiry(self) -> list[str]:
        """Request reopening for approved closures whose effective_until has passed."""
        out = []
        for mr in self.db.all("SELECT * FROM maintenance_requests WHERE closure_state='closed' AND status!='completed'"):
            if (mr["effective_until"] and parse_time(mr["effective_until"]) <= clock.now()
                    and not self._reopen_in_progress(mr)):
                self.request_reopen(mr["request_id"], "closure expired")
                out.append(mr["request_id"])
        return out
