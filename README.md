# Smart City · Water Management Module (`water`)

> **Task 1 – System Foundation** · Integration Pack 3.0 · contract `schema_version 3.0`
>
> نظام إدارة المياه الذكي — نسخة أولية شغّالة: واجهة أمامية، Backend، قاعدة بيانات وبيانات محاكاة، الوكلاء الخمسة مع التواصل بينهم، وواجهات الربط مع القطاعات الأخرى وفق عقود V3.0.

A working, tested prototype of the Water Management sector: five AI agents (W1–W5) that collaborate through a
shared integration adapter, six direct cross-sector relationships (R03, R22, R14, R19, R20, R21), plus indirect R09 through Emergency, a REST API,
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

## Task 2.7 — combined five-agent water emergency

Simulation Lab includes `SCN-water-emergency-01`. It reuses the V3.0 R03, R14, R20 and R22 workflows and the existing fixture IDs. W1 verifies a leak from two consecutive pressure/flow samples; W2 raises a major turbidity alert; W3 reduces modeled irrigation availability and checks E1/E5 pump capacity; W4 requests T2 closure approval and a T5 route; W5 publishes service notices from the agents' actual handoffs. The recorded run exposes internal handoffs, decisions with reasons, and both directions of external partner messages.

Run either variant from **Simulation Lab → Crisis scenarios**. The result includes per-check details and a **Recorded agent work** panel. Each run starts from reset fixture state, so the variants can be repeated in either order.

| Variant | Expected result | Actual result captured by the scenario checks |
|---|---|---|
| `positive` | E1/E5 support the 12 kW assessment; T2 approves closure; T5 returns a route; W4 records repair and road reopening. The leak closes, but W2's quality incident and advisory stay active until two fresh complete normal quality samples arrive. W5 then publishes restoration. | **12/12 checks passed.** The run records 50 internal activity rows, 9 decisions and 78 message rows. Both incidents close; zone service returns to normal after quality restoration. [API/state capture](evidence/scenario_2_7_results.json) · [Browser screenshot](evidence/screenshots/task-2-7-positive.png) |
| `negative` | E5 reports insufficient capacity and T5 returns `NO_ROUTE`. W3 holds redistribution; W4 leaves repair unassigned; leak and quality incidents remain open and W5's citizen warnings remain visible. | **8/8 checks passed.** The run records 30 internal activity rows, 8 decisions and 49 message rows. No crew dispatch occurs; both incidents remain open and service stays advisory. [API/state capture](evidence/scenario_2_7_results.json) · [Browser screenshot](evidence/screenshots/task-2-7-negative.png) |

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
| E5 Energy Optimization | Energy, R14. Assesses W3?s pump-capacity request. |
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

The final review run passed **361 tests, with 0 failures and 0 skips**. See the [JUnit report](evidence/pytest_report.xml),
[passed-test list](evidence/pytest_passed_tests.txt), [integration evidence](evidence/INTEGRATION_TEST_EVIDENCE.md),
and [built-in scenario results](evidence/scenario_results.json). Chrome verified that both input modes produced
equivalent requests and outcomes, that both case orders worked, and that valid playback recovered after rejected input.

## Technical improvements through Task 13

| Task | Verified change |
|---|---|
| 01 | W4 requires recorded crew dispatch and repair evidence before closing an incident. |
| 02 | Confirmed Hub registration, authoritative incident IDs, persistent polling, readiness, and optional scoped webhooks. |
| 03 | Persistent task lifecycle with deduplication, timeouts, retries, and recovery. |
| 04 | V3.0 envelope, payload, identifier, timestamp, and direction validation. |
| 05 | Dedicated, fresh hydrant measurements for C3 assessments. |
| 06 | Explicit zero remains distinct from null, missing, unknown, and stale data. |
| 07 | Dispatch waits for an effective T2 closure and a valid matching route. |
| 08 | Persistent outbound event delivery with retry and reconciliation. |
| 09 | Startup and receiver activity use the durable outbox. |
| 10 | R19 validates every contributor and withholds mixed or incomplete provenance. |
| 11 | W4 evaluates the final effective road state after processing the entire Hub polling batch. |
| 12 | Playback labels sender, receiver, startup, and error activity from recorded fields. |
| 13 | Playback lists external partners and the messages each sent or received. |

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

* `INTEGRATION_MODE=mock` (default): partners are in-process mocks that follow the V3.0 contracts exactly.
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

The implemented and tested internal handoffs are W1→W3, W1→W4, W2→W3, W2→W5, W3→W5, W4→W5, and W5→W1.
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
