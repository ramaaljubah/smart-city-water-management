"""V3.0 integration contracts for the Water Management module.

Field lists are loaded verbatim from ``contracts_v3.json`` (extracted from the
V3.0 payload catalog, which mirrors Shared Technical Reference §6).  Nothing in
this file adds or renames payload fields; it only *validates* them.
"""
from __future__ import annotations

import json
import math
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .clock import parse_time

_CATALOG = json.loads((Path(__file__).parent / "contracts_v3.json").read_text(encoding="utf-8"))["contracts"]

SCHEMA_VERSION = "3.0"
MODULE = "water"

# ---- Agent registry (exact wire IDs, Integration Pack 3.0 §1) -------------------------
WATER_AGENTS = {
    "W1": "water.pressure-flow",
    "W2": "water.water-quality",
    "W3": "water.distribution-load",
    "W4": "water.maintenance-dispatch",
    "W5": "water.citizen-support",
}
PARTNER_AGENTS = {
    "T2": ("transportation", "transportation.road-status"),
    "T5": ("transportation", "transportation.transportation-coordination"),
    "E1": ("energy", "energy.energy-monitoring"),
    "E5": ("energy", "energy.energy-optimization"),
    "A4": ("agriculture", "agriculture.resource-planning"),
    "ED1": ("education", "education.city-data"),
    "C1": ("emergency", "emergency.intake-assessment"),
    "C3": ("emergency", "emergency.crisis-coordination"),
    "B2": ("waste", "waste.citizen-reports"),
}
WIRE_TO_SHORT = {v: k for k, v in WATER_AGENTS.items()} | {v[1]: k for k, v in PARTNER_AGENTS.items()}


def module_of(short: str) -> str:
    if short in WATER_AGENTS:
        return MODULE
    if short == "platform":
        return "platform"
    return PARTNER_AGENTS[short][0]


def wire_of(short: str) -> str:
    return WATER_AGENTS.get(short) or PARTNER_AGENTS[short][1]


# ---- Water's links (Integration Pack 3.0 §3) -----------------------------------------
@dataclass(frozen=True)
class Link:
    relationship_id: str
    key: str
    sender: str      # short agent id
    receiver: str    # short agent id or "platform"
    kind: str        # task | event
    phase: int


LINKS: list[Link] = [
    Link("R03", "transportation.road.closure.request", "W4", "T2", "task", 1),
    Link("R03", "transportation.route.plan", "W4", "T5", "task", 1),
    Link("R03", "transportation.road.closed", "T2", "W4", "event", 1),
    Link("R03", "transportation.road.reopened", "T2", "W4", "event", 1),
    Link("R03", "transportation.road.reopen.request", "W4", "T2", "task", 1),
    Link("R22", "water.irrigation.availability", "W3", "A4", "event", 1),
    Link("R22", "water.irrigation.assess", "A4", "W3", "task", 2),
    Link("R14", "energy.supply.status", "E1", "W3", "event", 2),
    Link("R14", "energy.capacity.assess", "W3", "E5", "task", 2),
    Link("R19", "water.consumption.summary", "W3", "ED1", "event", 2),
    Link("R20", "water.incident.verified", "W1", "C1", "event", 2),
    Link("R20", "water.incident.verified", "W2", "C1", "event", 2),
    Link("R20", "water.quality.alert", "W2", "C1", "event", 2),
    Link("R20", "water.hydrant.assess", "C3", "W1", "task", 2),
    Link("R21", "water.report.review", "B2", "W5", "task", 2),
    Link("", "water.leak.detected", "W1", "platform", "event", 0),
]

RELATIONSHIPS = {
    "R03": {"partner": "Transportation and Mobility", "phase": "PHASE 1"},
    "R22": {"partner": "Agriculture and Food Security", "phase": "PHASE 1 (assess: PHASE 2)"},
    "R14": {"partner": "Energy", "phase": "PHASE 2"},
    "R19": {"partner": "Education", "phase": "PHASE 2"},
    "R20": {"partner": "Emergency and Crisis Response", "phase": "PHASE 2"},
    "R21": {"partner": "Waste Management", "phase": "PHASE 2"},
    "R09": {"partner": "Healthcare", "phase": "INDIRECT ONLY (via R20 -> R11)"},
}

MESSAGE_TYPES = {"event", "task_request", "task_ack", "task_status", "agent_activity"}
ACK_STATUSES = {"accepted", "rejected"}
PROGRESS_STATUSES = {"in_progress", "waiting"}
FAILURE_STATUSES = {"failed", "cancelled"}
RESULT_STATUSES = {"completed"} | PROGRESS_STATUSES | FAILURE_STATUSES
ACTIVITY_STATUSES = {"idle", "active", "processing", "waiting", "sending", "completed", "error", "offline"}
# Reason codes observed in the V3.0 reference examples.
REASON_CODES = {"APPROVAL_REQUIRED", "CONFLICT", "INVALID_INPUT", "NO_ROUTE", "REJECTED", "STALE_DATA",
                "SERVICE_UNAVAILABLE", "TIMEOUT", "INSUFFICIENT_CAPACITY"}


def find_link(key: str, sender: str, receiver: str | None = None) -> Link | None:
    for link in LINKS:
        if link.key == key and link.sender == sender and (receiver is None or link.receiver == receiver):
            return link
    return None


def contract(key: str) -> dict:
    return _CATALOG[key]


# ---- Field-type validation ------------------------------------------------------------
def _parse_fields(spec: str) -> list[tuple[str, str]]:
    out = []
    for part in spec.split(";"):
        part = part.strip()
        if part:
            name, typ = part.split(":")
            out.append((name.strip(), typ.strip()))
    return out


def fields(key: str, which: str) -> list[tuple[str, str]]:
    return _parse_fields(_CATALOG[key].get(which, ""))


def _is_num(v: Any) -> bool:
    return type(v) is int or (type(v) is float and math.isfinite(v))


def _check_point(v: Any) -> str | None:
    if not isinstance(v, dict) or v.keys() != {"lat", "lon"} or not _is_num(v.get("lat")) or not _is_num(v.get("lon")):
        return "must be a Point {lat:num, lon:num}"
    if not (-90 <= v["lat"] <= 90 and -180 <= v["lon"] <= 180):
        return "Point out of range"
    return None


TIME_PATTERN = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
UUID4_PATTERN = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-4[0-9a-fA-F]{3}-[89aAbB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}"
SCENARIO_PATTERN = r"SCN-[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*"
HUB_INCIDENT_PATTERN = r"INC-[0-9]{8}-[0-9]{4}"
RELATIONSHIP_PATTERN = r"R(?:0[1-9]|1[0-9]|2[0-8])"
ENUMS = {
    "supply_state": {"available", "limited", "unavailable", "unknown"},
    "backup_state": {"available", "unavailable", "unknown"},
    "capacity_state": {"available", "insufficient", "unknown"},
    "quality_state": {"safe", "unsafe", "unknown"},
    "data_kind": {"observed", "forecast"},
    "report_state": {"received", "verified", "rejected", "resolved"},
    "severity": {"critical", "major", "moderate", "minor", "info"},
    "mode": {"ambulance", "repair", "response", "collection", "delivery"},
}
QUALITY_UNITS = {"chlorine": "mg/L", "turbidity": "NTU", "ph": "pH"}
GEOGRAPHIC_EVENTS = {"transportation.road.closed", "transportation.road.reopened",
                     "water.leak.detected", "water.incident.verified", "water.quality.alert"}
INCIDENT_ALERTS = {"water.leak.detected", "water.incident.verified", "water.quality.alert"}


def valid_incident_id(value: Any, allow_local: bool = False) -> bool:
    pattern = r"INC-[0-9]{8}-(?:[0-9]{4}|W[0-9]{3,})" if allow_local else HUB_INCIDENT_PATTERN
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        return False
    try:
        datetime.strptime(value[4:12], "%Y%m%d")
    except ValueError:
        return False
    return True


def _check_type(value: Any, typ: str, now: datetime | None = None) -> str | None:
    if typ == "str":
        return None if isinstance(value, str) and value.strip() else "must be a non-empty string"
    if typ == "num":
        return None if _is_num(value) and value >= 0 else "must be a finite nonnegative number"
    if typ == "num_or_null":
        return None if value is None or (_is_num(value) and value >= 0) else "must be a finite nonnegative number or null"
    if typ == "int":
        return None if type(value) is int and value >= 0 else "must be a nonnegative integer"
    if typ == "time":
        try:
            if not isinstance(value, str) or not re.fullmatch(TIME_PATTERN, value):
                raise ValueError
            parse_time(value)
            return None
        except (ValueError, TypeError):
            return "must be an ISO-8601 time with UTC offset"
    if typ == "Point":
        return _check_point(value)
    if typ == "LineString":
        ok = (isinstance(value, dict) and value.keys() == {"type", "coordinates"}
              and value["type"] == "LineString" and isinstance(value["coordinates"], list)
              and len(value["coordinates"]) >= 2
              and all(isinstance(p, list) and len(p) == 2 and _check_point({"lon": p[0], "lat": p[1]}) is None
                      for p in value["coordinates"]))
        return None if ok else "must be a GeoJSON LineString with WGS84 [longitude, latitude] positions"
    if typ == "str[]":
        return None if isinstance(value, list) and all(_check_type(x, "str") is None for x in value) else "must be a list of strings"
    if typ == "Stop[]":
        ok = (isinstance(value, list) and all(isinstance(s, dict) and s.keys() == {"stop_id", "lat", "lon"}
              and _check_type(s["stop_id"], "str") is None
              and _check_point({"lat": s["lat"], "lon": s["lon"]}) is None for s in value))
        return None if ok else "must be a list of Stop {stop_id, lat, lon}"
    if typ == "Hydrant[]":
        if not isinstance(value, list):
            return "must be a list of Hydrant"
        for h in value:
            if not isinstance(h, dict) or h.keys() != {name for name, _ in HYDRANT_FIELDS}:
                return "Hydrant must contain exactly the catalog fields"
            for name, t in HYDRANT_FIELDS:
                err = _check_type(h.get(name), t)
                if err:
                    return f"Hydrant.{name} {err}"
            errors = _time_rules(h, now)
            if errors:
                return f"Hydrant.{errors[0]}"
        return None
    return f"unknown type {typ}"


# Hydrant item shape as used in the V3.0 reference example for water.hydrant.assess.
HYDRANT_FIELDS = [("hydrant_id", "str"), ("location", "Point"), ("pressure_kpa", "num"), ("observed_at", "time"), ("valid_until", "time")]


def _time_rules(data: dict, now: datetime | None) -> list[str]:
    errors = []
    for start, end in (("window_start", "window_end"), ("effective_from", "effective_until"),
                       ("observed_at", "valid_until")):
        if start in data and end in data:
            first, last = parse_time(data[start]), parse_time(data[end])
            if first > last or (first == last and start != "observed_at"):
                errors.append(f"'{start}' and '{end}' are out of order")
    if now is not None:
        for name in ("observed_at", "timestamp"):
            if name in data and parse_time(data[name]) > now + timedelta(minutes=5):
                errors.append(f"'{name}' is more than 5 minutes ahead of the clock")
    return errors


def validate_payload(key: str, payload: dict, which: str = "required", optional: str | None = "optional",
                     *, now: datetime | None = None) -> list[str]:
    """Validate the catalog field set and its values."""
    errors: list[str] = []
    if not isinstance(payload, dict):
        return ["payload must be an object"]
    if key not in _CATALOG:
        return ["Unknown Water contract"]
    required = dict(fields(key, which))
    properties = {**required, **dict(fields(key, optional))} if optional else required
    data = {k: v for k, v in payload.items() if k != "task_type" or which != "result_required"}
    for name in sorted(data.keys() - properties.keys()):
        errors.append(f"unexpected payload field '{name}'")
    for name, typ in properties.items():
        if name not in payload:
            if name in required:
                errors.append(f"missing required field '{name}'")
            continue
        value = payload[name]
        err = _check_type(value, typ, now)
        if err:
            errors.append(f"'{name}' {err}")
        elif name in ENUMS and value not in ENUMS[name]:
            errors.append(f"'{name}' has a value outside the V3.0 enumeration")
    if errors:
        return errors
    if key == "water.quality.alert" and (unit := QUALITY_UNITS.get(payload["parameter"])) and payload["unit"] != unit:
        errors.append(f"'{payload['parameter']}' must be reported in {unit}")
    if key == "transportation.route.plan" and payload.get("mode") == "collection":
        stop_ids = [stop["stop_id"] for stop in payload.get("stops", [])]
        if not stop_ids or len(set(stop_ids)) != len(stop_ids) or "vehicle_capacity_kg" not in payload:
            errors.append("collection routing requires distinct stops and vehicle_capacity_kg")
    errors.extend(_time_rules(data, now))
    return errors


# ---- Envelope validation --------------------------------------------------------------
ENVELOPE_REQUIRED = ["schema_version", "message_id", "message_type", "source_module", "source_agent_id",
                     "target_module", "correlation_id", "timestamp", "simulated", "payload"]
ENVELOPE_OPTIONAL = {"scenario_id", "relationship_id", "event_type", "task_id", "incident_id", "status",
                     "priority", "location"}


def _is_uuid(v: Any) -> bool:
    try:
        parsed = uuid.UUID(v) if isinstance(v, str) else None
        return parsed is not None and parsed.version == 4 and str(parsed) == v.lower()
    except ValueError:
        return False


def validate_envelope(env: dict, *, now: datetime | None = None, allow_local_incidents: bool = False) -> list[str]:
    errors: list[str] = []
    if not isinstance(env, dict):
        return ["envelope must be a JSON object"]
    for f in ENVELOPE_REQUIRED:
        if f not in env:
            errors.append(f"missing envelope field '{f}'")
    if errors:
        return errors
    if env.keys() - (set(ENVELOPE_REQUIRED) | ENVELOPE_OPTIONAL):
        errors.append("unexpected envelope fields")
    for field in ("source_module", "source_agent_id", "target_module"):
        if _check_type(env[field], "str"):
            errors.append(f"'{field}' must be a non-empty string")
    if env["schema_version"] != SCHEMA_VERSION:
        errors.append(f"schema_version must be '{SCHEMA_VERSION}'")
    if not _is_uuid(env["message_id"]):
        errors.append("message_id must be a UUID")
    if not _is_uuid(env["correlation_id"]):
        errors.append("correlation_id must be a UUID")
    mt = env["message_type"]
    if not isinstance(mt, str) or mt not in MESSAGE_TYPES:
        errors.append(f"unknown message_type '{mt}'")
        return errors
    if env["simulated"] is not True:
        errors.append("simulated must be true (synthetic data only)")
    if _check_type(env["timestamp"], "time"):
        errors.append("timestamp must be an ISO-8601 time with UTC offset")
    else:
        errors.extend(_time_rules({"timestamp": env["timestamp"]}, now))
    identifiers = {"scenario_id": SCENARIO_PATTERN, "relationship_id": RELATIONSHIP_PATTERN}
    for field, pattern in identifiers.items():
        if field in env and (not isinstance(env[field], str) or not re.fullmatch(pattern, env[field])):
            errors.append(f"invalid '{field}'")
    if "incident_id" in env and not valid_incident_id(env["incident_id"], allow_local=allow_local_incidents):
        errors.append("invalid 'incident_id'")
    if "location" in env and _check_point(env["location"]):
        errors.append("location must be a WGS84 Point")
    if env["target_module"] == "platform" and "relationship_id" in env:
        errors.append("platform envelopes must omit relationship_id")
    if not isinstance(env["payload"], dict):
        errors.append("payload must be an object")
        return errors
    if mt == "event":
        event = env.get("event_type")
        if _check_type(event, "str"):
            errors.append("event requires 'event_type'")
        else:
            if event in GEOGRAPHIC_EVENTS and "location" not in env:
                errors.append("geographic and incident events require location")
            if event in INCIDENT_ALERTS and "incident_id" not in env:
                errors.append("incident alert requires incident_id")
        if env["target_module"] != "platform" and "relationship_id" not in env:
            errors.append("pairwise event requires relationship_id")
    elif "event_type" in env:
        errors.append("only events may carry event_type")
    if mt not in ("task_request", "task_ack", "task_status") and {"task_id", "priority"} & env.keys():
        errors.append("only task envelopes may carry task_id or priority")
    if mt in ("task_request", "task_ack", "task_status"):
        if not _is_uuid(env.get("task_id")):
            errors.append(f"{mt} requires a UUID 'task_id'")
        if not isinstance(env["payload"].get("task_type"), str):
            errors.append(f"{mt} requires payload.task_type")
        if not env.get("relationship_id"):
            errors.append(f"{mt} requires 'relationship_id'")
        if "priority" in env and env["priority"] not in ("P1", "P2", "P3", "P4"):
            errors.append("task priority must be P1, P2, P3 or P4")
    status = env.get("status")
    if mt in ("task_request", "event") and "status" in env:
        errors.append(f"{mt} must omit status")
    if mt in ("task_ack", "task_status"):
        allowed = ACK_STATUSES if mt == "task_ack" else RESULT_STATUSES
        if not isinstance(status, str) or status not in allowed:
            errors.append(f"{mt} has an invalid status")
        elif mt == "task_ack" or status != "completed":
            fields = {"task_type"}
            if status == "rejected" or status in FAILURE_STATUSES:
                fields.add("reason_code")
                reason = env["payload"].get("reason_code")
                if not isinstance(reason, str) or reason not in REASON_CODES:
                    errors.append(f"{status} requires a standard payload.reason_code")
            if set(env["payload"]) - fields:
                errors.append(f"{mt} has unexpected payload fields")
    if mt == "agent_activity":
        activity = env["payload"]
        if env["target_module"] != "platform":
            errors.append("agent_activity must target platform")
        if not isinstance(status, str) or status not in ACTIVITY_STATUSES:
            errors.append("agent_activity has an invalid status")
        if (activity.keys() - {"action", "summary", "counterpart_agent_id", "related_message_id", "task_id"}
                or any(_check_type(activity.get(name), "str") for name in ("action", "summary"))):
            errors.append("agent_activity has invalid payload fields")
        if "counterpart_agent_id" in activity and _check_type(activity["counterpart_agent_id"], "str"):
            errors.append("invalid counterpart_agent_id")
        for field in ("related_message_id", "task_id"):
            if field in activity and not _is_uuid(activity[field]):
                errors.append(f"invalid agent_activity '{field}'")
    return errors


def authorized_direction(env: dict) -> bool:
    sender = WIRE_TO_SHORT.get(env["source_agent_id"])
    if sender is None or module_of(sender) != env["source_module"]:
        return False
    mt = env["message_type"]
    if mt == "agent_activity":
        counterpart = env["payload"].get("counterpart_agent_id")
        return env["target_module"] == "platform" and (counterpart is None or counterpart in WIRE_TO_SHORT)
    response = mt in ("task_ack", "task_status")
    key = message_key(env)
    kind = "event" if mt == "event" else "task"
    return any(link.key == key and link.kind == kind
               and link.relationship_id == env.get("relationship_id", "")
               and (link.receiver if response else link.sender) == sender
               and module_of(link.sender if response else link.receiver) == env["target_module"] for link in LINKS)


def message_key(env: dict) -> str | None:
    if env.get("message_type") == "event":
        return env.get("event_type")
    return (env.get("payload") or {}).get("task_type")


_PII_PATTERNS = [
    re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"),               # e-mail
    re.compile(r"(?:\+?\d[\s-]?){8,}"),                    # phone-like digit runs
    re.compile(r"\b\d{9,}\b"),                             # national-ID-like numbers
]
PII_FIELD_NAMES = {"name", "full_name", "phone", "email", "national_id", "address", "id_number", "mobile"}


def contains_pii(text: str) -> bool:
    return any(p.search(text or "") for p in _PII_PATTERNS)
