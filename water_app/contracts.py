"""V3.0 integration contracts for the Water Management module.

Field lists are loaded verbatim from ``contracts_v3.json`` (extracted from the
V3.0 payload catalog, which mirrors Shared Technical Reference §6).  Nothing in
this file adds or renames payload fields; it only *validates* them.
"""
from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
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
RESULT_STATUSES = {"completed"}
ACTIVITY_STATUSES = {"sending", "waiting", "completed"}
# Reason codes observed in the V3.0 reference examples.
REASON_CODES = {"OK", "APPROVAL_REQUIRED", "CONFLICT", "INVALID_INPUT", "NO_ROUTE", "REJECTED", "STALE_DATA"}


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
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _check_point(v: Any) -> str | None:
    if not isinstance(v, dict) or not _is_num(v.get("lat")) or not _is_num(v.get("lon")):
        return "must be a Point {lat:num, lon:num}"
    if not (-90 <= v["lat"] <= 90 and -180 <= v["lon"] <= 180):
        return "Point out of range"
    return None


def _check_type(value: Any, typ: str) -> str | None:
    if typ == "str":
        return None if isinstance(value, str) and value != "" else "must be a non-empty string"
    if typ == "num":
        return None if _is_num(value) else "must be a number"
    if typ == "num_or_null":
        return None if value is None or _is_num(value) else "must be a number or null"
    if typ == "int":
        return None if isinstance(value, int) and not isinstance(value, bool) else "must be an integer"
    if typ == "time":
        try:
            parse_time(value)
            return None
        except (ValueError, TypeError):
            return "must be an ISO-8601 time with UTC offset"
    if typ == "Point":
        return _check_point(value)
    if typ == "LineString":
        ok = isinstance(value, dict) and value.get("type") == "LineString" and isinstance(value.get("coordinates"), list) \
            and len(value["coordinates"]) >= 2 and all(isinstance(c, list) and len(c) == 2 and all(_is_num(x) for x in c) for c in value["coordinates"])
        return None if ok else "must be a GeoJSON LineString"
    if typ == "str[]":
        return None if isinstance(value, list) and all(isinstance(x, str) for x in value) else "must be a list of strings"
    if typ == "Stop[]":
        ok = isinstance(value, list) and all(isinstance(s, dict) and isinstance(s.get("stop_id"), str) and _check_point(s) is None for s in value)
        return None if ok else "must be a list of Stop {stop_id, lat, lon}"
    if typ == "Hydrant[]":
        if not isinstance(value, list):
            return "must be a list of Hydrant"
        for h in value:
            if not isinstance(h, dict):
                return "Hydrant must be an object"
            for name, t in HYDRANT_FIELDS:
                err = _check_type(h.get(name), t)
                if err:
                    return f"Hydrant.{name} {err}"
        return None
    return f"unknown type {typ}"


# Hydrant item shape as used in the V3.0 reference example for water.hydrant.assess.
HYDRANT_FIELDS = [("hydrant_id", "str"), ("location", "Point"), ("pressure_kpa", "num"), ("observed_at", "time"), ("valid_until", "time")]


def validate_payload(key: str, payload: dict, which: str = "required", optional: str | None = "optional") -> list[str]:
    """Validate required fields (presence + type) and optional fields (type if present)."""
    errors: list[str] = []
    if not isinstance(payload, dict):
        return ["payload must be an object"]
    for name, typ in fields(key, which):
        if name not in payload:
            errors.append(f"missing required field '{name}'")
            continue
        err = _check_type(payload[name], typ)
        if err:
            errors.append(f"'{name}' {err}")
    if optional:
        for name, typ in fields(key, optional):
            if name in payload and payload[name] is not None:
                err = _check_type(payload[name], typ)
                if err:
                    errors.append(f"'{name}' {err}")
    return errors


# ---- Envelope validation --------------------------------------------------------------
ENVELOPE_REQUIRED = ["schema_version", "message_id", "message_type", "source_module", "source_agent_id",
                     "target_module", "correlation_id", "timestamp", "simulated", "payload"]


def _is_uuid(v: Any) -> bool:
    try:
        uuid.UUID(str(v))
        return True
    except ValueError:
        return False


def validate_envelope(env: dict) -> list[str]:
    errors: list[str] = []
    if not isinstance(env, dict):
        return ["envelope must be a JSON object"]
    for f in ENVELOPE_REQUIRED:
        if f not in env:
            errors.append(f"missing envelope field '{f}'")
    if errors:
        return errors
    if env["schema_version"] != SCHEMA_VERSION:
        errors.append(f"schema_version must be '{SCHEMA_VERSION}'")
    if not _is_uuid(env["message_id"]):
        errors.append("message_id must be a UUID")
    if not _is_uuid(env["correlation_id"]):
        errors.append("correlation_id must be a UUID")
    mt = env["message_type"]
    if mt not in MESSAGE_TYPES:
        errors.append(f"unknown message_type '{mt}'")
    if env["simulated"] is not True:
        errors.append("simulated must be true (synthetic data only)")
    if _check_type(env["timestamp"], "time"):
        errors.append("timestamp must be an ISO-8601 time with UTC offset")
    if not isinstance(env["payload"], dict):
        errors.append("payload must be an object")
        return errors
    if mt == "event" and not isinstance(env.get("event_type"), str):
        errors.append("event requires 'event_type'")
    if mt in ("task_request", "task_ack", "task_status"):
        if not _is_uuid(env.get("task_id")):
            errors.append(f"{mt} requires a UUID 'task_id'")
        if not isinstance(env["payload"].get("task_type"), str):
            errors.append(f"{mt} requires payload.task_type")
        if not env.get("relationship_id"):
            errors.append(f"{mt} requires 'relationship_id'")
    if mt == "task_ack" and env.get("status") not in ACK_STATUSES:
        errors.append("task_ack status must be accepted|rejected")
    if mt == "task_ack" and env.get("status") == "rejected" and env["payload"].get("reason_code") not in REASON_CODES:
        errors.append("rejected task_ack requires a known payload.reason_code")
    if mt == "task_status" and env.get("status") not in RESULT_STATUSES:
        errors.append("task_status status must be completed")
    if mt == "agent_activity" and env.get("status") not in ACTIVITY_STATUSES:
        errors.append("agent_activity status must be sending|waiting|completed")
    return errors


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
