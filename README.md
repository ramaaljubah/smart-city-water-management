# Smart City · Water Management Module (`water`)

> **Task 1 – System Foundation** · Integration Pack 3.0 · contract `schema_version 3.0`
>
> نظام إدارة المياه الذكي — نسخة أولية شغّالة: واجهة أمامية، Backend، قاعدة بيانات وبيانات محاكاة، الوكلاء الخمسة مع التواصل بينهم، وواجهات الربط مع القطاعات الأخرى وفق عقود V3.0.

A working, tested prototype of the Water Management sector: five AI agents (W1–W5) that collaborate through a
shared integration adapter, all seven cross-sector links (R03, R22, R14, R19, R20, R21 + indirect R09), a REST API,
a SQLite database with synthetic fixtures, the seven assigned crisis scenarios, and a dashboard.

**This is a software simulation.** No real valves, pumps, power reservations or personal data. Partner services are
**local mocks** until the Integration Hub and partner teams are reachable — see *Integration status* below.

---

## Windows PowerShell quick start

Install Git and Python 3.11 or later. These steps were verified with Windows PowerShell 5.1 and Python 3.13
in a temporary checkout with a fresh virtual environment. The execution policy setting applies to the current
PowerShell process and allows the virtual environment activation script to run.

```powershell
git clone https://github.com/ramaaljubah/smart-city-water-management.git
Set-Location .\smart-city-water-management
python -m venv .venv
Set-ExecutionPolicy -Scope Process -ExecutionPolicy RemoteSigned
. .\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

Run pytest from the repository root. `PYTHONUTF8` makes Python read the UTF-8 reference examples consistently
across Windows locales. The in-memory database gives the tests a disposable simulation state.

```powershell
$env:PYTHONUTF8 = '1'
$env:WATER_DB_PATH = ':memory:'
$env:INTEGRATION_MODE = 'mock'
python -B -m pytest -q -p no:cacheprovider
```

Start the demo in the same activated shell. The app creates `data/water.db` under the repository root for
persistent local state. The [example environment file](.env.example) lists the runtime defaults, and environment
variables override values loaded from `.env`.

```powershell
$env:WATER_DB_PATH = 'data/water.db'
python -B -m uvicorn water_app.main:app --host 127.0.0.1 --port 8005
```

Open `http://localhost:8005/` for the dashboard and `http://localhost:8005/docs` for interactive API documentation.
Both addresses are local to the machine running the demo. Open `http://localhost:8005/health` to check that the server is ready.

## Management scenario cases

Both version `1.0` input files run `SCN-water-road-01` (Pipe Burst & Road Closure) in local mock mode. They use
the same fixture baseline, E1 energy supply at 15 kW, T2 closure policy `approve_with_evidence`, and fixed
simulation time `2026-12-10T19:44:12+02:00`. For `PIPE-DEMO-01` in `ZONE-DEMO-01`, reading 1 is 200 kPa at
18 L/s and reading 2 is 195 kPa at 19 L/s. The only input difference is `T5.route`.

W1 verifies the leak, W3 assesses distribution, W4 coordinates maintenance, and W5 publishes service updates.
W2 has no role in either run. Transportation is an external partner, with T2 handling road status and T5
planning the repair route.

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

### Recorded Transportation partner message

The [saved positive execution trace](docs/examples/SCN-water-road-01.json#L338-L385) contains inbound message
`c28959c5-8814-449b-8e98-5677124f8322` from Transportation T5. The V3.0 message is a `task_status` with
status `completed` for `transportation.route.plan` under `R03`. It supplies `ROUTE-MOCK-002` with
`eta_s: 235` seconds. Its recorded origin is `local-mock`. W4 uses the completed result to assign the simulated crew.

The current suite passed **170 tests**. See the [JUnit report](evidence/pytest_report.xml) and
[passed-test list](evidence/pytest_passed_tests.txt). The [Task 1 integration evidence](evidence/INTEGRATION_TEST_EVIDENCE.md)
covers the built-in scenarios.

## What is in Task 1

| Requirement (Task 1) | Status | Where |
|---|---|---|
| Frontend | Dashboard, interactive city map, agent activity, integration monitor, citizen portal, crisis simulation, message log | `frontend/` |
| Backend structure | FastAPI app, service layer, agents, shared adapter, transports | `water_app/` |
| Database + mock data | SQLite (19 tables); synthetic pipes, zones, tanks, dedicated hydrants, pump, road segments, readings, consumption | `water_app/db.py`, `fixtures/water_fixtures.json` |
| 5 AI agents + communication | W1–W5 registered with exact IDs; internal hand-offs published as `agent_activity` through the adapter | `water_app/agents/` |
| Cross-sector APIs | 15 contract directions, TASK request → ACK → result, EVENT publish/consume, validation, idempotency, staleness | `water_app/integration/`, `docs/INTEGRATION_CONTRACTS.md` |

## Architecture

```
            ┌──────────────── Water module (this repo) ────────────────┐
 Browser ──►│ FastAPI  /api/*  /health  /v1/events (webhook, X-API-Key) │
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
            │   (local partner mocks)   POST /v1/events, /v1/incidents  │
            └────────┼────────────────────────────┼────────────────────┘
                     ▼                            ▼
       T2 T5 E1 E5 A4 ED1 C1 C3 B2 (mock)   Integration Hub → partner teams
```

* `INTEGRATION_MODE=mock` (default): partners are in-process mocks that follow the V3.0 contracts exactly.
* `INTEGRATION_MODE=hub`: messages go to `HUB_URL` (`POST /v1/events`, `POST /v1/incidents`, polling
  `GET /v1/events?since=`), and partners may also call this module's webhook `POST /v1/events`.
  Agent code is identical in both modes.

## The five agents

| Agent | Wire ID | Main responsibilities |
|---|---|---|
| W1 Pressure & Flow | `water.pressure-flow` | Leak detection/verification (2 consecutive fresh abnormal readings), `water.leak.detected`, `water.incident.verified` → C1, answers `water.hydrant.assess` from **dedicated hydrant fixtures only** |
| W2 Water Quality | `water.water-quality` | Chlorine / turbidity / pH classification, `water.quality.alert` + `water.incident.verified` → C1 |
| W3 Distribution & Load | `water.distribution-load` | Irrigation availability → A4, irrigation assessment for A4, E1 supply status, E5 capacity requests, consumption summary → ED1, simulated redistribution (HOLD when power is unknown/expired/insufficient) |
| W4 Maintenance Dispatch | `water.maintenance-dispatch` | Closure review request → T2, route → T5, tracks `road.closed`/`road.reopened`, reopen request after repair or expiry. **Never approves or publishes closures.** |
| W5 Citizen Support | `water.citizen-support` | Synthetic citizen reports (PII rejected), verification via W1, public service status, `water.report.review` for B2 (no contamination inferred) |

The implemented and tested internal handoffs are W1→W3, W1→W4, W2→W3, W2→W5, W3→W5, W4→W5, and W5→W1.
See the [agent reference](docs/AGENTS.md) for details.

## Integration status (honest)

| Link | Water side | Tested against |
|---|---|---|
| R03 Transportation (Phase 1) | Implemented | Local mock T2/T5 — **joint test pending** |
| R22 Agriculture (Phase 1 event, Phase 2 assess) | Implemented | Local mock A4 — **joint test pending** |
| R14 Energy | Implemented | Local mock E1/E5 — **joint test pending** |
| R19 Education | Implemented | Local mock ED1 — **joint test pending** |
| R20 Emergency | Implemented | Local mock C1/C3 — **joint test pending** |
| R21 Waste | Implemented | Local mock B2 — **joint test pending** |
| R09 Healthcare | No direct interface (by design: via R20 → R11) | Test asserts no message targets `healthcare` |

Mock results prove that Water's side of each contract behaves correctly. They are **not** evidence of a successful
partner integration; the UI and every scenario result label them `local-mock`.

## Open points to confirm with Management

The foundation uses the V3.0 payload catalog in `Smart_City_Interactive_V8.html` and the Water Integration Pack.
Hub polling now handles the response specified by the Shared Technical Reference. The remaining differences and
joint-test dependencies are listed under [Open points](docs/INTEGRATION_CONTRACTS.md#open-points).

## Team roster

| Team member | GitHub account |
|---|---|
| Fatima Issa | `fyhyy205-ui` |
| Sama Atawneh | `SamaAtawneh` |
| Rama Jubeh | `ramaaljubah` |
| Renad Qashqesh | `renad1942003-byte` |
| Rahaf Abu Areesh | `rahaf` |

## Verified contributions

| GitHub contributor | Contributions recorded in public commits |
|---|---|
| `ramaaljubah` | Repository initialization, mobile dashboard and V3 Hub polling improvements, and dashboard and network map redesign. |
| `SamaAtawneh` | Initial Water Management project, including the application, agents, integration adapter, fixtures, tests, and documentation. |

The [contribution evidence](evidence/management/contributions.md) links to the verified public commits.
Individual contribution evidence for Fatima Issa, Renad Qashqesh, and Rahaf Abu Areesh remains pending until
direct evidence is provided. Individual attribution also remains pending for the Management case runner,
Scenario Playback and Manual Entry, reset and recovery verification, and submission documentation and evidence.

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
