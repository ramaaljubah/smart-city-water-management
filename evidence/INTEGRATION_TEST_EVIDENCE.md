# Final release verification · Task 2.10

19 December 2026 · Windows PowerShell · Local simulation and controlled HTTP tests

**Ready for local demonstration and submission review.** Live Hub registration, delivery and joint acceptance are pending Management access and coordinated partner testing.

## Clean installation

Copied the tracked and proposed files into a new directory without .env, existing databases, virtual environments or caches. Created a fresh Python 3.13.9 virtual environment, installed requirements.txt and ran pip check successfully. The environment resolved FastAPI 0.168.1, Uvicorn 0.58.0, HTTPX 0.29.0 and pytest 9.2.0. See [Windows instructions](../README.md#windows-powershell-quick-start).

With PYTHONUTF8=1, INTEGRATION_MODE=mock and WATER_DB_PATH=:memory:, the complete suite passed **441 tests, 0 failed, 0 errors, 0 skipped** in 105.08 seconds. One Starlette TestClient warning concerns future HTTPX support. The [full JUnit report](pytest_report.xml) omits the workstation hostname. The [test list](pytest_passed_tests.txt) contains all collected cases.

Uvicorn ran on loopback port 8005 with a new data/water.db in the temporary copy. GET /health returned ok, mock and 3.0. Chrome loaded the dashboard.

## Management playback

| Input and expected behavior | Observed through JSON upload and manual entry | Evidence |
|---|---|---|
| [Available](../docs/scenario_cases/scenario_success.json) · dispatch and reopen | 14/14 checks. ROUTE-MOCK-002, 235 seconds, completed repair, road open v3 | [Response and runtime](management/scenario_success_result.json) · [Chrome](screenshots/scenario-playback-success.png) |
| [Unavailable](../docs/scenario_cases/scenario_unavailable.json) · hold without dispatch | 11/11 checks. NO_ROUTE, null route, route_unavailable, road closed v2 | [Response and runtime](management/scenario_unavailable_result.json) · [Chrome](screenshots/scenario-playback-unavailable.png) |

Chrome ran unavailable then available via file and available then unavailable manually. All four request bodies matched the original JSON values. A malformed upload disabled Run and left the held maintenance record unchanged. The next valid file ran successfully. Three dashboard resets returned success and cleared tasks, incidents and maintenance, including after the held case.

## Built-ins and five-agent evidence

All [16 API variants](scenario_results.json) passed **87/87 checks**. Adding the two distinct Management inputs gives **112/112**. Manual repetitions are excluded. Each run used the mock reset baseline.

| Built-in | Positive | Negative |
|---|---:|---:|
| Water road | 14 | 7 |
| Irrigation | 5 | 4 |
| Building fire | 5 | 3 |
| Water quality | 6 | 3 |
| Drain report | 4 | 3 |
| Pump capacity | 4 | 5 |
| City learning | 3 | 1 |
| Combined emergency | 12 | 8 |

[Five-agent activity, decisions, messages, notices and final states](scenario_2_7_results.json) show W1 detecting the leak, W2 raising the quality alert, W3 assessing capacity, W4 coordinating the repair and W5 reporting service changes. The positive run recorded 50 activity rows and 9 decisions. The negative run recorded 30 activity rows and 8 decisions. Both involved all five agents. See [restoration](screenshots/task-2-8/emergency-positive.png), [dispatch hold](screenshots/task-2-8/emergency-negative.png) and [the Task 2.8 desktop and mobile captures](screenshots/task-2-8/).

## Integration evidence and limits

- [V3.0 checklist](../docs/TASK_2_9_INTEGRATION.md) records the Task 2.9 mock and Fake Hub measurements. The focused tests are a subset of the full suite. The 954 observed outbound attempts belong to that earlier instrumented run.
- [Partner samples](partner_messages_v3.json) contain 16 incident-free envelopes captured from local R14, R19, R20, R21 and R22 runs. A separate array contains 11 R03 examples from the [reference set](../docs/examples/reference_examples_v3.json). All 27 validated against the [V3.0 envelope schema](../docs/schemas/envelope.schema.json) with its local dependencies. None are live partner receipts. Mock incident IDs in full scenario traces are local only.
- [Central Integration handover](../docs/INTEGRATION_HANDOVER.md) covers configuration, first startup, recovery and external gates. [GitHub history](management/contributions.md) records the contribution evidence. See the [release file list and publication checklist](FINAL_HANDOVER.md).
