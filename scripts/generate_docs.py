"""Generate JSON Schemas, message examples and integration evidence from the running code.

    python scripts/generate_docs.py

Outputs:
  docs/schemas/*.schema.json        - one JSON Schema per Water contract payload + the V3.0 envelope
  docs/examples/<scenario>.json     - real envelopes produced by each scenario run (local mock)
  evidence/scenario_results.json    - pass/fail checks for every scenario (positive + negative)
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from water_app import contracts as K  # noqa: E402
from water_app.scenarios import SCENARIOS, run_scenario  # noqa: E402
from water_app.service import WaterService  # noqa: E402

LAT = {"type": "number", "minimum": -90, "maximum": 90}
LON = {"type": "number", "minimum": -180, "maximum": 180}


def pattern(regex):
    return {"type": "string", "pattern": f"^{regex}$"}


UUID4 = {**pattern(K.UUID4_PATTERN), "format": "uuid"}
TYPE = {
    "str": {"type": "string", "pattern": r"\S"},
    "num": {"type": "number", "minimum": 0},
    "num_or_null": {"type": ["number", "null"], "minimum": 0},
    "int": {"type": "integer", "minimum": 0},
    "time": {**pattern(K.TIME_PATTERN), "format": "date-time"},
    "Point": {"$ref": "#/$defs/Point"},
    "LineString": {"$ref": "#/$defs/LineString"},
    "str[]": {"type": "array", "items": {"type": "string", "pattern": r"\S"}},
    "Stop[]": {"type": "array", "items": {"$ref": "#/$defs/Stop"}},
    "Hydrant[]": {"type": "array", "items": {"$ref": "#/$defs/Hydrant"}},
}


def obj(required, optional=()):
    return {"type": "object", "required": list(required), "properties": {**required, **dict(optional)},
            "additionalProperties": False}


DEFS = {
    "Point": obj({"lat": LAT, "lon": LON}),
    "Stop": obj({"stop_id": TYPE["str"], "lat": LAT, "lon": LON}),
    "LineString": obj({"type": {"const": "LineString"},
                       "coordinates": {"type": "array", "minItems": 2, "items": {
                           "type": "array", "minItems": 2, "prefixItems": [LON, LAT], "items": False}}}),
    "Hydrant": obj({name: TYPE[kind] for name, kind in K.HYDRANT_FIELDS}),
}


def field_schemas(key, group):
    return {name: {**TYPE[kind], **({"enum": sorted(K.ENUMS[name])} if name in K.ENUMS else {})}
            for name, kind in K.fields(key, group)}


def envelope_schema():
    properties = {
        "schema_version": {"const": "3.0"}, "message_id": UUID4, "correlation_id": UUID4,
        "message_type": {"enum": sorted(K.MESSAGE_TYPES)}, "source_module": TYPE["str"],
        "source_agent_id": {"enum": sorted(K.WIRE_TO_SHORT)}, "target_module": TYPE["str"],
        "timestamp": TYPE["time"], "simulated": {"const": True}, "payload": {"type": "object"},
        "scenario_id": pattern(K.SCENARIO_PATTERN), "relationship_id": pattern(K.RELATIONSHIP_PATTERN),
        "incident_id": pattern(K.HUB_INCIDENT_PATTERN), "task_id": UUID4, "location": TYPE["Point"],
        "event_type": {"enum": sorted({link.key for link in K.LINKS if link.kind == "event"})},
        "priority": {"enum": ["P1", "P2", "P3", "P4"]}, "status": TYPE["str"],
    }
    status_types = {"task_ack": K.ACK_STATUSES, "task_status": K.RESULT_STATUSES,
                    "agent_activity": K.ACTIVITY_STATUSES}
    payloads = {link.key: {"$ref": f"./{link.key}.schema.json"} for link in K.LINKS}
    return {
        "title": "V3.0 Water envelope",
        **obj({f: properties[f] for f in K.ENVELOPE_REQUIRED},
              {f: properties[f] for f in sorted(K.ENVELOPE_OPTIONAL)}),
        "$defs": {"Point": DEFS["Point"]},
        "allOf": [
            {"if": {"properties": {"message_type": {"enum": ["task_request", "task_ack", "task_status"]}}},
             "then": {"required": ["task_id", "relationship_id"],
                      "properties": {"payload": {"required": ["task_type"]}}},
             "else": {"properties": {"task_id": False, "priority": False}}},
            {"if": {"properties": {"message_type": {"const": "event"}}},
             "then": {"required": ["event_type"]}, "else": {"properties": {"event_type": False}}},
            {"if": {"properties": {"message_type": {"enum": ["event", "task_request"]}}},
             "then": {"properties": {"status": False}}},
            {"if": {"properties": {"target_module": {"const": "platform"}}},
             "then": {"properties": {"relationship_id": False}}, "else": {"required": ["relationship_id"]}},
            {"if": {"required": ["event_type"], "properties": {"event_type": {"enum": sorted(K.GEOGRAPHIC_EVENTS)}}},
             "then": {"required": ["location"]}},
            {"if": {"required": ["event_type"], "properties": {"event_type": {"enum": sorted(K.INCIDENT_ALERTS)}}},
             "then": {"required": ["incident_id"]}},
            *[{"if": {"properties": {"message_type": {"const": kind}}},
               "then": {"required": ["status"], "properties": {"status": {"enum": sorted(statuses)}}}}
              for kind, statuses in status_types.items()],
            *[{"if": {"required": ["event_type"], "properties": {"event_type": {"const": key}}},
               "then": {"properties": {"payload": payloads[key]}}}
              for key in sorted({link.key for link in K.LINKS if link.kind == "event"})],
        ],
    }


def write_schemas(out):
    out.mkdir(parents=True, exist_ok=True)

    def write(key, schema):
        document = {"$schema": "https://json-schema.org/draft/2020-12/schema",
                    "$id": f"water/{key}.schema.json", **schema}
        (out / f"{key}.schema.json").write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")

    keys = sorted({link.key for link in K.LINKS})
    for key in keys:
        spec = K.contract(key)
        required, optional, result, result_opt = (
            field_schemas(key, group) for group in ("required", "optional", "result_required", "result_optional")
        )
        used_defs = {kind.rstrip("[]") for group in ("required", "optional", "result_required", "result_optional")
                     for _, kind in K.fields(key, group)}
        if used_defs & {"Hydrant"}:
            used_defs.add("Point")
        schema = {"title": key, "$defs": {name: DEFS[name] for name in sorted(used_defs & DEFS.keys())}}
        if spec["kind"] == "task":
            tt = {"task_type": {"const": key}}
            schema["oneOf"] = [
                {"title": "Task request payload", **obj({**tt, **required}, optional)},
                {"title": "Completed task payload", **obj({**tt, **result}, result_opt)},
                {"title": "Accepted acknowledgement or progress payload", **obj(tt)},
                {"title": "Rejected acknowledgement or failure payload",
                 **obj({**tt, "reason_code": {"enum": sorted(K.REASON_CODES)}})},
            ]
            if key == "transportation.route.plan":
                schema["oneOf"][0].update({
                    "if": {"properties": {"mode": {"const": "collection"}}},
                    "then": {"required": ["stops", "vehicle_capacity_kg"],
                             "properties": {"stops": {"minItems": 1}}},
                })
        else:
            schema.update(obj(required, optional))
        if key == "water.quality.alert":
            schema["allOf"] = [
                {"if": {"properties": {"parameter": {"const": parameter}}},
                 "then": {"properties": {"unit": {"const": unit}}}}
                for parameter, unit in K.QUALITY_UNITS.items()]
        write(key, schema)
    write("envelope", envelope_schema())
    return len(keys) + 1


def main():
    schema_count = write_schemas(ROOT / "docs/schemas")
    svc = WaterService(db_path=":memory:", mode="mock")
    results = []
    ex_dir = ROOT / "docs/examples"
    for sid in SCENARIOS:
        for variant in ("positive", "negative"):
            r = run_scenario(svc, sid, variant)
            msgs = svc.db.all("SELECT direction, channel, origin, accepted, errors, envelope FROM messages ORDER BY seq")
            if variant == "positive":
                (ex_dir / f"{sid}.json").write_text(json.dumps(
                    {"scenario_id": sid, "note": "Generated by scripts/generate_docs.py. Partner side = LOCAL MOCK.",
                     "messages": msgs}, indent=2, ensure_ascii=False))
            else:
                (ex_dir / f"{sid}.negative.json").write_text(json.dumps(
                    {"scenario_id": sid, "variant": "negative", "note": "Partner side = LOCAL MOCK.", "messages": msgs},
                    indent=2, ensure_ascii=False))
            results.append({k: r[k] for k in ("scenario_id", "variant", "passed", "checks", "finished_at", "evidence")})
    ev = ROOT / "evidence"
    ev.mkdir(exist_ok=True)
    (ev / "scenario_results.json").write_text(json.dumps(results, indent=2, ensure_ascii=False))
    print(f"schemas: {schema_count}, scenario runs: {len(results)}, all passed: {all(r['passed'] for r in results)}")


if __name__ == "__main__":
    main()
