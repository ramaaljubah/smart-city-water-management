# Water Management – Integration Contracts (V3.0)

Sources, in order of authority used:

1. **Shared Technical Reference v3.0** – authoritative. The local copy is available for review in `docs/reference/`.
2. **V3.0 payload catalog** embedded in `Smart_City_Interactive_V8.html` ("Payload Catalog … matches Shared Technical
   Reference §6") – field names/types copied verbatim into `water_app/contracts_v3.json`.
3. **Water Integration Pack 3.0** (`05_Water.pdf`) – agents, directions, phases, acceptance criteria.
4. The V3.0 reference envelopes for scenarios (`docs/examples/reference_examples_v3.json`). Every one of them passes
   our validators (`tests/test_contracts.py`).

No field was added, renamed or removed. Code validates required fields (presence + type) and optional fields (type).

## Envelope

```json
{
  "schema_version": "3.0", "message_id": "<uuid>", "message_type": "event | task_request | task_ack | task_status | agent_activity",
  "source_module": "water", "source_agent_id": "water.maintenance-dispatch", "target_module": "transportation",
  "correlation_id": "<uuid>", "timestamp": "2026-12-05T10:42:00+02:00", "simulated": true, "scenario_id": "SCN-…",
  "payload": { "task_type": "transportation.road.closure.request", "...": "..." },
  "relationship_id": "R03", "task_id": "<uuid>", "event_type": "…", "status": "accepted|rejected|completed",
  "incident_id": "INC-…", "location": {"lat": 31.53, "lon": 35.10}
}
```

* `event` → `event_type` + `relationship_id` (platform events such as `water.leak.detected` have none).
* `task_request` → `task_id`, `relationship_id`, `payload.task_type`.
* `task_ack` → `status` `accepted` | `rejected`; rejected carries `payload.reason_code`.
* `task_status` → `status` `completed` with the contract's result fields.
* `agent_activity` → internal hand-offs/decisions, `target_module: platform`, `status` `sending|waiting|completed`.
* Incident record → `POST /v1/incidents` (initiating sector creates it once; `incident_id` reused in the workflow).

## Water's contract directions

| R ID | Contract | Type | Direction | Phase | Water role |
|---|---|---|---|---|---|
| R03 | `transportation.road.closure.request` | TASK | W4 → T2 | 1 | requester |
| R03 | `transportation.route.plan` | TASK | W4 → T5 | 1 | requester |
| R03 | `transportation.road.closed` | EVENT | T2 → W4 | 1 | consumer |
| R03 | `transportation.road.reopened` | EVENT | T2 → W4 | 1 | consumer |
| R03 | `transportation.road.reopen.request` | TASK | W4 → T2 | 1 | requester |
| R22 | `water.irrigation.availability` | EVENT | W3 → A4 | 1 | publisher |
| R22 | `water.irrigation.assess` | TASK | A4 → W3 | 2 | provider |
| R14 | `energy.supply.status` | EVENT | E1 → W3 | 2 | consumer |
| R14 | `energy.capacity.assess` | TASK | W3 → E5 | 2 | requester |
| R19 | `water.consumption.summary` | EVENT | W3 → ED1 | 2 | publisher |
| R20 | `water.incident.verified` | EVENT | W1/W2 → C1 | 2 | publisher |
| R20 | `water.quality.alert` | EVENT | W2 → C1 | 2 | publisher |
| R20 | `water.hydrant.assess` | TASK | C3 → W1 | 2 | provider |
| R21 | `water.report.review` | TASK | B2 → W5 | 2 | provider |
| — | `water.leak.detected` | EVENT | W1 → platform | — | publisher |
| R09 | *(none – indirect via R20 → R11)* | — | — | — | no direct interface |

Field lists per contract: `water_app/contracts_v3.json`; JSON Schemas: `docs/schemas/*.schema.json`.

## Lifecycle and validation rules implemented

| Rule | Behaviour |
|---|---|
| TASK as provider | Validate → `task_ack accepted` → `task_status completed` with result fields; invalid → `task_ack rejected` + `reason_code`, no result |
| TASK as requester | `requested` → `accepted` / `rejected` → `completed` / `stale_result` / `timeout` (`TASK_TIMEOUT_SECONDS`) |
| HTTP | `202` = stored for processing (not task success); `400` invalid envelope; `401` bad `X-API-Key`; `403` unauthorised direction/sender/R ID or disabled link; `409` duplicate `message_id`/`task_id` or out-of-order result; `422` missing/invalid payload or stale data |
| Authorisation | `(source_agent_id, key)` must be one of Water's assigned inbound directions; `source_module` must match the agent; `relationship_id` must match; link must be in `ENABLED_LINKS`; ACK/result only from the task's provider |
| Idempotency | A processed `message_id` is never processed twice; a reused `task_id` is refused |
| Freshness | Inbound payloads with past `valid_until` → `STALE_DATA`; sensor/hydrant records older than `FRESHNESS_SECONDS` are not used |
| Versioned road state | W4 ignores `road.closed`/`road.reopened` whose `road_state_version` is not newer |
| Safety | `simulated` must be `true`; no physical control; PII rejected in citizen reports |

Reason codes used (all from the V3.0 examples): `OK`, `APPROVAL_REQUIRED`, `CONFLICT`, `INVALID_INPUT`, `NO_ROUTE`,
`REJECTED`, `STALE_DATA`.

## Decision rules (from the Water Pack acceptance criteria)

* **R22** availability 20 m³ → 8 m³; request 12 m³ → result `available_m3: 8` (A4 limits to 8 or holds). Unsafe
  quality → `available_m3: null`, `quality_state: unsafe`. No valid availability record → `STALE_DATA`. Assessment
  never reserves water.
* **R14** 12 kW vs 15 kW → `available` → simulated redistribution plan; 20 kW → `insufficient` → HOLD. E1 status
  missing/expired/unknown or E5 result unknown/stale/rejected/timeout → HOLD. No reservation, no pump control.
* **R20** hydrants: only dedicated fixtures within `radius_m`, fresh pressure from hydrant sensors (never pipe
  pressure). None in radius → completed with `hydrants: []`; in radius but all stale → rejected `STALE_DATA`.
  Invalid radius → `INVALID_INPUT`. No firefighting instructions.
* **R21** category must be drainage/blocked_drain/waste_near_water, zone known, `source_ref` a known water fixture
  (`FIX-MAP-01` → `INVALID_INPUT`), report ≤ 24 h old. Result `verified`/`rejected`; never infers contamination.
* **R19** zone-level aggregate with `source_ref` + `data_kind`; missing provenance → not published.
* **R03** closure needs T2 approval; rejection → no route request (no dependent action); reopen after repair
  completion or closure expiry; T2 publishes all road state.

## Open points

The catalog's 15 payload definitions were checked against §6 of the Shared Technical Reference for field names,
types, and required and optional groups. The reference's §3 specifies `GET /v1/events?since=` with an `items`
list and an opaque string `next_cursor`. `HubTransport` accepts that format, and the fake Hub test verifies the
cursor is reused. The following items remain for contract alignment and joint testing.

1. **Joint scenarios** – run the §10 scenarios with the partner teams. The bundled evidence covers local mocks.
2. **Hub registration and webhook** – §3 calls for registering agents via `POST /v1/agents`. It also specifies an
   optional `POST /v1/webhook` for pushes. This app has its own `POST /v1/events` webhook and no Hub registration.
3. **Error and replay handling** – §3 specifies a nested error object and idempotent exact replay at the Hub.
   The module currently reports duplicates and unauthorised senders at the HTTP level.
4. **Task updates** – §4 specifies `in_progress`, `waiting`, `failed` and `cancelled` in addition to `completed`.
   The module currently handles `completed` task results.
5. **Enumerations** – `category`, `severity`, `quality_state`, `report_state` values beyond those in examples
   (`leak`, `water_quality`, `minor/major/critical`, `safe/unsafe`, `verified/rejected`).
6. **Hydrant item shape** – taken from the reference example (`hydrant_id, location, pressure_kpa, observed_at, valid_until`).
7. **Time zone** – examples use `+02:00`; configurable via `CITY_TZ_OFFSET`.
