# The five Water agents

All agents subclass `water_app/agents/base.py::Agent`, are registered at start-up with their exact wire IDs, expose
state (`idle | active | waiting | error`), last action and counters (`GET /api/agents`), and talk to each other and
to other sectors only through the shared `IntegrationAdapter`.

## Internal collaboration

| Lane | Trigger | Context passed |
|---|---|---|
| W1 → W4 | Leak verified | incident, pipe, reading → W4 opens a maintenance request |
| W1 → W3 | Leak verified | zone → W3 marks interruption, cuts irrigation availability (20→8), asks E5 for pump capacity |
| W2 → W3 | Unsafe / restored quality | zone, quality state → W3 republishes availability (null when unsafe) and holds allocations |
| W2 → W5 | Quality alert / restoration | zone advisory → public status |
| W3 → W5 | Interruption, redistribution plan or HOLD | service state, restoration ETA |
| W4 → W5 | Crew en route / repair complete | service state, restoration ETA |
| W5 → W1 | Citizen or waste report | W1 matches against fresh sensor records and replies |

Each hand-off is published as an `agent_activity` envelope (`payload.action = local_handoff`,
`counterpart_agent_id`) and stored in `agent_activity`; decisions (`HOLD`, `LEAK_VERIFIED`, …) are stored in
`decisions` and, when they matter to partners, published as `agent_activity` with `action = local_decision`.

## W1 – Pressure and Flow (`water.pressure-flow`)

* Classifies each pressure/flow reading against the pipe baseline: `pressure_drop` (< 60 % of baseline) or
  `leak_signature` (also flow > 130 %).
* **Verification:** two consecutive, fresh, abnormal readings from a known pipe. One reading → `suspected` only.
  Stale or future-dated readings are never used.
* On verification: incident record (`POST /v1/incidents`), `water.leak.detected` (platform),
  `water.incident.verified` → C1 (R20), hand-offs to W4 and W3.
* `water.hydrant.assess` provider: dedicated hydrant fixtures only, within `radius_m`, fresh hydrant-sensor pressure.
  The shared `FIX-HYDRANT-01` fixture is `HYD-DEMO-01` at latitude 31.53 and longitude 35.10 with 200 kPa.
  Other synthetic hydrants in the map are local display fixtures. The fixture clock supplies observation and
  validity timestamps. A restart preserves those timestamps. An assessment returns an empty list when no eligible
  hydrant is in range, and `STALE_DATA` when eligible hydrants are nearby but none has usable fresh pressure.

W2 tracks each reported quality parameter at its own observation time. Partial samples can raise an evidenced
alert. A safe state or restoration requires fresh observations for all configured parameters. Historical merged
snapshots remain in SQLite for review and do not count as independent measurements.

W3 stores E1 supply by facility and optional asset. A pump plan requires fresh E1 evidence and corroborating E5
capacity that both cover the request. R22 keeps zero allocations, and returns null when valid availability cannot
be confirmed. Republishing availability preserves the original allocation's validity.
* Answers W5's report verification requests (`verified` / `not_confirmed` / `unverified`).

## W2 – Water Quality (`water.water-quality`)

| Parameter | normal | minor | major | critical |
|---|---|---|---|---|
| Turbidity (NTU) | ≤ 1 | ≤ 4 | ≤ 10 | > 10 |
| Free chlorine (mg/L) | 0.2 – 5 | 0.1 – 0.2 | < 0.1 or > 5 | – |
| pH | 6.5 – 8.5 | 6.0–6.5 / 8.5–9.0 | other | < 5 or > 10 |

* Rejects unknown sensors and physically impossible values; ignores stale readings.
* Major/critical: incident, zone `unsafe`, `water.quality.alert` per affected parameter + `water.incident.verified`
  (`category: water_quality`) → C1. Minor: monitored locally.
* Restores `safe` only after two consecutive fresh normal readings (no fabricated safe-water status).
* No direct message to Healthcare (R09 is indirect via Emergency).

## W3 – Distribution and Load (`water.distribution-load`)

* Publishes time-bounded `water.irrigation.availability` per zone (window, `observed_at`, `valid_until`).
* Answers `water.irrigation.assess` with actual availability and quality – an assessment, not a reservation.
* Stores `energy.supply.status` from E1; requests `energy.capacity.assess` from E5; plans **simulated**
  redistribution only when E5 says `available`, the result is fresh, and E1's status is valid. Otherwise HOLD.
* Publishes `water.consumption.summary` (zone aggregate, provenance required) to ED1.

## W4 – Maintenance Dispatch (`water.maintenance-dispatch`)

Maintenance request states:

```
assessing → closure_requested → closure_under_review → closure_approved → route_requested → crew_en_route
          → repair_completed → reopen_requested → reopen_approved → completed
     side exits: closure_rejected (no route requested) · route_unavailable · closure_timeout · reopen_rejected
```

* Requests closure review (with `evidence_ref` = incident ID) from T2 and a route from T5 avoiding the segment.
* Tracks T2's versioned `road.closed` / `road.reopened`; ignores older versions.
* Requests reopening when the repair completes or when `effective_until` passes (`POST /api/maintenance/check-expiry`).
  During expiry-driven reopening, a pending repair keeps its status and reason. When T2 confirms the road is open,
  `closure_state` becomes `reopened`. A repair on hold keeps `route_unavailable` and its open incident.
* Completes maintenance and resolves the incident when repair completion has been recorded and the road is open
  or there is no road closure to clear. W3 reassesses distribution and W5 receives a maintenance notice at that point.
* Never approves or publishes closures.

## Zone service precedence (Task 2.1)

The V3.0 Water guide sections 1 through 4 assign responsibilities and R14/R22 evidence rules.
The following ordering is local policy for the single public status field.

* W1 verifies leaks. W2 owns quality and its restoration evidence. W4 closes only
  the repaired incident after any required road reopening. W3 owns the zone
  capacity assessment. W5 publishes the shared SQLite projection and notices.
* An open quality incident or unsafe quality takes priority as `advisory`.
  Quality freshness is separate. Unknown quality cannot authorize irrigation.
* Pending or held distribution yields `interrupted`. Otherwise, active leaks
  and unfinished maintenance give `repair_in_progress` when all have dispatched
  crews, `reduced` with confirmed capacity, or `interrupted` without it.
  Only a zone free of those conditions returns to `normal`.
* The ETA estimates maintenance completion only, including during an advisory.
  It uses the latest outstanding dispatch estimate (departure + route + three hours).
  Missing assignments, superseded closures and completed work supply no ETA.
* Recording repair invalidates the previous zone assessment immediately. W4
  hands off to W3 at close-out for a new R14 assessment. The W4 restoration
  notice identifies this workflow. Its status can still be interrupted until
  W3 confirms capacity. Each new assessment supersedes the previous one for
  the whole zone. Only its local pending ID can accept a result. Unscoped
  pump queries have no effect on public status.
* R14 checks E1 and E5 at decision time. A hold needs a new successful assessment.
  Repair never increases R22 volume or extends validity. Fresh allocation and
  safe quality evidence remain required. On startup SQLite rebuilds the public
  projection from incidents, maintenance history, quality and distribution.

## W5 – Citizen Support (`water.citizen-support`)

* Accepts synthetic reports with `category`, `zone_id`, optional `asset_id`, short description. Fields such as
  `name`, `phone`, `email`, `national_id`, `address` and descriptions containing contact data are rejected.
* Sensor-measurable categories are verified by W1; quality categories are matched against W2's verified alerts.
* Publishes public status per zone (service state, quality, restoration ETA) and a notice feed.
* `water.report.review` provider for B2: verifies/rejects, returns `report_state` + `reason_code`, and never
  changes quality state or raises contamination alerts.

## Incident and handoff recovery (Task 2.2)

W1 and W2 commit the original incident POST body, sensor evidence and local safety
state before contacting the Hub. An unconfirmed leak interrupts service and holds
irrigation. An unconfirmed quality alert remains unsafe. The sensor API returns
503 while creation is unresolved. No Hub identifier or maintenance is fabricated.
The incident message log distinguishes pending, confirmed, failed and local_mock.
Hub confirmation means creation only. Event and task outboxes track delivery separately.

SQLite workflow_jobs stores the original sender message and serializable execution
context. Pending work becomes processing, then completed or failed. Each handler
commits its effects, child jobs and successful receipt together. Failed attempts
roll back to a savepoint and record error activity. Caller and sibling work can
finish independently. W5 report verification stores report data in place of a
process-local callback. Recovery assumes one Water service owner per SQLite file.

Automatic retries use the original message and correlation IDs after 2, 10 and
30 seconds. Hub polling and the mock application worker run due jobs. Startup
also resumes interrupted work. A new verification can retry unfinished local
handoffs early. Work is scoped to the original Hub URL or local mock mode.
GET /api/workflows/unresolved lists pending, processing and failed work, including
attempt counts, next retry and failure details. A failed job without a scheduled
retry needs operator review. After correcting the cause, an operator with an
existing service instance can call svc.adapter.work.retry_failed(message_id)
under svc.lock to authorize another bounded cycle. The original request is retained.
Never edit incident IDs or delete the journal to retry a request.

## Observation identity and ordering (Task 2.3)

The local W1 and W2 sensor endpoints accept an optional observation_id of up
to 128 characters. V3.0 events keep their original payloads. The following
rules apply within each sensor kind and asset.

* A supplied ID identifies one immutable sample. Repeat the same ID and values
  on retry. An explicitly supplied timestamp must match the original instant.
* Without an ID, a supplied observed_at identifies each measured field at
  that UTC instant. Equivalent offsets compare equal. A partial quality
  packet can add a new field without recounting a repeated one.
* Without either input, each call is an independent synthetic acquisition
  identified by its SQLite reading sequence. This preserves the simulation
  API and frozen-clock scenarios. Identical untimed retries are indistinguishable
  from new acquisitions. Supply a stable ID or time for retry protection.
* Exact fresh retries return duplicate. An expired retry remains stale_reading.
  A conflicting value or time for a claimed identity rejects the entire packet
  with HTTP 409 and preserves the original evidence. A retry can resume due
  workflow jobs without adding a measurement.

SQLite stores original values and a UTC ordering key at microsecond precision.
The reading sequence breaks ties between independent samples. Legacy rows
receive ordering keys only. Existing records lack reliable client identities.
Stale, future and superseded fields stay in history and cannot later supply
verification or recovery evidence. A quality sample can be newer for one
parameter and historical for another. Each field retains its own freshness.

W2 tracks the highest major or critical severity per affected parameter on
the open incident. New affected parameters and higher levels trigger W3 and
W5 handoffs, R20 alerts for changed parameters and one verified incident
update with the peak severity. Unchanged levels generate no repeat alerts.
A pending creation job retains additional verified escalations until the Hub
returns its ID. All updates reuse the incident and workflow correlation.
Restoration requires current normal values for every configured parameter
and two consecutive fresh independent normal observations for each affected
parameter after its alert. Zone service is then recomputed with remaining leaks.

## W4 recovery and dispatch policy (Task 2.4)

W4 reads its outstanding assessment and retry budget from SQLite tasks and
the maintenance timeline. A NO_ROUTE result leaves the leak open. A new
assessment needs an explicit authorized operator retry, a new authorized
closure cycle, or newly effective road evidence. Replaying the same road
version has no effect. See API.md for the local recovery operations.

T5 receives the existing R03 payload. The expected version stays in local
task context. For mapped repairs the affected segment determines relevance.
For repairs without a mapped segment W4 follows the mock T5 network maximum
version. No inferred segment geometry is used. W4 reconciles only the latest
effective publication after a complete polling batch. A newer closure can
trigger planning, but cannot transfer approval from an older version.
Reopening ends the work window and requires a new review before dispatch.

A current T5 result can wait for matching effective T2 evidence. Dispatch
requires the latest unexpired assignment, the incident-bound closure task,
matching reference, version, segment and effective window, and no earlier
dispatch. Route validity governs dispatch. A changed road after dispatch
retains the crew assignment, records STALE_DATA and removes the ETA. Manual
reconciliation is required. W4 cannot cancel or redispatch the crew.
A previously dispatched crew can record repair during an expiry reopening
request, but the incident stays open until matching T2 reopening evidence.
Only completed maintenance starts W3 post-repair reassessment.

## Automatic background scheduling (Task 2.6)

FastAPI starts one serialized reconciliation scheduler when the application lifespan
starts and stops it before shutdown completes. `WATER_SCHEDULER_ENABLED` controls
the scheduler (default `true`); `WATER_SCHEDULER_INTERVAL_SECONDS` sets its pass
interval (default 2 seconds, minimum 0.05). Hub transport polling retains its
separate `HUB_POLL_SECONDS` interval. The application does not start the scheduler
while pytest is running so frozen-clock tests and scenarios remain deterministic.

Each pass resumes durable workflow jobs, sweeps task timeouts, applies due SQLite
road-state publications, checks closure expiry, and assesses current route,
allocation, and energy validity through the agent's existing expiry checks. Hub polling continues to flush
durable Hub outboxes and recover connectivity using the existing transport. All
work uses existing agent reconciliation and retry methods; SQLite remains the
source of pending work across restarts. A pass failure is logged and recorded for
that operation, while remaining operations and later passes continue. The
scheduler has a non-overlap guard and serializes state changes through the service
lock. Route reassessment remains subject to W4's existing eligibility policy:
effective road evidence may trigger it, while a timeout or expiry alone does not
authorize a duplicate route request. Expiry assessments do not create replacement
partner requests without the existing eligibility rules.
