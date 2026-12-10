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

## Quick start

Requirements: Python 3.11+ (tested on 3.13).

```bash
git clone <repo-url> water-management && cd water-management
python -m venv .venv && source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                     # defaults work as-is (mock mode)
python -m uvicorn water_app.main:app --port 8005
```

Open **http://localhost:8005** (dashboard) and **http://localhost:8005/docs** (interactive API docs).
Health check: `curl http://localhost:8005/health`.

Run the tests:

```bash
pip install pytest
python -m pytest -q          # 132 tests: agents, adapter rules, all scenarios (positive + negative), API
```

Regenerate JSON Schemas, example messages and scenario evidence: `python scripts/generate_docs.py`.

## What is in Task 1

| Requirement (Task 1) | Status | Where |
|---|---|---|
| Frontend | Dashboard, interactive city map, agent activity, integration monitor, citizen portal, crisis simulation, message log | `frontend/` |
| Backend structure | FastAPI app, service layer, agents, shared adapter, transports | `water_app/` |
| Database + mock data | SQLite (19 tables); synthetic pipes, zones, tanks, dedicated hydrants, pump, road segments, readings, consumption | `water_app/db.py`, `fixtures/water_fixtures.json` |
| 5 AI agents + communication | W1–W5 registered with exact IDs; internal hand-offs published as `agent_activity` through the adapter | `water_app/agents/` |
| Cross-sector APIs | 15 contract directions, TASK request → ACK → result, EVENT publish/consume, validation, idempotency, staleness | `water_app/integration/`, `docs/INTEGRATION_CONTRACTS.md` |
| GitHub | Repository prepared with history; push instructions below | — |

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
| W1 Pressure and Flow | `water.pressure-flow` | Leak detection/verification (2 consecutive fresh abnormal readings), `water.leak.detected`, `water.incident.verified` → C1, answers `water.hydrant.assess` from **dedicated hydrant fixtures only** |
| W2 Water Quality | `water.water-quality` | Chlorine / turbidity / pH classification, `water.quality.alert` + `water.incident.verified` → C1 |
| W3 Distribution and Load | `water.distribution-load` | Irrigation availability → A4, irrigation assessment for A4, E1 supply status, E5 capacity requests, consumption summary → ED1, simulated redistribution (HOLD when power is unknown/expired/insufficient) |
| W4 Maintenance Dispatch | `water.maintenance-dispatch` | Closure review request → T2, route → T5, tracks `road.closed`/`road.reopened`, reopen request after repair or expiry. **Never approves or publishes closures.** |
| W5 Citizen Support | `water.citizen-support` | Synthetic citizen reports (PII rejected), verification via W1, public service status, `water.report.review` for B2 (no contamination inferred) |

Internal lanes (all implemented and tested): W1→W3, W1→W4, W2→W3, W2→W5, W3→W5, W4→W5, W5→W1. Details: `docs/AGENTS.md`.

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

The *Shared Technical Reference v3.0* PDF was not among the files available while building this foundation. Field
lists were taken from the V3.0 payload catalog in `Smart_City_Interactive_V8.html` (stated to mirror §6) and the
Water Integration Pack. Items to confirm are listed in `docs/INTEGRATION_CONTRACTS.md#open-points`, mainly: Hub poll
response format and registry/registration endpoint, reason codes for duplicate/unauthorised messages, and whether a
task may end in a `failed` status after an `accepted` ACK.

## Repository layout

```
water_app/            backend (FastAPI) – agents/, integration/, contracts.py, scenarios.py, db.py, world.py
frontend/             dashboard (vanilla HTML/CSS/JS, no build step, works offline)
fixtures/             synthetic infrastructure + baseline data
tests/                pytest suite (132 tests)
docs/                 API.md, AGENTS.md, INTEGRATION_CONTRACTS.md, IMPLEMENTATION_CHECKLIST.md, schemas/, examples/
evidence/             screenshots/, scenario_results.json, pytest report, INTEGRATION_TEST_EVIDENCE.md
scripts/              generate_docs.py, screenshots.py
```

## Pushing to GitHub

```bash
git remote add origin https://github.com/<org>/<repo>.git
git push -u origin main
```
