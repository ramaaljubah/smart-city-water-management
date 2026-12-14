"""Validation and execution for versioned local simulation case files."""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from functools import partial
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from .clock import clock, parse_time
from .config import settings
from .integration.adapter import Rejection
from .scenarios import Run, water_road
from .service import WaterService


NO_ROUTE_EXPLANATION = "Transportation could not provide a valid repair route (NO_ROUTE). Crew dispatch is on hold."


def parse_case_time(value: object) -> datetime:
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)", value
    ):
        raise ValueError("simulation_time must be an ISO-8601 timestamp with seconds and a UTC offset")
    at = parse_time(value)
    try:
        local = at.astimezone(clock.now().tzinfo)
    except OverflowError as exc:
        raise ValueError("simulation_time is outside the city clock range") from exc
    # Seeding looks back three hours. The workflow also calculates future fixture and restoration times.
    lookahead = max(timedelta(hours=4), timedelta(minutes=settings.closure_window_minutes),
                    timedelta(seconds=settings.freshness_seconds))
    earliest = datetime.min.replace(tzinfo=local.tzinfo) + timedelta(hours=3)
    latest = datetime.max.replace(tzinfo=local.tzinfo) - lookahead
    if not earliest <= local <= latest:
        raise ValueError("simulation_time is outside the range supported by this case")
    return at


class CaseReading(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    asset_id: Literal["PIPE-DEMO-01"]
    pressure_kpa: float = Field(ge=0, le=2000)
    flow_lps: float = Field(ge=0, le=1000)


class CaseMockPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    closure: Literal["approve_with_evidence"] = Field(alias="T2.closure")
    route: Literal["ok", "no_route"] = Field(alias="T5.route")


class ScenarioCase(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    format_version: Literal["1.0"]
    scenario_id: Literal["SCN-water-road-01"]
    simulation_time: Annotated[datetime, BeforeValidator(parse_case_time)]
    mock_policy: CaseMockPolicy
    readings: list[CaseReading] = Field(min_length=2, max_length=2)


def run_scenario_case(svc: WaterService, case: ScenarioCase) -> dict:
    if svc.mode != "mock":
        raise Rejection("CONFLICT", "Scenario cases require local mock mode.", 409)

    readings = [(reading.asset_id, reading.pressure_kpa, reading.flow_lps) for reading in case.readings]
    expect_no_route = case.mock_policy.route == "no_route"
    variant = "route_unavailable" if expect_no_route else "route_available"
    runner = partial(water_road, readings=readings, expect_no_route=expect_no_route)
    with svc.lock:
        # Seed time-sensitive fixture readings using the same clock as the case.
        clock.freeze(case.simulation_time)
        svc.reset()
        svc.partners.policy.update(case.mock_policy.model_dump(by_alias=True))
        run = Run(svc, case.scenario_id, variant)
        result = run.execute(runner)
        # Keep the activity evidence with this run when a later run resets the database.
        message_details = svc.db.all("SELECT created_at, envelope FROM messages ORDER BY seq")
        for message, detail in zip(result["messages"], message_details, strict=True):
            payload = detail["envelope"].get("payload", {})
            message.update(at=detail["created_at"], summary=payload.get("summary"),
                           counterpart_agent_id=payload.get("counterpart_agent_id"),
                           reason_code=payload.get("reason_code"))
        notices = svc.db.all("SELECT source_agent, message, service_state, created_at FROM service_notices ORDER BY seq")
        maintenance = next(iter(svc.w4.requests()), None)
        no_route = (maintenance and maintenance["status"] == "route_unavailable"
                    and maintenance["reason_code"] == "NO_ROUTE")
        return {**result, "simulation_time": run.started, "maintenance": maintenance,
                "participating_agents": [short for short, agent in svc.agents.items() if agent.last_active_at is not None],
                "service_notices": notices, "explanation": NO_ROUTE_EXPLANATION if no_route else None}
