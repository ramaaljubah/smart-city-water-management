# Implementation checklist

✅ done in Task 1 · 🔶 done locally, needs partner/Management action · ⬜ planned for Task 2

## Foundation
- ✅ Backend (FastAPI), service layer, configuration (`.env`), `/health`
- ✅ SQLite schema (zones, pipes, tanks, hydrants, pumps, road segments, readings, consumption, energy status,
  incidents, maintenance requests, reports, messages, tasks, agent activity, decisions, notices, scenario runs)
- ✅ Synthetic fixtures with shared demo IDs (`ZONE-DEMO-01`, `PIPE-DEMO-01`, `SEG-DEMO-01`, `HYD-DEMO-01`, `PUMP-DEMO-01`, `FAC-DEMO-03`)
- ✅ Frontend: dashboard, map, agents, integrations, citizen portal, crisis simulation, message log (responsive)

## Agents
- ✅ W1–W5 registered with exact IDs, health/state/counters
- ✅ All 7 internal lanes implemented, published through the adapter, tested
- ✅ Decision log and activity log

## Integrations
- ✅ Shared adapter: envelope, validation, authorisation, idempotency, freshness, TASK lifecycle, timeouts, logging
- ✅ MockTransport + LOCAL MOCK partners; HubTransport (`POST /v1/events`, `/v1/incidents`, polling) tested against a fake hub
- 🔶 R03 Transportation (Phase 1) – joint test with Transportation team
- 🔶 R22 Agriculture (Phase 1 availability; Phase 2 assess) – joint test with Agriculture team
- 🔶 R14 Energy, R19 Education, R20 Emergency, R21 Waste (Phase 2) – joint tests
- ✅ R09 Healthcare – no direct interface (asserted in tests)
- 🔶 Confirm open points in `INTEGRATION_CONTRACTS.md` against the Shared Technical Reference PDF
- 🔶 Obtain `HUB_URL`, `X-API-Key`, registry/agent-registration procedure from Management

## Scenarios (positive + negative, local mock)
- ✅ SCN-water-road-01 · ✅ SCN-irrigation · ✅ SCN-building-fire · ✅ SCN-water-quality
- ✅ SCN-drain-report · ✅ SCN-pump-capacity · ✅ SCN-city-learning

## Next (Task 2)
- ⬜ Run each scenario in hub mode with the partner teams; save joint evidence per R ID
- ⬜ Background tick for continuous sensor simulation and automatic expiry/timeout sweeps
- ⬜ Real map tiles option (Leaflet) when the City Map team publishes GIS IDs
- ⬜ Authentication for the dashboard if required by Management
