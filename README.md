# Smart City · Water Management Module (`water`)

The Water sector simulates leaks, water quality, service interruptions, repairs and demand decisions. Five agents exchange recorded handoffs through a shared adapter. The English dashboard displays synthetic infrastructure, agent decisions and partner traffic. No physical equipment is controlled.

**Release review · 19 December 2026.** All 441 tests, both Management cases and all 16 built-in variants passed locally. Live Hub and partner verification remain pending external access and joint tests.

[Release evidence](evidence/INTEGRATION_TEST_EVIDENCE.md) · [V3.0 checklist](docs/TASK_2_9_INTEGRATION.md) · [Central Integration handover](docs/INTEGRATION_HANDOVER.md) · [GitHub contributions](evidence/management/contributions.md)

## Windows PowerShell quick start

Clone the GitHub repository or use the submitted project folder. Run the following from its root with Python 3.13 available as `python`. A fresh virtual environment avoids changes to the system interpreter. No activation or frontend build is needed.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip check
$env:PYTHONUTF8 = '1'
$env:INTEGRATION_MODE = 'mock'
$env:WATER_DB_PATH = ':memory:'
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider
```

Keep the same shell for the demo. The server creates a persistent local database under data. Environment variables override the [environment template](.env.example) values copied into a private .env file.

```powershell
$env:WATER_DB_PATH = 'data/water.db'
.\.venv\Scripts\python.exe -B -m uvicorn water_app.main:app --host 127.0.0.1 --port 8005
```

## Demo walkthrough

1. Open `http://127.0.0.1:8005/health` and confirm status ok, version 3.0 and integration_mode mock. Open `http://127.0.0.1:8005/` and check the **Local Mock** badge. Interactive API documentation is at `/docs`.
2. Review **Overview**, **Network Map** and **Water Monitoring**. Open **Simulation Lab** and follow the [Management playback steps](#run-the-cases-in-simulation-lab) below. Each scenario resets the synthetic baseline. Inspect the result before starting another.
3. For the unavailable route, open **Incidents & Maintenance** to see the dispatch hold and retry eligibility. Repeat the case with **Manual Entry** to compare outcomes.
4. Run the positive and negative **Five-agent emergency** variants. Expand **Scenario checks** and **Recorded agent work**. Compare **AI Agents**, **Citizen Services**, **Sector Integrations** and **Technical Logs** after each run. A passing negative run confirms the expected hold or rejection.
5. Select **Reset data** to restore the baseline. Stop Uvicorn with Ctrl+C.

## Combined five-agent water emergency

Simulation Lab includes `SCN-water-emergency-01`. It reuses the V3.0 R03, R14, R20 and R22 workflows and the existing fixture IDs. W1 verifies a leak from two consecutive pressure/flow samples; W2 raises a major turbidity alert; W3 reduces modeled irrigation availability and checks E1/E5 pump capacity; W4 requests T2 closure approval and a T5 route; W5 publishes service notices from the agents' actual handoffs. The recorded run exposes internal handoffs, decisions with reasons, and both directions of external partner messages.

Run either variant from **Simulation Lab → Built-in scenarios**. The result includes per-check details and a **Recorded agent work** panel. Each run starts from reset fixture state, so the variants can be repeated in either order.

| Variant | Expected result | Actual result captured by the scenario checks |
|---|---|---|
| `positive` | E1/E5 support the 12 kW assessment; T2 approves closure; T5 returns a route; W4 records repair and road reopening. The leak closes, but W2's quality incident and advisory stay active until two fresh complete normal quality samples arrive. W5 then publishes restoration. | **12/12 checks passed.** The run records 50 internal activity rows, 9 decisions and 78 message rows. Both incidents close; zone service returns to normal after quality restoration. [API/state capture](evidence/scenario_2_7_results.json) · [Browser screenshot](evidence/screenshots/task-2-8/emergency-positive.png) |
| `negative` | E5 reports insufficient capacity and T5 returns `NO_ROUTE`. W3 holds redistribution; W4 leaves repair unassigned; leak and quality incidents remain open and W5's citizen warnings remain visible. | **8/8 checks passed.** The run records 30 internal activity rows, 8 decisions and 49 message rows. No crew dispatch occurs; both incidents remain open and service stays advisory. [API/state capture](evidence/scenario_2_7_results.json) · [Browser screenshot](evidence/screenshots/task-2-8/emergency-negative.png) |

These are local mock results. They do not represent joint partner acceptance or live system operation. The scenario is additive: original Management inputs and V3.0 contracts/schemas are unchanged.

## Management scenario cases

Both version `1.0` input files run `SCN-water-road-01` (Pipe Burst & Road Closure) in local mock mode. They use
the same fixture baseline, E1 energy supply at 15 kW, T2 closure policy `approve_with_evidence`, and fixed
simulation time `2026-12-10T19:44:12+02:00`. For `PIPE-DEMO-01` in `ZONE-DEMO-01`, reading 1 is 200 kPa at
18 L/s and reading 2 is 195 kPa at 19 L/s. The only input difference is `T5.route`.

W1 verifies the leak, W3 assesses distribution, W4 coordinates maintenance, and W5 publishes service updates.
W2 does not process water quality in these cases. Use the dashboard and network map to review affected assets, then open
Simulation Lab to reproduce the decisions. The External Partners panel shows messages recorded for each participant.

| Partner | Sector and case responsibility |
|---|---|
| T2 Road Status | Transportation and Mobility, R03. Reviews closure and reopening requests and publishes road state. |
| T5 Transportation Coordination | Transportation and Mobility, R03. Returns a repair route or rejects the request with `NO_ROUTE`. |
| E1 Energy Monitoring | Energy, R14. Publishes the simulated 15 kW supply status. |
| E5 Energy Optimization | Energy, R14. Assesses W3's pump-capacity request. |
| C1 Intake and Assessment | Emergency and Crisis Response, R20. Receives the verified incident. |
| A4 Resource Planning | Agriculture and Food Security, R22. Receives updated irrigation availability. |

### Expected vs actual results

The actual results below were captured from the running case API. Each execution record includes the API
checks, participating agents, agent activity, Transportation responses, and final maintenance, road, and incident states.

| Case | Expected outcome | Actual outcome | Evidence |
|---|---|---|---|
| A · [scenario_success.json](docs/scenario_cases/scenario_success.json) · `T5.route = ok` | Assign `ROUTE-MOCK-002` with a 235-second ETA, dispatch the crew, complete the repair, and reopen the road. | **14/14 checks passed.** W4 recorded simulated crew dispatch on `ROUTE-MOCK-002` with a 235-second ETA. Maintenance completed, the incident resolved, and the road reopened at version 3. | [API capture](evidence/management/scenario_success_result.json) · [Execution screenshot](evidence/screenshots/scenario-playback-success.png) |
| B · [scenario_unavailable.json](docs/scenario_cases/scenario_unavailable.json) · `T5.route = no_route` | Keep T2 closure approval, receive `NO_ROUTE`, and hold crew dispatch with no route or repair completion. | **11/11 checks passed.** T5 rejected the route request with `NO_ROUTE`. The route stayed `null`, maintenance stayed `route_unavailable`, and the road remained closed at version 2. | [API capture](evidence/management/scenario_unavailable_result.json) · [Execution screenshot](evidence/screenshots/scenario-playback-unavailable.png) |

Case B displays “Transportation could not provide a valid repair route (NO_ROUTE). Crew dispatch is on hold.”
A passed Case B means the dispatch hold behaved as expected.

### Run the cases in Simulation Lab

1. **JSON Playback.** Open **Simulation Lab → Scenario Playback → JSON Playback**. Use **Upload Scenario File**
   to select either case. Check **Preview Inputs**, then select **Run Scenario**. Review the participating agents,
   execution timeline, and final outcome.
2. **Manual Entry.** Open **Manual Entry** and keep the prefilled pipe, readings, and timestamp to reproduce the
   supplied cases. Select **Route Available** for Case A or **Route Unavailable** for Case B, then select
   **Run Scenario**. Both modes submit the same versioned payload to `POST /api/scenario-cases/run`.
3. **Reset and recovery.** Each valid case resets and seeds the standard simulation baseline before applying the
   routing policy. Run either case first. **Reset data** also restores the standard simulation outside the case
   workflow. **Previous runs** shows earlier results from the current page session.
4. **Malformed JSON.** File parsing and structure validation happen before it can be run. An invalid file shows
   an error without changing the simulation. Select a valid case to continue. The API also validates case
   inputs before resetting state.

To run a case directly from PowerShell, send the JSON file while the demo server is running.

```powershell
Invoke-RestMethod -Method Post -Uri 'http://localhost:8005/api/scenario-cases/run' -ContentType 'application/json' -InFile '.\docs\scenario_cases\scenario_success.json'
```

### Verification evidence

The [release report](evidence/INTEGRATION_TEST_EVIDENCE.md) links the full [JUnit results](evidence/pytest_report.xml), [441 passing tests](evidence/pytest_passed_tests.txt), [16 built-in results](evidence/scenario_results.json), [five-agent traces](evidence/scenario_2_7_results.json) and [partner message samples](evidence/partner_messages_v3.json).

The release adds per-zone state, durable workflow and route recovery, observation deduplication, delivery reconciliation and a background scheduler. The scheduler resumes pending jobs, checks deadlines, applies road updates and evaluates expiry. The dashboard shows pending work and recovery eligibility. See the [desktop and mobile review](evidence/screenshots/task-2-8/).

## Architecture

```
            ┌──────────────── Water module (this repo) ────────────────┐
 Browser ──►│ FastAPI  /api/*  /health  /v1/webhook (optional push)     │
            │    │                                                      │
            │    ▼                                                      │
            │  W1 Pressure&Flow  W2 Quality  W3 Distribution  W4 Maint. W5 Citizen
            │    └───────── hand-offs (agent_activity) ─────────┘       │
            │                       │                                   │
            │          Shared IntegrationAdapter                        │
            │   envelope · validation · authorisation · dedupe ·        │
            │   freshness · TASK lifecycle · message log (SQLite)       │
            │                       │                                   │
            │        ┌──────────────┴──────────────┐                    │
            │   MockTransport                 HubTransport              │
            │   (local partner mocks)   agents, incidents, events      │
            └────────┼────────────────────────────┼────────────────────┘
                     ▼                            ▼
       T2 T5 E1 E5 A4 ED1 C1 C3 B2 (mock)   Integration Hub → partner teams
```

* `INTEGRATION_MODE=mock` (default): partners run locally. Mock incident IDs use a Water-specific suffix and cannot be replayed to the Hub.
* `INTEGRATION_MODE=hub`: use the Management-provided `HUB_URL` and scoped `HUB_API_KEY`. Water registers its
  five agents, uses Hub-issued incident IDs, and stores the polling cursor in SQLite. Polling is available by default.
  Configure a separate `HUB_WEBHOOK_API_KEY` to enable Hub delivery at `POST /v1/webhook`. Use a persistent
  Water database in Hub mode to resume polling after restart. [API details](docs/API.md)

## The five agents

| Agent | Wire ID | Main responsibilities |
|---|---|---|
| W1 Pressure & Flow | `water.pressure-flow` | Leak detection/verification (2 consecutive fresh abnormal readings), `water.leak.detected`, `water.incident.verified` → C1, answers `water.hydrant.assess` from **dedicated hydrant fixtures only** |
| W2 Water Quality | `water.water-quality` | Chlorine / turbidity / pH classification, `water.quality.alert` + `water.incident.verified` → C1 |
| W3 Distribution & Load | `water.distribution-load` | Irrigation availability → A4, irrigation assessment for A4, E1 supply status, E5 capacity requests, consumption summary → ED1, simulated redistribution (HOLD when power is unknown/expired/insufficient) |
| W4 Maintenance Dispatch | `water.maintenance-dispatch` | Closure review request → T2, route → T5, tracks `road.closed`/`road.reopened`, reopen request after repair or expiry. **Never approves or publishes closures.** |
| W5 Citizen Support | `water.citizen-support` | Synthetic citizen reports (PII rejected), verification via W1, public service status, `water.report.review` for B2 (no contamination inferred) |

The implemented and tested internal handoffs are W1→W3, W1→W4, W2→W3, W2→W5, W3→W5, W4→W3, W4→W5, and W5→W1.
See the [agent reference](docs/AGENTS.md) for details.

## Integration status

| Link | Water side | Tested against |
|---|---|---|
| R03 Transportation (Phase 1) | Implemented | Local mock T2/T5 — **joint test pending** |
| R22 Agriculture (Phase 1 event, Phase 2 assess) | Implemented | Local mock A4 — **joint test pending** |
| R14 Energy | Implemented | Local mock E1/E5 — **joint test pending** |
| R19 Education | Implemented | Local mock ED1 — **joint test pending** |
| R20 Emergency | Implemented | Local mock C1/C3 — **joint test pending** |
| R21 Waste | Implemented | Local mock B2 — **joint test pending** |
| R09 Healthcare | No direct interface (by design: via R20 → R11) | Test asserts no message targets `healthcare` |

Local mock runs exercise the Water workflows. Fake Hub tests exercise controlled HTTP and recovery behavior.
Live partner acceptance remains pending.

## Release limits and external dependencies

Follow the [central startup checklist](docs/INTEGRATION_HANDOVER.md) only with authorization. Hub mode starts network traffic. Use a separate persistent database and Management-approved ENABLED_LINKS. Access, scoped keys, partner registry, GIS fixtures, test windows and bilateral evidence remain outstanding. The [verification checklist](docs/TASK_2_9_INTEGRATION.md) distinguishes local checks from controlled Fake Hub tests and lists each direction. The local PDF pack is distributed separately by Management.

## Team Members and Contributions

The Smart City Water Management System was developed collaboratively
by five team members. Each member contributed to the implementation
of the system, with individual contributions documented through
GitHub commits.

| Team Member | GitHub Account | Main Contribution | Evidence |
|---|---|---|---|
| Rama Jubeh | [ramaaljubah](https://github.com/ramaaljubah) | System development, dashboard enhancements, management scenario playback, and workflow recovery | [Commit](https://github.com/ramaaljubah/smart-city-water-management/commit/0d09b9fcb62687cddd9564037825ea4e26a838da) |
| Sama Atawneh | [SamaAtawneh](https://github.com/SamaAtawneh) | Initial system implementation and repair workflow improvements | [Commit](https://github.com/ramaaljubah/smart-city-water-management/commit/5283b00db5b1d7f68d2f92aca40c8582fa091c1d) |
| Fatima Issa | [fyhyy205-ui](https://github.com/fyhyy205-ui) | Integration Hub reconciliation and recovery mechanisms | [Commit](https://github.com/ramaaljubah/smart-city-water-management/commit/42171b3da51f1754411e04c51f5255bfebb243c5) |
| Renad Qashqesh | [renad1942003-byte](https://github.com/renad1942003-byte) | Automatic background scheduling and system automation | [Commit](https://github.com/ramaaljubah/smart-city-water-management/commit/eeb616f02d511f51a4e5d9b4adc47212ef3b99f7) |
| Rahaf Abu Areesh | [rahafabuareesh437-maker](https://github.com/rahafabuareesh437-maker) | Five-agent emergency scenario implementation and agent collaboration | [Commit](https://github.com/ramaaljubah/smart-city-water-management/commit/c5bc226a1d57d0e73fc938f46ca662e4d573937d) |

All five team members are listed as GitHub contributors.
Individual contribution evidence is available through the
linked commits and the repository contribution history.

### Contribution Evidence

- [GitHub Contributors](https://github.com/ramaaljubah/smart-city-water-management/graphs/contributors)
- [Complete Commit History](https://github.com/ramaaljubah/smart-city-water-management/commits/main/)
- [Detailed Contribution Records](evidence/management/contributions.md)

## Final Task 2 Submission

The Water Management sector implementation covers Tasks 2.1–2.10
and includes the five collaborating AI agents, operational
dashboard, database integration, scenario playback, error recovery,
and V3.0 integration services.

The implementation and supporting documentation have been
published on the main branch.

### Published Implementation Revision

- Branch: main
- Commit: [b2a4e90](https://github.com/ramaaljubah/smart-city-water-management/commit/b2a4e903a7df8b0c32091a87ac16e7af0523dec8)
- Commit message: Finalize Water Management Task 2 submission

### Verification Results

| Verification | Result |
|---|---|
| Automated Tests | 441/441 Passed |
| Management Case A | 14/14 Passed |
| Management Case B | 11/11 Passed |
| Built-in Scenario Variants | 16/16 Passed |
| Scenario Assertions | 112/112 Passed |
| Manual Entry and JSON Playback | Passed |
| Reset and Recovery | Passed |
| Malformed JSON Handling | Passed |
| Five-Agent Collaboration | Passed |

### Integration Status

The Water Management sector is ready for Management review
and integration handover.

Local integration testing has been completed using simulated
partner responses. Live Integration Hub registration, message
delivery, and joint partner verification remain pending
authorized external access and coordination with the Integration Team.

### Supporting Documentation

- [Integration Test Evidence](evidence/INTEGRATION_TEST_EVIDENCE.md)
- [Integration Checklist](docs/TASK_2_9_INTEGRATION.md)
- [Integration Handover](docs/INTEGRATION_HANDOVER.md)
- [Management Scenario Evidence](evidence/management/)
- [Partner Message Samples](evidence/partner_messages_v3.json)
- [Dashboard Screenshots](evidence/screenshots/task-2-8/)
- [Five-Agent Scenario Results](evidence/scenario_2_7_results.json)
- [Automated Test Report](evidence/pytest_report.xml)

## Repository layout

```
water_app/            backend (FastAPI) – agents/, integration/, contracts.py, scenarios.py, db.py, world.py
frontend/             dashboard (vanilla HTML/CSS/JS, no build step, works offline)
fixtures/             synthetic infrastructure + baseline data
tests/                pytest suite
docs/                 API and agent documentation, V3.0 schemas and examples, runnable scenario_cases/
evidence/             Management case captures, screenshots, built-in scenario results, pytest reports
scripts/              generate_docs.py, screenshots.py
```
