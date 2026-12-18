# Water integration verification · Task 2.9

19 December 2026 · Base c5bc226 with local Task 2.8 UI changes · No live traffic

**Disposition.** Water passed the local workflow and controlled transport checks below. All six partner approvals remain open. No live endpoint, credentials or partner session was used. No change to runtime behavior was warranted.

## Sources and scope

Management distributes these three PDFs separately. [Final release evidence](../evidence/INTEGRATION_TEST_EVIDENCE.md) records the clean rerun.

- Student Integration Guide (`00_Student_Integration_Guide_EN.pdf`), pp. 1–2, assigns the phases and requires joint evidence.
- Shared Technical Reference (`01_Shared_Technical_Reference.pdf`), §§2–6 and 9–10, governs envelopes, endpoints, timing, ownership, payloads, fixtures and scenario chains.
- Water guide (`05_Water.pdf`), pp. 1–5, identifies the agents, directed responsibilities, acceptance conditions and platform event.

## Relationship checklist

Every **Mock pass** covers Water and synthetic partners only. **Live blocked** applies to every direct row until Management enables that direction and both sides capture matching traces. Task arrows show requests. ACK and status return to the requester. Counts include repeated workflows across 18 isolated runs.

| ID / sector | Agents | Type and exact key | Expected behavior | Observed locally | Status |
|---|---|---|---|---|---|
| R03 Transportation | W4 → T2 | TASK transportation.road.closure.request | T2 reviews segment, interval and evidence | 5 completed, 1 APPROVAL_REQUIRED rejection prevented routing | Mock pass |
| R03 | T2 → W4 | EVENT transportation.road.closed | Match approval, segment, version and effective time before dispatch | 5 closed events. Sequencing tests held early and superseded work | Mock pass |
| R03 | W4 → T5 | TASK transportation.route.plan | Avoid closed segment, hold without route | 3 completed, 2 NO_ROUTE rejections. No dispatch on hold | Mock pass |
| R03 | W4 → T2 | TASK transportation.road.reopen.request | Request review on repair or expiry | 3 completed. Expiry path exercised in sequencing and recovery tests | Mock pass |
| R03 | T2 → W4 | EVENT transportation.road.reopened | Reconcile newer T2 evidence before closeout | 3 reopen events. Success case reached open version 3 | Mock pass |
| R22 Agriculture | W3 → A4 | EVENT water.irrigation.availability | Publish time-bounded advisory volume and quality | 21 events. 20 → 8 m³ and null under unsafe quality | Mock pass |
| R22 | A4 → W3 | TASK water.irrigation.assess | Bound by available volume and freshness | 12 m³ demand limited to 8, unsafe held, expired rejected | Mock pass |
| R14 Energy | E1 → W3 | EVENT energy.supply.status | Use independent, fresh supply and backup state | 9 events. Expired source blocked planning | Mock pass |
| R14 | W3 → E5 | TASK energy.capacity.assess | Check facility, pump, kW and window | 14 completions. 12/15 allowed a plan, 20/15 and unknown held. No actuation | Mock pass |
| R19 Education | W3 → ED1 | EVENT water.consumption.summary | Aggregate volume by zone and time with provenance | 1 dataset consumed by mock ED1. Missing source prevented publication | Mock pass |
| R20 Emergency | W1 → C1 | EVENT water.incident.verified | Report evidenced leak with incident context | 6 verified events | Mock pass |
| R20 | W2 → C1 | EVENT water.incident.verified | Report verified quality incident | 4 verified events | Mock pass |
| R20 | W2 → C1 | EVENT water.quality.alert | Include parameter, value, unit, time, severity and source | 4 alerts. Invalid pH and stale sample produced no alert | Mock pass |
| R20 | C3 → W1 | TASK water.hydrant.assess | Return fresh dedicated hydrants within radius | 2 completions including empty result, STALE_DATA and invalid radius rejections. No pipe substitution | Mock pass |
| R21 Waste | B2 → W5 | TASK water.report.review | Return classification and reason without alleging contamination | 2 completed, unknown source rejected, duplicate refused | Mock pass |
| Platform | W1 → platform | EVENT water.leak.detected | Report asset, zone, kPa, L/s and observation time without R ID | 6 events | Mock pass |
| R09 indirect | W2 → C1 via R20, C3 → H1 via R11 if indicated | No direct Water API | Keep one incident ID across authorized sectors | No direct R09 traffic. Emergency and Healthcare must verify R11 | Water boundary passed, joint trace blocked |

R03 and R22 availability are Phase 1. R22 assessment and the remaining direct links are Phase 2. The combined emergency exercises multiple links without adding a new relationship.

## Agents and internal work

| Alias and registered Water ID | Observed local handoffs | Responsibility checked |
|---|---|---|
| W1 `water.pressure-flow` | W4 ×6, W3 ×6 | Leak verification, repair initiation and interruption |
| W2 `water.water-quality` | W3 ×5, W5 ×5 | Unsafe and restored quality, allocation and advisory |
| W3 `water.distribution-load` | W5 ×19 | Interruption, redistribution or hold |
| W4 `water.maintenance-dispatch` | W5 ×6, W3 ×3 | Crew and completion notices, distribution reassessment after repair |
| W5 `water.citizen-support` | W1 ×2 | Check reports against sensor evidence |

All 52 local handoff records had corresponding active or processing activity from the receiving agent under the same correlation ID. The W4 → W3 repair path is present in the recorded messages in addition to the seven lanes listed in [AGENTS.md](AGENTS.md).

Partner IDs used by [the adapter catalog](../water_app/contracts.py) are listed below. The three PDFs use aliases for these partners. Obtain central registry confirmation before live routing.

| Alias | Configured wire ID |
|---|---|
| T2 | transportation.road-status |
| T5 | transportation.transportation-coordination |
| E1 | energy.energy-monitoring |
| E5 | energy.energy-optimization |
| C1 | emergency.intake-assessment |
| C3 | emergency.crisis-coordination |
| A4 | agriculture.resource-planning |
| B2 | waste.citizen-reports |
| ED1 | education.city-data |

## Test evidence

**441 passed in 98.82 s** with one Starlette TestClient deprecation warning. The following counts come from POSTing both [Management files](scenario_cases/) to `/api/scenario-cases/run` and both variants of each built-in to `/api/scenarios/{id}/run?variant=positive|negative` with FastAPI TestClient, a fresh mock service and in-memory SQLite per run.

| Scenario | Positive or available checks passed | Negative or unavailable checks passed |
|---|---:|---:|
| Management scenario_success.json / scenario_unavailable.json | 14 | 11 |
| SCN-water-road-01 | 14 | 7 |
| SCN-irrigation | 5 | 4 |
| SCN-building-fire | 5 | 3 |
| SCN-water-quality | 6 | 3 |
| SCN-drain-report | 4 | 3 |
| SCN-pump-capacity | 4 | 5 |
| SCN-city-learning | 3 | 1 |
| SCN-water-emergency-01 | 12 | 8 |

**112/112 checks across 18 runs.** Management success closed the repair. Unavailable routing left the road closed and crew on hold. The combined emergency cleared the quality advisory only after two fresh normal samples on success. Its negative path preserved the advisory and open leak.

### Wire validation

- Read 480 message rows. Ten were separate incident creation requests. Two inbound rows were intentionally refused (negative radius and duplicate report). Checked 468 accepted envelopes, including 303 agent activities, against the [16 Draft 2020-12 schemas](schemas/) using a local reference registry and format checker. Checked source and target modules, wire IDs, R ID, key and reply direction against the catalog.
- Payload validation had no errors. **276 mock envelopes failed the strict incident_id pattern only.** The local world assigns INC-YYYYMMDD-Wnnn. The local validator explicitly permits this namespace. The Hub requires INC-YYYYMMDD-NNNN. Keep these databases separate and never replay mock captures to the Hub. Strict schema checks on the Fake Hub posts below found no such mismatch.
- Task records grouped by task ID preserved correlation, relationship and incident context. 31 requests reached accepted then completed, 6 went directly to rejected, and 1 rejection ACK answered the excluded malformed radius request. Rejected tasks were terminal.
- Checked offset timestamps, observation and validity boundaries, ordered windows, WGS84 points, kPa, L/s, m, m³, kW and parameter-specific units through contract, observation, data semantics, hydrant and provenance tests. No conversion of unknown volume to zero.

### Transport and recovery

A second run of [Hub](../tests/test_hub.py), [task lifecycle](../tests/test_task_lifecycle.py), [workflow recovery](../tests/test_workflow_recovery.py), [route recovery](../tests/test_route_recovery.py), [road sequencing](../tests/test_r03_sequencing.py) and [scheduler](../tests/test_scheduler.py) tests passed **87/87**. These are included in the 441. An in-process observer captured outbound POST /v1/events calls handled by the test FakeHub. All **954 attempts** passed strict envelope validation (942 distinct message IDs, 674 incident-bearing attempts). This includes retry traffic. Counts are specific to this run.

| Interface | Expected behavior | Actual result | Status |
|---|---|---|---|
| GET /health, POST /v1/agents | Register five IDs idempotently, expose degraded readiness | Failed registration retried, mismatched response detected, poll failure surfaced | Fake Hub pass |
| POST /v1/incidents | Require Hub-issued ID, recover lost reply | Invalid replies stopped dependent work. Restart reused original identity | Fake Hub pass |
| GET /v1/events?since=0 | Persist opaque cursor only after batch processing | Restart resumed cursor. Invalid and conflicting batches held cursor | Fake Hub pass |
| POST /v1/events and optional module POST /v1/webhook | Durable acceptance, replay safety, separate delivery key | Duplicate effects suppressed, conflicting replay refused, polling recovered failed webhook | Fake Hub pass |
| Task delivery | 202 records receipt only, bind ACK and result, enforce 30/120 s deadlines | Invalid binding, incomplete result, timeout, late reply and out-of-order cases exercised | Fake Hub pass |
| [Event delivery](../tests/test_event_delivery.py) and reconciliation | Same identity on transient retry at 2/10/30 s, honor rate limits | Network failures, 503, invalid acceptance, exhaustion and restart covered in 22 tests | Controlled HTTP pass |
| Scheduler and pending jobs | Serialize passes, isolate failures, preserve work on restart | 4 scheduler tests passed. Separate non-pytest mock lifespan smoke injected one workflow exception, observed six calls including later successful passes and clean thread shutdown | Local pass |

See [central team startup and joint verification](INTEGRATION_HANDOVER.md) for configuration, evidence and release gates.
