"""FastAPI application for the Water Management module."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from secrets import compare_digest
from typing import Annotated, Any, Optional

from fastapi import APIRouter, FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from . import contracts as K
from .clock import clock
from .config import settings
from .integration.adapter import Rejection
from .integration.transports import HubTransport
from .scenario_cases import ScenarioCase, run_scenario_case
from .scenarios import SCENARIOS, run_scenario, simulate_repair
from .service import WaterService

FRONTEND = Path(__file__).resolve().parent.parent / "frontend"


def integration_error(status_code: int, code: str, message: str, message_id: str | None = None,
                      **fields) -> JSONResponse:
    error = {"code": code, "message": message, "details": {}}
    if message_id:
        error["message_id"] = message_id
    return JSONResponse({**fields, "error": error}, status_code)


def matches_key(provided: str | None, expected: str) -> bool:
    return provided is not None and compare_digest(provided.encode(), expected.encode())


class RouteRetry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_task_id: str = Field(min_length=1, max_length=128)


class SensorObservation(BaseModel):
    observed_at: Optional[str] = None
    observation_id: Optional[str] = Field(default=None, min_length=1, max_length=128)


class PressureFlowIn(SensorObservation):
    asset_id: str
    pressure_kpa: float = Field(strict=True, allow_inf_nan=False)
    flow_lps: float = Field(strict=True, allow_inf_nan=False)


class QualityIn(SensorObservation):
    asset_id: str
    values: dict[str, Annotated[float, Field(strict=True, allow_inf_nan=False)]]


class HydrantIn(BaseModel):
    model_config = {"extra": "forbid"}
    hydrant_id: str
    pressure_kpa: float = Field(ge=0, strict=True, allow_inf_nan=False)


class AvailabilityIn(BaseModel):
    zone_id: str
    available_m3: Optional[Annotated[float, Field(ge=0, strict=True, allow_inf_nan=False)]] = None


class ZoneIn(BaseModel):
    zone_id: str


class PumpIn(BaseModel):
    required_kw: float = Field(gt=0)


class PolicyIn(BaseModel):
    values: dict[str, Any]


class SupplyIn(BaseModel):
    available_kw: Optional[Annotated[float, Field(ge=0, strict=True, allow_inf_nan=False)]] = None
    supply_state: str = "available"
    valid_minutes: int = 10
    observed_offset_minutes: int = 0


class HydrantAssessIn(BaseModel):
    lat: float
    lon: float
    radius_m: float


class IrrigationAssessIn(BaseModel):
    zone_id: str
    required_m3: float


class ReportReviewIn(BaseModel):
    report_id: str
    zone_id: str
    source_ref: str
    category: str = "drainage"


class ScenarioCaseRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def validate_case(request: Request):
            try:
                return await handler(request)
            except RequestValidationError as exc:
                # Invalid inputs can include non-finite numbers that cannot be echoed in JSON.
                errors = [{"type": error["type"], "loc": error["loc"], "msg": error["msg"]} for error in exc.errors()]
                return JSONResponse({"detail": errors}, status_code=422)

        return validate_case


def create_app(service: WaterService | None = None) -> FastAPI:
    svc = service or WaterService()
    def retry_mock_work():
        with svc.lock:
            svc.adapter.work.resume()

    async def mock_worker():
        while True:
            await asyncio.sleep(2)
            await run_in_threadpool(retry_mock_work)

    @asynccontextmanager
    async def lifespan(_app):
        svc.start()
        worker = asyncio.create_task(mock_worker()) if svc.mode == "mock" else None
        try:
            yield
        finally:
            if worker:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
            if isinstance(svc.transport, HubTransport):
                svc.transport.stop()

    app = FastAPI(title="Smart City - Water Management Module", version="0.1.0", lifespan=lifespan,
                  description="Five Water agents (W1-W5) and the V3.0 cross-sector contracts. Simulation only.")
    app.state.svc = svc

    @app.exception_handler(Rejection)
    async def integration_rejection(_request: Request, exc: Rejection):
        return integration_error(exc.http_status, exc.reason_code, exc.detail)

    def guard(fn, *a, **kw):
        with svc.lock:
            try:
                return fn(*a, **kw)
            except Rejection as r:
                if svc.mode == "hub" and r.http_status == 503:
                    raise
                raise HTTPException(r.http_status, {"error": r.reason_code, "detail": r.detail})
            except (ValueError, KeyError) as e:
                raise HTTPException(400, {"error": "INVALID_INPUT", "detail": str(e)})

    # -------------------------------------------------------------- platform contract
    @app.get("/health", tags=["platform"], responses={503: {"description": "Module unavailable"}})
    def health():
        report = svc.health()
        if report["status"] == "ok":
            return report
        return integration_error(503, "SERVICE_UNAVAILABLE", "The Water module is not ready.", **report)

    @app.post("/v1/events", tags=["platform"], status_code=202)
    async def inbound(request: Request, x_api_key: Optional[str] = Header(default=None)):
        """Legacy envelope receiver with the existing response format."""
        transport = svc.transport
        if isinstance(transport, HubTransport):
            keys = [key for key in settings.inbound_api_keys
                    if key not in ("dev-water-key", transport.api_key, settings.hub_webhook_api_key)]
        else:
            keys = settings.inbound_api_keys
        if not any(matches_key(x_api_key, key) for key in keys):
            return JSONResponse({"accepted": False, "error": "UNAUTHORIZED", "detail": "invalid X-API-Key"}, 401)
        try:
            env = await request.json()
        except Exception:
            return JSONResponse({"accepted": False, "error": "INVALID_INPUT", "detail": "body is not JSON"}, 400)
        if isinstance(transport, HubTransport):
            receipt = await run_in_threadpool(transport.receive, env, origin="webhook")
        else:
            with svc.lock:
                receipt = svc.adapter.receive(env, origin="webhook")
        return JSONResponse(receipt, receipt["http_status"])

    @app.post("/v1/webhook", tags=["platform"])
    async def webhook(request: Request, x_api_key: Optional[str] = Header(default=None)):
        """Optionally receive scoped Hub deliveries with the V3.0 receipt."""
        transport = svc.transport
        key = settings.hub_webhook_api_key
        if (not isinstance(transport, HubTransport) or not key
                or key in ("dev-water-key", transport.api_key) or key in settings.inbound_api_keys):
            return integration_error(404, "NOT_FOUND", "Hub webhook delivery is disabled.")
        if not matches_key(x_api_key, key):
            return integration_error(401, "UNAUTHORIZED", "Invalid webhook delivery key.")
        try:
            env = await request.json()
        except ValueError:
            return integration_error(400, "INVALID_MESSAGE", "The request body must be JSON.")
        receipt = await run_in_threadpool(transport.receive, env, origin="webhook")
        if receipt["accepted"]:
            return {"message_id": receipt["message_id"], "received": True}
        message_id = env.get("message_id") if isinstance(env, dict) else None
        status = receipt["http_status"]
        if status in (400, 422):
            code = "INVALID_MESSAGE"
            status = 400
        else:
            code = receipt["error"]
        return integration_error(status, code, receipt["detail"],
                                 message_id if isinstance(message_id, str) else None)

    # -------------------------------------------------------------- read models
    @app.get("/api/state", tags=["dashboard"])
    def state():
        with svc.lock:
            return svc.snapshot()

    @app.get("/api/agents", tags=["agents"])
    def agents():
        with svc.lock:
            return [a.describe() for a in svc.agents.values()]

    @app.get("/api/agents/{agent_id}", tags=["agents"])
    def agent(agent_id: str):
        short = K.WIRE_TO_SHORT.get(agent_id, agent_id)
        if short not in svc.agents:
            raise HTTPException(404, "unknown agent")
        with svc.lock:
            a = svc.agents[short]
            return {**a.describe(),
                    "activity": svc.db.all("SELECT * FROM agent_activity WHERE agent_id=? OR counterpart=? ORDER BY seq DESC LIMIT 50",
                                           (a.wire_id, a.wire_id)),
                    "decisions": svc.db.all("SELECT * FROM decisions WHERE agent_id=? ORDER BY seq DESC LIMIT 50", (a.wire_id,))}

    @app.get("/api/messages", tags=["logs"])
    def messages(since: int = 0, limit: int = Query(200, le=1000), channel: Optional[str] = None):
        sql = "SELECT * FROM messages WHERE seq>?"
        params: list = [since]
        if channel:
            sql += " AND channel=?"
            params.append(channel)
        with svc.lock:
            rows = svc.db.all(sql + " ORDER BY seq DESC LIMIT ?", [*params, limit])
            if isinstance(svc.transport, HubTransport):
                svc.transport.add_event_delivery_status(rows)
            return rows

    @app.get("/api/activity", tags=["logs"])
    def activity(limit: int = Query(100, le=500)):
        with svc.lock:
            return {"activity": svc.db.all("SELECT * FROM agent_activity ORDER BY seq DESC LIMIT ?", (limit,)),
                    "decisions": svc.db.all("SELECT * FROM decisions ORDER BY seq DESC LIMIT ?", (limit,))}

    @app.get("/api/tasks", tags=["logs"])
    def tasks():
        with svc.lock:
            return svc.db.all("SELECT task_id, relationship_id, task_type, role, water_agent, counterpart, state, reason_code, "
                              "correlation_id, incident_id, created_at, updated_at, resolution_status "
                              "FROM tasks ORDER BY created_at DESC")

    @app.post("/api/tasks/sweep", tags=["logs"])
    def sweep():
        return {"timed_out": [t["task_id"] for t in guard(svc.adapter.sweep_timeouts)]}

    @app.get("/api/workflows/unresolved", tags=["logs"])
    def unresolved_work():
        with svc.lock:
            return svc.adapter.work.unresolved()

    @app.get("/api/incidents", tags=["dashboard"])
    def incidents():
        with svc.lock:
            return svc.db.all("SELECT * FROM incidents ORDER BY created_at DESC")

    @app.get("/api/integrations", tags=["integration"])
    def integrations():
        with svc.lock:
            return {"mode": svc.mode, "links": svc.integration_links(),
                    "scenario_runs": svc.db.all("SELECT run_id, scenario_id, variant, passed, finished_at, mode, checks "
                                                "FROM scenario_runs ORDER BY finished_at DESC LIMIT 50"),
                    "relationships": K.RELATIONSHIPS}

    @app.get("/api/contracts", tags=["integration"])
    def contracts_():
        return {"schema_version": K.SCHEMA_VERSION, "agents": K.WATER_AGENTS,
                "links": [vars(link) for link in K.LINKS],
                "contracts": {link.key: K.contract(link.key) for link in K.LINKS}}

    # -------------------------------------------------------------- sensors (synthetic)
    @app.post("/api/sensors/pressure-flow", tags=["W1 pressure-flow"])
    def pressure_flow(body: PressureFlowIn):
        return guard(svc.w1.ingest, body.asset_id, body.pressure_kpa, body.flow_lps, body.observed_at, body.observation_id)

    @app.post("/api/sensors/quality", tags=["W2 water-quality"])
    def quality(body: QualityIn):
        return guard(svc.w2.ingest, body.asset_id, body.values, body.observed_at, body.observation_id)

    @app.post("/api/sensors/hydrant", tags=["W1 pressure-flow"])
    def hydrant(body: HydrantIn):
        return guard(svc.world.record_hydrant_pressure, body.hydrant_id, body.pressure_kpa)

    # -------------------------------------------------------------- W3
    @app.post("/api/w3/irrigation-availability", tags=["W3 distribution-load"])
    def availability(body: AvailabilityIn):
        if "available_m3" not in body.model_fields_set:
            return guard(svc.w3.publish_irrigation_availability, body.zone_id)
        return guard(svc.w3.set_availability, body.zone_id, body.available_m3)

    @app.post("/api/w3/consumption-summary", tags=["W3 distribution-load"])
    def consumption(body: ZoneIn):
        return guard(svc.w3.publish_consumption_summary, body.zone_id)

    @app.post("/api/w3/pump-capacity", tags=["W3 distribution-load"])
    def pump(body: PumpIn):
        import uuid
        return guard(svc.w3.request_pump_capacity, body.required_kw, str(uuid.uuid4()))

    # -------------------------------------------------------------- W4
    @app.get("/api/maintenance", tags=["W4 maintenance-dispatch"])
    def maintenance():
        with svc.lock:
            return svc.w4.requests()

    @app.get("/api/maintenance/{request_id}/recovery", tags=["W4 maintenance-dispatch"])
    def recovery(request_id: str):
        return guard(svc.w4.recovery, request_id)

    @app.post("/api/maintenance/{request_id}/retry-route", tags=["W4 maintenance-dispatch"])
    def retry_route(request_id: str, body: RouteRetry, x_api_key: Optional[str] = Header(default=None)):
        key = settings.operator_key
        if (not key.strip() or not key.isascii() or not (x_api_key or "").isascii()
                or key in settings.inbound_api_keys or key == getattr(svc.transport, "api_key", None)
                or key in (settings.hub_api_key, settings.hub_webhook_api_key, "dev-water-key")
                or not matches_key(x_api_key, key)):
            raise HTTPException(403, "A separate local maintenance operator key is required.")
        return guard(svc.w4.retry_route, request_id, body.expected_task_id)

    @app.post("/api/maintenance/{request_id}/complete", tags=["W4 maintenance-dispatch"])
    def complete(request_id: str):
        with svc.lock:
            guard(simulate_repair, svc, request_id)
            return svc.w4._mr(request_id)

    @app.post("/api/maintenance/{request_id}/request-closure", tags=["W4 maintenance-dispatch"])
    def reclose(request_id: str, evidence: bool = True):
        guard(svc.w4.request_closure, request_id, evidence)
        return svc.w4._mr(request_id)

    @app.post("/api/maintenance/check-expiry", tags=["W4 maintenance-dispatch"])
    def expiry():
        return {"reopen_requested": guard(svc.w4.check_closure_expiry)}

    # -------------------------------------------------------------- W5 citizen portal
    @app.post("/api/citizen/reports", tags=["W5 citizen-support"], status_code=201)
    def submit(body: dict):
        return guard(svc.w5.submit_report, body)

    @app.get("/api/citizen/reports", tags=["W5 citizen-support"])
    def list_reports(origin: Optional[str] = None):
        with svc.lock:
            return svc.w5.reports(origin)

    @app.get("/api/citizen/reports/{report_id}", tags=["W5 citizen-support"])
    def get_report(report_id: str):
        with svc.lock:
            r = svc.db.one("SELECT * FROM reports WHERE report_id=?", (report_id,))
        if not r:
            raise HTTPException(404, "unknown report")
        return r

    @app.get("/api/citizen/status", tags=["W5 citizen-support"])
    def public_status():
        with svc.lock:
            return svc.w5.public_status()

    # -------------------------------------------------------------- simulation
    @app.get("/api/scenarios", tags=["simulation"])
    def scenarios():
        with svc.lock:
            last = {r["scenario_id"] + ":" + r["variant"]: r for r in svc.db.all(
                "SELECT scenario_id, variant, passed, finished_at FROM scenario_runs ORDER BY finished_at")}
        return [{"scenario_id": k, **v, "last_positive": last.get(k + ":positive"), "last_negative": last.get(k + ":negative")}
                for k, v in SCENARIOS.items()]

    @app.post("/api/scenarios/{scenario_id}/run", tags=["simulation"])
    def run(scenario_id: str, variant: str = "positive"):
        mock_only("Built-in scenarios require local mock mode.")
        try:
            return run_scenario(svc, scenario_id, variant)
        except KeyError:
            raise HTTPException(404, "unknown scenario")
        except ValueError as e:
            raise HTTPException(400, str(e))

    case_router = APIRouter(route_class=ScenarioCaseRoute, tags=["simulation"])

    @case_router.post("/api/scenario-cases/run")
    def run_case(body: ScenarioCase):
        return guard(run_scenario_case, svc, body)

    app.include_router(case_router)

    @app.post("/api/simulation/reset", tags=["simulation"])
    def reset():
        mock_only("Simulation reset requires local mock mode.")
        with svc.lock:
            clock.reset()
            svc.reset()
        return {"reset": True, "time": clock.iso()}

    # -------------------------------------------------------------- local partner mocks (mock mode only)
    def mock_only(detail: str = "partner mocks are disabled in hub mode"):
        if svc.mode != "mock":
            raise HTTPException(409, detail)

    @app.get("/api/mock/status", tags=["local mocks"])
    def mock_status():
        return {"mode": svc.mode, **svc.partners.status(),
                "inbox": svc.db.all("SELECT * FROM partner_inbox ORDER BY seq DESC LIMIT 50")}

    @app.post("/api/mock/policy", tags=["local mocks"])
    def mock_policy(body: PolicyIn):
        mock_only()
        with svc.lock:
            unknown = set(body.values) - set(svc.partners.policy)
            if unknown:
                raise HTTPException(400, f"unknown policy keys {sorted(unknown)}")
            if "E5.available_kw" in body.values:
                available = body.values["E5.available_kw"]
                if available is not None and (not K._is_num(available) or available < 0):
                    raise HTTPException(400, "E5.available_kw must be finite and nonnegative or null")
            if "E5.source_state" in body.values and body.values["E5.source_state"] not in (
                    "valid", "expired", "unknown", "unavailable"):
                raise HTTPException(400, "Unknown E5 source state")
            svc.partners.policy.update(body.values)
            return svc.partners.policy.copy()

    @app.post("/api/mock/e1/supply-status", tags=["local mocks"])
    def mock_e1(body: SupplyIn):
        mock_only()
        return guard(svc.partners.e1_publish_supply, **body.model_dump(exclude_unset=True))

    @app.post("/api/mock/c3/hydrant-assess", tags=["local mocks"])
    def mock_c3(body: HydrantAssessIn):
        mock_only()
        return guard(svc.partners.c3_hydrant_assess, {"lat": body.lat, "lon": body.lon}, body.radius_m)

    @app.post("/api/mock/a4/irrigation-assess", tags=["local mocks"])
    def mock_a4(body: IrrigationAssessIn):
        mock_only()
        return guard(svc.partners.a4_irrigation_assess, body.zone_id, body.required_m3)

    @app.post("/api/mock/b2/report-review", tags=["local mocks"])
    def mock_b2(body: ReportReviewIn):
        mock_only()
        return guard(svc.partners.b2_report_review, body.report_id, body.zone_id, body.source_ref, body.category)

    # -------------------------------------------------------------- frontend
    if FRONTEND.exists():
        app.mount("/static", StaticFiles(directory=FRONTEND), name="static")

        @app.get("/", include_in_schema=False)
        def index():
            return FileResponse(FRONTEND / "index.html")

    return app


app = create_app()
