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

TYPE = {
    "str": {"type": "string", "minLength": 1},
    "num": {"type": "number"},
    "num_or_null": {"type": ["number", "null"]},
    "int": {"type": "integer"},
    "time": {"type": "string", "format": "date-time", "description": "ISO-8601 with UTC offset"},
    "Point": {"$ref": "#/$defs/Point"},
    "LineString": {"$ref": "#/$defs/LineString"},
    "str[]": {"type": "array", "items": {"type": "string"}},
    "Stop[]": {"type": "array", "items": {"$ref": "#/$defs/Stop"}},
    "Hydrant[]": {"type": "array", "items": {"$ref": "#/$defs/Hydrant"}},
}
DEFS = {
    "Point": {"type": "object", "required": ["lat", "lon"],
              "properties": {"lat": {"type": "number", "minimum": -90, "maximum": 90},
                             "lon": {"type": "number", "minimum": -180, "maximum": 180}}},
    "LineString": {"type": "object", "required": ["type", "coordinates"],
                   "properties": {"type": {"const": "LineString"},
                                  "coordinates": {"type": "array", "minItems": 2,
                                                  "items": {"type": "array", "minItems": 2, "maxItems": 2,
                                                            "items": {"type": "number"}}}}},
    "Stop": {"type": "object", "required": ["stop_id", "lat", "lon"],
             "properties": {"stop_id": {"type": "string"}, "lat": {"type": "number"}, "lon": {"type": "number"}}},
    "Hydrant": {"type": "object", "required": [n for n, _ in K.HYDRANT_FIELDS],
                "properties": {n: TYPE[t] if t != "Point" else {"$ref": "#/$defs/Point"} for n, t in K.HYDRANT_FIELDS},
                "description": "Shape taken from the V3.0 reference example for water.hydrant.assess"},
}


def obj(req, opt, extra_props=None):
    props = {n: TYPE[t] for n, t in req + opt}
    if extra_props:
        props = {**extra_props, **props}
    return {"type": "object", "required": [n for n, _ in req] + list((extra_props or {}).keys()), "properties": props}


def main():
    out = ROOT / "docs/schemas"
    out.mkdir(parents=True, exist_ok=True)
    seen = set()
    for link in K.LINKS:
        if link.key in seen:
            continue
        seen.add(link.key)
        c = K.contract(link.key)
        is_task = c["kind"] == "task"
        tt = {"task_type": {"const": link.key}} if is_task else None
        schema = {"$schema": "https://json-schema.org/draft/2020-12/schema", "$id": f"water/{link.key}.schema.json",
                  "title": link.key, "description": f"{c['kind'].upper()} {c['sender']} -> {c['receiver']} "
                  f"({link.relationship_id or 'platform'}). Source: V3.0 payload catalog (Shared Technical Reference §6).",
                  "$defs": DEFS}
        if is_task:
            schema["oneOf"] = [
                {"title": "task_request.payload", **obj(K.fields(link.key, "required"), K.fields(link.key, "optional"), tt)},
                {"title": "task_status(completed).payload", **obj(K.fields(link.key, "result_required"),
                                                                  K.fields(link.key, "result_optional"), tt)}]
        else:
            schema.update(obj(K.fields(link.key, "required"), K.fields(link.key, "optional")))
        (out / f"{link.key}.schema.json").write_text(json.dumps(schema, indent=2))
    envelope = {"$schema": "https://json-schema.org/draft/2020-12/schema", "$id": "water/envelope.schema.json",
                "title": "V3.0 message envelope (as used in the reference examples)",
                "type": "object", "required": K.ENVELOPE_REQUIRED,
                "properties": {"schema_version": {"const": "3.0"}, "message_id": {"type": "string", "format": "uuid"},
                               "message_type": {"enum": sorted(K.MESSAGE_TYPES)}, "source_module": {"type": "string"},
                               "source_agent_id": {"type": "string"}, "target_module": {"type": "string"},
                               "correlation_id": {"type": "string", "format": "uuid"},
                               "timestamp": {"type": "string", "format": "date-time"}, "simulated": {"const": True},
                               "scenario_id": {"type": "string"}, "payload": {"type": "object"},
                               "relationship_id": {"type": "string"}, "event_type": {"type": "string"},
                               "task_id": {"type": "string", "format": "uuid"},
                               "status": {"enum": sorted(K.ACK_STATUSES | K.RESULT_STATUSES | K.ACTIVITY_STATUSES)},
                               "incident_id": {"type": "string"}, "location": {"$ref": "#/$defs/Point"}},
                "$defs": {"Point": DEFS["Point"]}}
    (out / "envelope.schema.json").write_text(json.dumps(envelope, indent=2))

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
    print(f"schemas: {len(seen) + 1}, scenario runs: {len(results)}, all passed: {all(r['passed'] for r in results)}")


if __name__ == "__main__":
    main()
