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
        if changes.get("closure_state") == "superseded":
            self.world.refresh_service(mr["zone_id"])
        self.mark("waiting" if status == "route_unavailable" else "active", f"{request_id}: {note}")

    def requests(self) -> list[dict]:
        self.apply_due_road_states()
        return self.db.all("SELECT * FROM maintenance_requests ORDER BY created_at DESC")

    def _latest_task(self, mr: dict, key: str) -> dict | None:
        return self.db.one("SELECT * FROM tasks WHERE role='requester' AND task_type=? AND incident_id=? "
                           "AND json_extract(context, '$.request_id')=? ORDER BY rowid DESC LIMIT 1",
                           (key, mr["incident_id"], mr["request_id"]))

    @staticmethod
    def _repair_recorded(mr: dict) -> bool:
        return any(
            isinstance(step, dict) and step.get("status") == "repair_completed"
            for step in (mr["timeline"] or [])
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
        if not task or task["state"] not in ("requested", "accepted", "in_progress", "waiting", "completed"):
            return False
        context = task["context"] or {}
        return (context.get("request_id") == mr["request_id"]
                and context.get("road_state_version", mr["road_state_version"]) == mr["road_state_version"])

    MAX_ASSESSMENTS = 4
    ROUTE = "transportation.route.plan"
    CLOSURE = "transportation.road.closure.request"
    REOPEN = "transportation.road.reopen.request"

    @staticmethod
    def _dispatched(mr):
        return any(step["status"] == "crew_en_route" for step in mr["timeline"] or [])

    def _active(self, mr):
        return mr["status"] != "completed" and bool(self.db.scalar(
            "SELECT 1 FROM incidents WHERE incident_id=? AND asset_id=? AND kind='leak' "
            "AND status NOT IN ('resolved','closed')", (mr["incident_id"], mr["asset_id"])))

    def _attempts(self, mr, key):
        return self.db.scalar("SELECT count(*) FROM tasks WHERE incident_id=? AND task_type=? "
                              "AND json_extract(context,'$.request_id')=?",
                              (mr["incident_id"], key, mr["request_id"]))

    def _version(self, mr):
        if not mr["segment_id"]:
            return self.db.scalar("SELECT MAX(road_state_version) FROM road_segments")
        road = self.world.segment(mr["segment_id"])
        # T5 can plan ahead of road.closed. Dispatch still requires the exact publication.
        return max(road["road_state_version"], mr["road_state_version"] or 0)

    def _closure_hold(self, mr):
        if not mr["segment_id"]:
            return None
        if mr["closure_state"] in ("reopened", "superseded"):
            return "Road changed. A current T2 closure approval and publication are required."
        if mr["effective_until"] and parse_time(mr["effective_until"]) <= clock.instant():
            return "Closure expired. Reconcile the T2 road state."
        if mr["closure_state"] != "closed" or not self._matching_closure(mr):
            return "Waiting for matching effective T2 road.closed evidence."
        if self._reopen_in_progress(mr):
            return "T2 reopening pending."
        return None

    def _closure_eligible(self, mr):
        if (not mr["segment_id"] or not self._active(mr) or self._dispatched(mr)
                or self._repair_recorded(mr) or self._attempts(mr, self.CLOSURE) >= self.MAX_ASSESSMENTS
                or self._attempts(mr, self.ROUTE) >= self.MAX_ASSESSMENTS
                or getattr(self.adapter.transport, "road_reconciliation_blocked", False)):
            return False
        road = self.world.segment(mr["segment_id"])
        if not road or road["state"] != "open" or self.db.scalar(
                "SELECT 1 FROM pending_road_states WHERE segment_id=?", (mr["segment_id"],)):
            return False
        if mr["status"] in ("assessing", "closure_rejected", "closure_failed", "closure_cancelled",
                            "closure_timeout", "closure_stale_result"):
            return True
        return mr["closure_state"] in ("reopened", "superseded") or (
            mr["closure_state"] == "requested" and mr["effective_until"] is not None
            and parse_time(mr["effective_until"]) <= clock.instant())

    def recovery(self, request_id: str) -> dict:
        self.apply_due_road_states()
        mr = self._mr(request_id)
        latest = self._latest_task(mr, self.ROUTE)
        remaining = max(0, self.MAX_ASSESSMENTS - self._attempts(mr, self.ROUTE))
        closure_hold = self._closure_hold(mr)
        if not self._active(mr):
            hold = "Maintenance or incident is closed."
        elif getattr(self.adapter.transport, "road_reconciliation_blocked", False):
            hold = "Waiting for the full Hub road batch."
        elif self._repair_recorded(mr):
            hold = "Repair recorded. Awaiting matching T2 reopening evidence."
        elif self._dispatched(mr):
            if mr["reason_code"] == "STALE_DATA" or closure_hold:
                hold = "Dispatched assignment needs reconciliation. " + (closure_hold or "Road version changed.")
            else:
                hold = "Crew already dispatched."
        elif not remaining:
            hold = "Route assessment limit reached. Operator reconciliation required."
        elif mr["status"].startswith("closure_") and mr["status"] != "closure_approved":
            hold = "Closure review: " + (mr["reason_code"] or mr["status"])
        elif closure_hold:
            hold = closure_hold
        elif mr["status"] != "route_unavailable" or not latest:
            hold = "No failed route to retry: " + mr["status"]
        else:
            hold = None
        return {"request_id": request_id, "status": mr["status"], "reason_code": mr["reason_code"],
                "route_retry_eligible": hold is None, "hold_reason": hold or mr["reason_code"],
                "expected_task_id": latest["task_id"] if latest else None, "remaining_assessments": remaining,
                "road_state_version": self.world.segment(mr["segment_id"])["road_state_version"]
                if mr["segment_id"] else self._version(mr), "closure_retry_eligible": self._closure_eligible(mr)}

    def retry_route(self, request_id: str, expected_task_id: str) -> dict:
        # Commit due road evidence even if the operator token was superseded.
        self.apply_due_road_states()
        with self.db.transaction():
            info = self.recovery(request_id)
            if not info["route_retry_eligible"] or expected_task_id != info["expected_task_id"]:
                raise Rejection("CONFLICT", info["hold_reason"] if not info["route_retry_eligible"]
                                else "Route assessment already superseded.", 409)
            mr = self._mr(request_id)
            approval = self._matching_closure(mr) if mr["segment_id"] else None
            self._request_route(request_id, approval["task_id"] if approval else None)
            return self.recovery(request_id)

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
            if self._closure_eligible(self._mr(request_id)):
                self.request_closure(request_id, evidence=True)
            else:
                self._set(request_id, "HOLD: reconcile existing road evidence before closure review",
                          reason_code="CONFLICT")
        else:
            self._request_route(request_id)

    # ---------------------------------------------------------------- R03 closure
    def request_closure(self, request_id: str, evidence: bool = True, minutes: int | None = None) -> dict:
        self.apply_due_road_states()
        with self.db.transaction():
            mr = self._mr(request_id)
            if not self._closure_eligible(mr):
                raise Rejection("CONFLICT", "Closure review is not eligible for this maintenance state.", 409)
            return self._send_closure(mr, evidence, minutes)

    def _send_closure(self, mr, evidence, minutes):
        request_id = mr["request_id"]
        now = clock.now()
        duration = settings.closure_window_minutes if minutes is None else minutes
        if duration <= 0:
            raise Rejection("INVALID_INPUT", "Road closure needs a positive duration.")
        payload = {"segment_id": mr["segment_id"], "effective_from": clock.iso(now),
                   "effective_until": clock.iso(now + timedelta(minutes=duration)),
                   "reason": f"water main repair {mr['asset_id']} ({mr['incident_id']})"}
        if evidence:
            payload["evidence_ref"] = mr["incident_id"]
        self._set(request_id, f"closure review requested for {mr['segment_id']}", status="closure_requested",
                  closure_state="requested", route=None, approval_ref=None, effective_until=None,
                  road_state_version=None, reason_code=None)
        return self.adapter.send_task(source="W4", key="transportation.road.closure.request", payload=payload,
                                      correlation_id=mr["correlation_id"], incident_id=mr["incident_id"],
                                      context={"request_id": request_id})

    def on_closure_update(self, task: dict, env: dict | None) -> None:
        rid = (task["context"] or {}).get("request_id")
        if not rid:
            return
        mr = self._mr(rid)
        latest = self._latest_task(mr, "transportation.road.closure.request")
        if (not latest or latest["task_id"] != task["task_id"] or not self._active(mr)
                or mr["status"] not in ("closure_requested", "closure_under_review")):
            return
        if task["state"] == "accepted":
            self._set(rid, "T2 accepted closure review", status="closure_under_review")
        elif task["state"] == "rejected":
            self._set(rid, f"T2 rejected closure ({task['reason_code']}) - no route requested", status="closure_rejected",
                      closure_state="rejected", reason_code=task["reason_code"])
            self.decide("HOLD", f"{rid}: closure rejected ({task['reason_code']}); no dependent action",
                        correlation_id=task["correlation_id"], incident_id=task["incident_id"], publish=True)
        elif task["state"] in ("timeout", "failed", "cancelled", "stale_result"):
            self._set(rid, f"closure task {task['state']}", status="closure_" + task["state"], reason_code=task["reason_code"])
        elif task["state"] == "completed":
            p = env["payload"]
            self._set(rid, f"T2 approved closure {p['approval_ref']} v{p['road_state_version']}", status="closure_approved",
                      approval_ref=p["approval_ref"], road_state_version=p["road_state_version"],
                      effective_until=p["effective_until"])
            self._sync_closure(rid)
            road = self.world.segment(mr["segment_id"])
            if road["road_state_version"] > p["road_state_version"]:
                self._set(rid, "HOLD: approval superseded before routing", status="route_unavailable",
                          closure_state="superseded", reason_code="STALE_DATA")
                return
            if parse_time(p["effective_until"]) <= clock.instant():
                self._hold_route(rid, "T2 approval expired before routing")
                return
            self._request_route(rid, closure_task_id=task["task_id"])

    def on_road_closed(self, env: dict) -> None:
        self._receive_road_state(env)

    def _receive_road_state(self, env: dict) -> None:
        p = env["payload"]
        segment_id, version = p["segment_id"], p["road_state_version"]
        with self.db.transaction():
            seg = self.world.segment(segment_id)
            if (not seg or version <= seg["road_state_version"] or self.db.scalar(
                    "SELECT 1 FROM pending_road_states WHERE segment_id=? AND road_state_version=?", (segment_id, version))):
                self.decide("IGNORED", f"Old or duplicate T2 road state v{version} for {segment_id}")
                return
            self.db.insert("pending_road_states", {"segment_id": segment_id, "road_state_version": version,
                                                   "envelope": env})
            self.apply_due_road_states()

    def apply_due_road_states(self) -> None:
        now = clock.instant()
        with self.db.transaction():
            if getattr(self.adapter.transport, "road_reconciliation_blocked", False):
                return
            due = {}
            for row in self.db.all("SELECT * FROM pending_road_states ORDER BY road_state_version"):
                env = row["envelope"]
                if parse_time(env["payload"]["effective_from"]) <= now:
                    due[row["segment_id"]] = env
            # Apply only the newest effective version for a segment on catch-up.
            for segment_id, env in due.items():
                self._apply_road_state(env)
                self.db.conn.execute("DELETE FROM pending_road_states WHERE segment_id=? AND road_state_version<=?",
                                     (segment_id, env["payload"]["road_state_version"]))
            if due:
                for mr in self.db.all("SELECT * FROM maintenance_requests WHERE status!='completed'"):
                    if not mr["segment_id"] or mr["segment_id"] in due:
                        self._reassess(mr)
            for mr in self.db.all("SELECT request_id FROM maintenance_requests WHERE status='route_assigned'"):
                self._try_dispatch(mr["request_id"])

    def _reassess(self, mr):
        if not self._active(mr) or self._repair_recorded(mr):
            return
        last = self._latest_task(mr, self.ROUTE)
        if not last:
            return
        version = self._version(mr)
        planned = last["context"].get("road_state_version", (mr["route"] or {}).get("road_state_version"))
        if planned is None:
            # Existing Task 2.1-2.3 route tasks recorded only the closure task ID.
            prior = self.db.one("SELECT result FROM tasks WHERE task_id=?", (last["context"].get("closure_task_id"),))
            planned = prior["result"]["payload"]["road_state_version"] if prior and prior["result"] else None
        if planned is None or version <= planned:
            return
        rid = mr["request_id"]
        if self._dispatched(mr):
            # Keep the assignment and its audit trail. No implicit cancellation or second crew.
            self._set(rid, f"HOLD: dispatched route superseded by road v{version}. Reconcile crew.",
                      reason_code="STALE_DATA")
            self.world.refresh_service(mr["zone_id"])
            return
        if mr["status"] not in ("route_requested", "route_assigned", "route_unavailable"):
            return
        road = self.world.segment(mr["segment_id"]) if mr["segment_id"] else None
        if road and (road["state"] == "open" or parse_time(road["effective_until"]) <= clock.instant()
                     or (mr["effective_until"] and parse_time(mr["effective_until"]) <= clock.instant())):
            # Reopening invalidates the work window. Require a new closure before routing.
            if mr["status"] == "route_assigned":
                self._hold_route(rid, "Road reopened or closure expired before dispatch")
            return
        if self._attempts(mr, self.ROUTE) >= self.MAX_ASSESSMENTS:
            self._hold_route(rid, "Route assessment limit reached")
            return
        self._request_route(rid, last["context"].get("closure_task_id"))

    def _hold_route(self, rid, reason):
        self._set(rid, "HOLD: " + reason, status="route_unavailable", route=None, reason_code="STALE_DATA")

    def _apply_road_state(self, env: dict) -> None:
        p = env["payload"]
        seg = self.world.segment(p["segment_id"])
        if not seg or p["road_state_version"] <= seg["road_state_version"]:
            return
        closed = env["event_type"] == "transportation.road.closed"
        self.db.update("road_segments", "segment_id", p["segment_id"], {
            "state": "closed" if closed else "open", "road_state_version": p["road_state_version"],
            "approval_ref": p["approval_ref"], "effective_from": p["effective_from"],
            "effective_until": p.get("effective_until")})
        for mr in self.db.all("SELECT * FROM maintenance_requests WHERE segment_id=? AND status NOT IN ('completed')",
                              (p["segment_id"],)):
            if not self._active(mr):
                continue
            rid = mr["request_id"]
            if closed:
                self._sync_closure(rid)
            elif self._reopening_applies(mr, p):
                repaired = self._repair_recorded(mr)
                self._set(rid, f"T2 published road.reopened v{p['road_state_version']}", closure_state="reopened",
                          road_state_version=p["road_state_version"], status=mr["status"] if repaired else self._repair_status(mr))
                if repaired:
                    self._close_out(mr)

    def _reopening_applies(self, mr: dict, road: dict) -> bool:
        if mr["closure_state"] in ("closed", "superseded"):
            return mr["approval_ref"] == road["approval_ref"] and road["road_state_version"] > mr["road_state_version"]
        # A newer reopening can supersede a confirmed approval before W4 ever applies its closure.
        if (mr["closure_state"] != "requested" or mr["approval_ref"] != road["approval_ref"]
                or mr["road_state_version"] is None or mr["road_state_version"] >= road["road_state_version"]):
            return False
        approval = self._latest_task(mr, "transportation.road.closure.request")
        return bool(approval and approval["state"] == "completed")

    def _matching_closure(self, mr: dict) -> dict | None:
        approval = self._latest_task(mr, "transportation.road.closure.request")
        if not approval or approval["state"] != "completed":
            return None
        p = approval["result"]["payload"]
        road = self.world.segment(mr["segment_id"])
        if (road and road["state"] == "closed" and p["segment_id"] == road["segment_id"]
                and approval["request"]["payload"].get("evidence_ref") == mr["incident_id"]
                and mr["approval_ref"] == p["approval_ref"] and mr["road_state_version"] == p["road_state_version"]
                and p["approval_ref"] == road["approval_ref"]
                and p["road_state_version"] == road["road_state_version"]
                and road["effective_from"] and road["effective_until"]
                and all(parse_time(p[field]) == parse_time(road[field]) for field in ("effective_from", "effective_until"))):
            return approval
        return None

    def _sync_closure(self, request_id: str) -> None:
        mr = self._mr(request_id)
        confirmed = self._matching_closure(mr) is not None
        if confirmed and mr["closure_state"] != "closed":
            self._set(request_id, f"T2 closure v{mr['road_state_version']} confirmed", closure_state="closed")
        elif not confirmed and mr["closure_state"] == "closed":
            self._set(request_id, "T2 replaced the confirmed closure", closure_state="superseded")

    # ---------------------------------------------------------------- R03 route
    def _request_route(self, request_id: str, closure_task_id: str | None = None) -> dict:
        mr = self._mr(request_id)
        depot = self.world.fx["depot"]["location"]
        payload = {"origin": depot, "destination": self.world.pipe_midpoint(mr["asset_id"]), "mode": "repair",
                   "purpose": f"water maintenance crew to {mr['asset_id']}"}
        if mr["segment_id"]:
            payload["avoid_segment_ids"] = [mr["segment_id"]]
        version = self._version(mr)
        self._set(request_id, f"repair route requested from T5 for road v{version}",
                  status="route_requested", route=None, reason_code=None)
        return self.adapter.send_task(source="W4", key="transportation.route.plan", payload=payload,
                                      correlation_id=mr["correlation_id"], incident_id=mr["incident_id"],
                                      context={"request_id": request_id, "closure_task_id": closure_task_id,
                                               "road_state_version": version})

    def on_route_update(self, task: dict, env: dict | None) -> None:
        rid = (task["context"] or {}).get("request_id")
        if not rid or task["state"] in ("accepted", "in_progress", "waiting"):
            return
        mr = self._mr(rid)
        latest = self._latest_task(mr, "transportation.route.plan")
        if (not latest or latest["task_id"] != task["task_id"] or mr["status"] != "route_requested"
                or not self._active(mr) or self._dispatched(mr)):
            return
        if task["state"] != "completed":
            self._set(rid, f"route task {task['state']} ({task['reason_code']})", status="route_unavailable",
                      reason_code=task["reason_code"])
            self.decide("HOLD", f"{rid}: no valid route ({task['reason_code']})", correlation_id=task["correlation_id"],
                        incident_id=task["incident_id"], publish=True)
            return
        p = env["payload"]
        planned = task["context"].get("road_state_version", self._version(mr))
        if (p["road_state_version"] != planned or planned != self._version(mr)
                or mr["closure_state"] in ("reopened", "superseded")):
            self._hold_route(rid, "T5 result does not match the current route assessment")
            return
        self._set(rid, f"T5 assigned route {p['route_id']}; awaiting dispatch eligibility",
                  status="route_assigned", route=p, reason_code=None)
        self.apply_due_road_states()

    def _try_dispatch(self, rid: str) -> None:
        mr = self._mr(rid)
        if mr["status"] != "route_assigned" or self._dispatched(mr) or not self._active(mr):
            return
        p = mr["route"]
        task = self._latest_task(mr, "transportation.route.plan")
        if not p or not task or task["state"] != "completed" or task["result"]["payload"] != p:
            return
        now = clock.instant()
        if p["road_state_version"] != self._version(mr):
            self._hold_route(rid, "Route version changed before dispatch")
            return
        if parse_time(p["valid_until"]) <= now:
            self._set(rid, "Assigned route expired before dispatch", status="route_unavailable",
                      route=None, reason_code="STALE_DATA")
            return
        if mr["segment_id"]:
            road = self.world.segment(mr["segment_id"])
            if (p["road_state_version"] < (mr["road_state_version"] or 0)
                    or (road and p["road_state_version"] < road["road_state_version"])
                    or (mr["effective_until"] and parse_time(mr["effective_until"]) <= now)):
                self._set(rid, "Assigned route or closure is stale before dispatch", status="route_unavailable",
                          route=None, reason_code="STALE_DATA")
                return
            approval = self._matching_closure(mr)
            if (mr["closure_state"] != "closed" or self._reopen_in_progress(mr) or not approval
                    or task["context"].get("closure_task_id") != approval["task_id"]
                    or p["road_state_version"] != road["road_state_version"]
                    or not parse_time(road["effective_from"]) <= now < parse_time(road["effective_until"])):
                return
        self._set(rid, f"crew route {p['route_id']} ETA {p['eta_s']} s (simulated dispatch)", status="crew_en_route",
                  route=p)
        self.handoff("W5", "Maintenance scheduled - crew en route",
                     {"zone_id": mr["zone_id"], "request_id": rid}, mr["correlation_id"], mr["incident_id"])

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

        if (not self._active(mr) or getattr(self.adapter.transport, "road_reconciliation_blocked", False)
                or mr["reason_code"] == "STALE_DATA"
                or (mr["segment_id"] and not self._matching_closure(mr))):
            raise Rejection("CONFLICT", "Dispatched crew needs road-state reconciliation.", 409)
        # A previously dispatched crew may report work while the expiry
        # request is in flight. It cannot restore service without T2 evidence.
        if (mr["effective_until"] and parse_time(mr["effective_until"]) <= clock.instant()
                and not self._reopen_in_progress(mr)):
            raise Rejection("CONFLICT", "Closure expired. Reconcile the road before recording repair.", 409)
        # The route validity window gates dispatch. The crew can finish later.
        task = self.db.one("SELECT state, context, result FROM tasks WHERE incident_id=? "
                           "AND task_type='transportation.route.plan' ORDER BY rowid DESC LIMIT 1",
                           (mr["incident_id"],))
        route = mr["route"]
        if (not isinstance(route, dict) or not route.get("route_id")
                or route.get("road_state_version") != self._version(mr)
                or not task or task["state"] != "completed"
                or (task["context"] or {}).get("request_id") != mr["request_id"]
                or (task["result"] or {}).get("payload") != route):
            raise Rejection("CONFLICT", "Repair requires a valid route assigned by T5.", 409)

    def complete_repair(self, request_id: str) -> dict:
        self.apply_due_road_states()
        mr = self._mr(request_id)
        if mr["status"] == "completed":
            if not self._repair_recorded(mr):
                raise Rejection("CONFLICT", "No repair completion evidence is recorded.", 409)
            return {"request_id": request_id, "status": "completed"}
        if not self._active(mr) or getattr(self.adapter.transport, "road_reconciliation_blocked", False):
            raise Rejection("CONFLICT", "Repair requires an active incident and reconciled road evidence.", 409)
        if not self._repair_recorded(mr):
            self._require_dispatch(mr)
            with self.db.transaction():
                self._set(request_id, "repair completed (synthetic)", status="repair_completed")
                # Invalidate pre-repair results even while T2 reopening is pending.
                self.db.insert("zone_distribution", {"zone_id": mr["zone_id"], "assessment_id": None,
                                                      "outcome": "pending"}, replace=True)
                self.world.refresh_service(mr["zone_id"])
            self.db.update("pipes", "asset_id", mr["asset_id"], {"status": "repaired"})
        if mr["closure_state"] == "superseded":
            return {"request_id": request_id, "status": mr["status"]}
        if mr["closure_state"] == "closed":
            if self._reopen_in_progress(mr):
                return {"request_id": request_id, "status": self._mr(request_id)["status"]}
            return self.request_reopen(request_id, "repair completed")
        if mr["segment_id"] and mr["closure_state"] != "reopened":
            raise Rejection("CONFLICT", "Missing T2 reopening evidence.", 409)
        self._close_out(mr)
        return {"request_id": request_id, "status": "completed"}

    def request_reopen(self, request_id: str, reason: str) -> dict:
        with self.db.transaction():
            return self._send_reopen(request_id, reason)

    def _send_reopen(self, request_id, reason):
        mr = self._mr(request_id)
        if not self._can_reopen(mr):
            raise Rejection("CONFLICT", "Reopening requires an eligible matching T2 closure.", 409)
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
        if not rid or task["state"] in ("accepted", "in_progress", "waiting"):
            return
        mr = self._mr(rid)
        latest = self._latest_task(mr, self.REOPEN)
        if (not latest or task["task_id"] != latest["task_id"] or not self._active(mr)
                or mr["closure_state"] != "closed"
                or context.get("road_state_version", mr["road_state_version"]) != mr["road_state_version"]):
            return
        repaired = self._repair_recorded(mr)
        if task["state"] == "completed":
            if (env["payload"]["approval_ref"] != mr["approval_ref"]
                    or env["payload"]["road_state_version"] <= mr["road_state_version"]):
                self._set(rid, "HOLD: mismatched T2 reopening result. Await road publication.", reason_code="CONFLICT")
                return
            status = "reopen_approved" if repaired else self._repair_status(mr)
            self._set(rid, f"T2 approved reopening v{env['payload']['road_state_version']}", status=status)
        else:
            status = "reopen_" + task["state"] if repaired else self._repair_status(mr)
            reason_code = task["reason_code"] if repaired else mr["reason_code"]
            self._set(rid, f"reopen {task['state']} ({task['reason_code']})", status=status, reason_code=reason_code)

    def on_road_reopened(self, env: dict) -> None:
        self._receive_road_state(env)

    def _close_out(self, mr: dict) -> None:
        with self.adapter.work.stage():
            self._set(mr["request_id"], "maintenance closed out", status="completed")
            self.world.set_incident_status(mr["incident_id"], "resolved")
            self.db.update("pipes", "asset_id", mr["asset_id"], {"status": "normal"})
            context = {"zone_id": mr["zone_id"], "request_id": mr["request_id"]}
            self.handoff("W3", "Repair complete - reassess distribution", context,
                         mr["correlation_id"], mr["incident_id"])
            remaining = (self.world.open_incident("leak", zone_id=mr["zone_id"])
                         or self.world.open_incident("quality", zone_id=mr["zone_id"]))
            summary = "Repair complete - zone service still affected" if remaining else "Repair complete - service restoration"
            self.handoff("W5", summary, context,
                         mr["correlation_id"], mr["incident_id"])

    def _can_reopen(self, mr):
        if (getattr(self.adapter.transport, "road_reconciliation_blocked", False)
                or not self._active(mr) or mr["closure_state"] != "closed" or not self._matching_closure(mr)
                or self._reopen_in_progress(mr) or self._attempts(mr, self.REOPEN) >= self.MAX_ASSESSMENTS):
            return False
        last = self._latest_task(mr, self.REOPEN)
        if last and last["context"]["road_state_version"] == mr["road_state_version"]:
            if clock.instant() < parse_time(last["updated_at"]) + timedelta(seconds=settings.task_timeout_seconds):
                return False
        return self._repair_recorded(mr) or parse_time(mr["effective_until"]) <= clock.instant()

    def check_closure_expiry(self) -> list[str]:
        """One idempotent reconciliation pass for the API or a future scheduler."""
        self.apply_due_road_states()
        out = []
        if getattr(self.adapter.transport, "road_reconciliation_blocked", False):
            return out
        now = clock.instant()
        for mr in self.db.all("SELECT * FROM maintenance_requests WHERE status!='completed'"):
            if not self._active(mr) or not mr["segment_id"]:
                continue
            if (mr["closure_state"] == "closed" and parse_time(mr["effective_until"]) <= now
                    and self._can_reopen(mr)):
                self.request_reopen(mr["request_id"], "closure expired")
                out.append(mr["request_id"])
                continue
            # A completed T2 task cannot substitute for a missing publication.
            # Record one visible hold per task. A delayed matching event still applies.
            if mr["closure_state"] == "requested":
                task = self._latest_task(mr, self.CLOSURE)
                event = "road.closed"
            elif mr["closure_state"] == "closed":
                task = self._latest_task(mr, self.REOPEN)
                event = "road.reopened"
            else:
                continue
            if not task or task["state"] != "completed":
                continue
            if event == "road.reopened" and task["context"].get("road_state_version") != mr["road_state_version"]:
                continue
            start = max(parse_time(task["updated_at"]),
                        parse_time(task["result"]["payload"].get("effective_from", task["updated_at"])))
            note = f"HOLD: missing T2 {event} for {task['task_id']}. Reconcile with Transportation."
            if (now >= start + timedelta(seconds=settings.task_timeout_seconds)
                    and not any(step["note"] == note for step in mr["timeline"])):
                self._set(mr["request_id"], note)
        return out
