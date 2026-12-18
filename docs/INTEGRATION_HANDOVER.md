# Water startup and central Integration handover

Use with the [Task 2.9 checklist and results](TASK_2_9_INTEGRATION.md). This handover covers simulated services only. The central Hub and partner acceptance runs are still pending.

## Offline verification

Run from the repository root in PowerShell with Python 3.13. Use a clean environment. Process variables override the repository-root .env file.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
$env:PYTHONUTF8 = '1'
$env:INTEGRATION_MODE = 'mock'
$env:WATER_DB_PATH = ':memory:'
$env:ENABLED_LINKS = 'R03,R22,R14,R19,R20,R21'
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider
.\.venv\Scripts\python.exe -B -m uvicorn water_app.main:app --host 127.0.0.1 --port 8005
```

In another terminal, check `Invoke-RestMethod http://127.0.0.1:8005/health`. Expect version 3.0, mode mock, five agents and status ok. Open [Simulation Lab](http://127.0.0.1:8005/#simulation). Upload each file from [scenario_cases](scenario_cases/), then run positive and negative on the eight built-ins. Each run resets synthetic state. Save results before starting the next run. Stop with Ctrl+C. The Fake Hub tests use controlled HTTP transports and require no central connection.

## Authorized Hub session only

**Starting in hub mode initiates traffic.** Wait for explicit authorization, a designated test endpoint, approved scope and partner test window. Start in a fresh shell so mock and in-memory settings cannot override the deployment configuration. Use [the environment template](../.env.example) as a reference. Keep secrets in the private runtime environment or an untracked .env file. Do not include credentials, request headers or raw configuration dumps in evidence.

| Setting | Central team action |
|---|---|
| INTEGRATION_MODE | Set to hub only for the authorized session. |
| HUB_URL, HUB_API_KEY | Supply the Management HTTPS base URL and Water module key. The adapter adds /v1 paths and the X-API-Key header. |
| WATER_DB_PATH | Use a writable persistent file such as data/water-hub-test.db, separate from mock and other Hub environments. Reuse it for restarts. |
| ENABLED_LINKS | Set the explicit comma-separated approved subset. Water gates by R ID. Management must also authorize exact sender, recipient, contract and direction, particularly R22 across phases. |
| HUB_POLL_SECONDS | 2 by default. Polling is the baseline. |
| HUB_WEBHOOK_API_KEY | Leave empty for polling only. Optional POST /v1/webhook requires a distinct delivery key and a team-approved HTTPS route to Water. |
| INBOUND_API_KEYS | Leave empty unless separately coordinating the legacy inbound endpoint. |
| WATER_OPERATOR_KEY | Leave empty to disable manual route retry. If needed, assign a separate local operator key. |
| WATER_SCHEDULER_ENABLED, WATER_SCHEDULER_INTERVAL_SECONDS | true and 2 by default. Run one process per database to keep one poller and scheduler. |
| CITY_TZ_OFFSET, FRESHNESS_SECONDS, TASK_TIMEOUT_SECONDS, CLOSURE_WINDOW_MINUTES | Defaults +02:00, 600, 120 and 60. Agree on fixture time, freshness and closure windows before testing. P1/P2 ACK deadline is 30 seconds. |

From the repository root in the configured session, start one worker and keep administrative endpoints local. Use an approved proxy for any required inbound access.

```powershell
.\.venv\Scripts\python.exe -B -m uvicorn water_app.main:app --host 127.0.0.1 --port 8005 --workers 1
```

1. Check Water GET /health for integration_mode hub, database true, five hub_registered flags, transport.polling_ready and status ok. Confirm the same IDs in the central registry. A 503 requires investigation before testing. Inspect registrations, key scopes and polling connectivity.
2. Verify POST /v1/agents for all five IDs, POST /v1/incidents for Hub-issued incident IDs and POST /v1/events for activity and exchange. Check GET /v1/events?since=0 on first use and opaque cursor continuation after restart. Confirm a processed batch advances once and a failed batch remains recoverable.
3. Coordinate approved synthetic inputs using [Water API](API.md), [schemas](schemas/) and [examples](examples/). Built-ins, Management playback and reset are mock-only. Review GET /api/activity, /api/messages, /api/tasks, /api/integrations and /api/workflows/unresolved. HTTP 202 confirms storage. Follow each task through its ACK and terminal status or documented pending state.
4. On delivery uncertainty, compare message, task, incident and correlation IDs with the Hub before retry. Preserve the SQLite file and cursor. Check delivery_resolution, task_delivery_resolution, unresolved_tasks and unresolved_workflows under health.transport. Resolve failed or conflicting records with Management. Avoid issuing a second dispatch. For held repair work consult GET /api/maintenance/{request_id}/recovery and check eligibility, remaining attempts and road evidence. An authorized route reassessment uses the current expected_task_id.
5. Record success and failure per direction with both teams. Include scenario, fixture version, offset times, R ID, agent IDs, redacted request and response or event consumption, final state, retry history and matching central UI or map trace. Keep the same incident ID across sectors. Obtain Management sign-off before recording a live pass.

## Outstanding joint evidence

| Owner | Required evidence |
|---|---|
| Management and GIS | Approved endpoint and credentials, exact registry and direction allowlist, shared asset, segment, facility, zone, hydrant and source IDs, synchronized test clock, durable cursor and replay behavior. |
| Transportation | T2 approval, rejection, road versions, expiry and reopening. T5 route avoiding the closure and NO_ROUTE. Confirm downstream Waste routing with the R06 owners. |
| Agriculture and Energy | A4 receives 20 → 8 m³, requests 12 and limits or holds. Confirm separate R18 power constraint with E5. Pair E1 supply with E5 sufficient, insufficient and expired R14 results. |
| Emergency and Healthcare | C1 receives W1/W2 evidence. C3 obtains dedicated hydrants or stale/empty response. Confirm fire-chain dependencies and conditional R11 under the same incident ID. No R09 endpoint. |
| Waste | B2 verifies W5 classification, invalid evidence and replay handling without contamination inference. |
| Education | ED1 checks comparable zone, duration, volume and provenance alongside other sector datasets. |
