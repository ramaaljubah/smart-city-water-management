# Water Management API

Base URL: `http://localhost:8005`. Interactive OpenAPI docs: `/docs` (machine-readable: `/openapi.json`).

## Platform / partner-facing

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | Readiness, V3.0 version, clock, local agent initialization, Hub registration and polling status |
| POST | `/v1/webhook` | Optional V3.0 Hub push endpoint secured by the scoped delivery key |
| POST | `/v1/events` | Legacy Water receiver with its existing keyed API and HTTP 202 receipt |

`GET /health` returns 200 when ready and 503 with a standard error while the database or Hub integration is
unavailable. In Hub mode, readiness requires confirmation of all five registrations and successful polling.
Agent views expose `local_initialized` and `hub_registered`. The legacy `registered` field mirrors `hub_registered`.

Set `HUB_WEBHOOK_API_KEY` in Hub mode to enable `POST /v1/webhook`. Supply the delivery key in `X-API-Key`.
It must differ from the outbound Hub key and any legacy receiver keys. The webhook returns HTTP 200 with
`{"message_id":"…","received":true}` after durable processing. Exact replay returns the same receipt. Conflicting
content for an existing ID returns 409. Errors use `{"error":{"code":"…","message":"…","details":{}}}`
with `message_id` inside `error` when available. Polling remains available with webhook delivery enabled.

`POST /v1/events` responses: `202 {accepted:true}` · `400 INVALID_INPUT` (envelope) · `401 UNAUTHORIZED` (key) ·
`403 UNAUTHORIZED` (direction/sender/R ID/disabled link) · `409 DUPLICATE` / `CONFLICT` · `422 INVALID_INPUT` /
`STALE_DATA` (payload). For a rejected `task_request` Water also sends a `task_ack` with `status: rejected`.

Example (C3 → W1 hydrant assessment):

```bash
curl -X POST localhost:8005/v1/events -H 'X-API-Key: dev-water-key' -H 'Content-Type: application/json' -d '{
  "schema_version":"3.0","message_id":"0b0c7b1e-2f0e-4d43-9c1e-0d8f7a1b2c3d","message_type":"task_request",
  "source_module":"emergency","source_agent_id":"emergency.crisis-coordination","target_module":"water",
  "correlation_id":"9f1c2d3e-4b5a-4c6d-8e7f-0a1b2c3d4e5f","timestamp":"2026-12-10T19:40:00+02:00","simulated":true,
  "payload":{"task_type":"water.hydrant.assess","incident_point":{"lat":31.53,"lon":35.10},"radius_m":200},
  "relationship_id":"R20","task_id":"5d6e7f80-91a2-4b3c-8d4e-5f6a7b8c9d0e"}'
```

## Dashboard / read models

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/state` | Full snapshot: zones, pipes + latest readings, quality, hydrants, tanks, segments, incidents, maintenance, agents |
| GET | `/api/agents`, `/api/agents/{id}` | Agent state, counters, recent activity and decisions |
| GET | `/api/activity` | Internal hand-offs and decisions |
| GET | `/api/messages?since=&limit=&channel=` | Message log (`external`, `internal`, `platform`, `incident`) with full envelopes |
| GET | `/api/tasks` | TASK lifecycle table (requester and provider) |
| POST | `/api/tasks/sweep` | Mark overdue requester tasks as `timeout` |
| GET | `/api/incidents` | Incidents |
| GET | `/api/integrations` | Per-link status, task states, partner outcomes, evidence label, scenario runs |
| GET | `/api/contracts` | Contract catalog and directions served by this module |

In Hub mode, the `accepted` flag for an outbound event or agent activity in `/api/messages` records local validation. Its `delivery`
object records `queued`, `sending`, `retry`, `accepted`, or `failed`, along with attempts, timestamps, HTTP
status, the last failure, and `resolution_status` (`pending`, `confirmed`, `failed`, or
`reconciliation_required`). `delivery.status` becomes `accepted` after a matching HTTP 202 Hub receipt.
Older messages without a delivery record have `delivery: null`.
`/health` includes counts by delivery status under `transport.event_delivery` and by resolution under
`transport.delivery_resolution`, `transport.task_delivery_resolution` and
`transport.reply_delivery_resolution`. It also lists unresolved requester tasks and workflows. A successful
poll means the Hub event feed was read and checkpointed; it does not mean every outbound delivery or task response
was resolved. `transport.delivery_attention` remains true when a delivery or workflow is failed or requires
reconciliation. Task rows expose their separate `resolution_status`. A requester task that reaches its ACK deadline
retains state `timeout` and is marked `reconciliation_required`; it is not automatically sent again after the Hub
has confirmed the original request.

`/api/activity` records startup once per agent in the local database. For a handoff or inbound envelope,
the receiving activity's `related_message_id` identifies the original message. Activity and task status
are separate. The `task_id` in a receiving activity links to the associated task when one exists.

Transient failures retry the original envelope after 2, 10, and 30 seconds. A valid `Retry-After` can delay a
scheduled retry. After resolving the cause of a failed event delivery, use the same Hub configuration and SQLite
path as the running service to requeue the original message ID. For an exhausted but still queued TASK envelope,
call `requeue_task(message_id)`. Both operations retain the stored envelope, message ID, task ID and correlation ID;
the Hub receives only the existing V3.0 `POST /v1/events` operation. Do not create a replacement task to recover
an uncertain delivery. A timed-out task whose Hub receipt was already confirmed stays visible for reconciliation
and is not resent automatically, since V3.0 provides no task lookup endpoint.

```powershell
python -B -c "import sys; from water_app.service import WaterService; WaterService(mode='hub').transport.requeue_event(sys.argv[1])" '<message_id>'
```

For an exhausted queued task delivery, use the same Hub URL, credentials and SQLite database:

```powershell
python -B -c "import sys; from water_app.service import WaterService; WaterService(mode='hub').transport.requeue_task(sys.argv[1])" '<message_id>'
```

An exhausted incident `POST /v1/incidents` workflow remains in `/api/workflows/unresolved` with
`resolution_status: reconciliation_required`. Once the connection or Hub issue is resolved, an operator with
the existing service instance can call `svc.adapter.work.retry_failed(message_id)`. This replays the persisted
incident body and its original message and correlation IDs, then resumes its local effects exactly once. Hub-side
deduplication of incident creation must be verified in the live integration; this module does not invent a lookup
or reconciliation endpoint.

## Synthetic sensors and agent actions

| Method | Path | Body |
|---|---|---|
| POST | `/api/sensors/pressure-flow` | `{asset_id, pressure_kpa, flow_lps, observed_at?}` → W1 |
| POST | `/api/sensors/quality` | `{asset_id, values:{chlorine_mg_l?, turbidity_ntu?, ph?}, observed_at?}` → W2 |
| POST | `/api/sensors/hydrant` | `{hydrant_id, pressure_kpa}` (dedicated hydrant sensor) |
| POST | `/api/w3/irrigation-availability` | `{zone_id, available_m3?}` → publish R22 availability |
| POST | `/api/w3/consumption-summary` | `{zone_id}` → R19 |
| POST | `/api/w3/pump-capacity` | `{required_kw}` → R14 E5 request |
| GET | `/api/maintenance` | W4 maintenance requests |
| POST | `/api/maintenance/{id}/complete` | Simulate repair completion → W4 reopen request |
| POST | `/api/maintenance/{id}/request-closure?evidence=true` | Re-request closure review |
| POST | `/api/maintenance/check-expiry` | Reopen requests for expired closures |

## Citizen portal (W5)

| Method | Path | Body |
|---|---|---|
| POST | `/api/citizen/reports` | `{category, zone_id, asset_id?, description?}` – personal data rejected (400) |
| GET | `/api/citizen/reports`, `/api/citizen/reports/{id}` | Track reports |
| GET | `/api/citizen/status` | Public service status, interruptions, notices |

## Simulation and local mocks

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/scenarios` | The seven assigned scenarios and last results |
| POST | `/api/scenarios/{id}/run?variant=positive|negative` | Reset data and run scenario; returns checks + messages |
| POST | `/api/simulation/reset` | Reseed synthetic data |
| GET | `/api/mock/status` | Mock partner policies and inbox (mock mode) |
| POST | `/api/mock/policy` | e.g. `{"values":{"T2.closure":"reject","T5.route":"no_route","E5.available_kw":10,"E5.source_state":"expired"}}` |
| POST | `/api/mock/e1/supply-status` | E1 → W3 supply event |
| POST | `/api/mock/c3/hydrant-assess` | C3 → W1 task |
| POST | `/api/mock/a4/irrigation-assess` | A4 → W3 task |
| POST | `/api/mock/b2/report-review` | B2 → W5 task |

The synthetic run and reset endpoints return HTTP 409 in Hub mode to protect persisted delivery state.

## W4 route recovery (local simulation only)

Read GET /api/maintenance/{request_id}/recovery before each manual retry.
The returned object contains the request ID, status, reason_code, hold_reason,
route_retry_eligible, closure_retry_eligible, expected_task_id, remaining_assessments
and effective road_state_version. Eligibility describes the workflow. Authorization
is checked separately. A NO_ROUTE reason can be present while retry is eligible.

POST /api/maintenance/{request_id}/retry-route requires an X-API-Key header
matching WATER_OPERATOR_KEY and the following JSON body, using the exact
expected_task_id returned by the GET.

```json
{"expected_task_id":"cf0e58db-8aaf-48fb-92d9-889e784a8a2a"}
```

Configure a distinct, nonempty ASCII operator key in the local environment.
An empty setting disables manual retries. Hub, webhook, inbound and development
credentials cannot authorize this operation. No operator key is sent to partners.

* 200 returns the updated recovery object. A Hub request can be route_requested.
  Mock responses can immediately produce crew_en_route or route_unavailable.
  A successful HTTP request does not guarantee an available route.
* 403 indicates missing or invalid operator authorization. 409 indicates a
  superseded task ID, missing effective closure, exhausted limit or ineligible
  maintenance. Re-read the recovery object before another operator decision.
* 400 indicates an unknown maintenance ID. 422 indicates invalid request shape.

Only route_unavailable is manually retryable, with an active leak, no prior
dispatch or repair, and remaining budget. Where a segment is mapped, the
matching T2 publication must be effective and reopening must not be pending.
A new T5 task supersedes the previous assessment. Transport retries retain
the same task and message identities. The local limit is four assessments
per maintenance request including the first and any automatic replans.

POST /api/maintenance/{request_id}/request-closure retains its evidence query
parameter. W4 permits initial assessment, rejected/failed/cancelled/timed-out
or stale closure review, or fresh review after reopening, supersession or
expiry of an unpublished approval. The segment must be open with no queued
road changes. Completed, resolved, dispatched and repaired requests are blocked.
A successful review still needs matching T2 evidence. Invalid transitions give 409.

POST /api/maintenance/check-expiry runs one reconciliation pass and returns
reopen_requested (a list of request IDs). After TASK_TIMEOUT_SECONDS from
completion or effective start, whichever is later, missing T2 publications
produce one HOLD timeline entry per task. Delayed valid evidence is still accepted.
Only confirmed expired closures can generate expiry reopening requests.
Terminal failures have a TASK_TIMEOUT_SECONDS cooldown. Closure reviews and
reopenings each have a separate four-request limit. A completed reopening task
without a publication stays on hold for Transportation reconciliation.
No maintenance scheduler is installed.
