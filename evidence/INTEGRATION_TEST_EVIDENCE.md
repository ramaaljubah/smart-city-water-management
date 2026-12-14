# Integration test evidence – Task 1

**Type of evidence: LOCAL MOCK.** Partner sides (T2, T5, E1, E5, A4, ED1, C1, C3, B2) are in-process mocks
implementing the V3.0 contracts. These results show Water's side of each contract works; they are not joint
tests with partner teams.

| File | Content |
|---|---|
| `scenario_results.json` | 7 scenarios × (positive, negative) with every acceptance check |
| `../docs/examples/SCN-*.json` | Every envelope exchanged in each run (request, ACK, result, events, hand-offs) |
| [`pytest_report.xml`](pytest_report.xml), [`pytest_passed_tests.txt`](pytest_passed_tests.txt) | Current submission suite with 170 passing tests (JUnit XML and list) |
| `screenshots/` | Dashboard, map, agents, integrations, citizen portal, simulation, message log, mobile |

The [available route](management/scenario_success_result.json) and [unavailable route](management/scenario_unavailable_result.json)
Management case captures include the API checks, agent activity, Transportation responses, and final states.
The current suite also verifies that an expired closure can reopen the road while a pending repair and its incident stay open.

## Coverage per link

| R ID | Positive (local mock) | Negative (local mock) | Joint test |
|---|---|---|---|
| R03 | closure approved v2 → route avoiding SEG-DEMO-01 → reopen v3 | closure rejected `APPROVAL_REQUIRED` → no route; `NO_ROUTE`; stale road version ignored; closure timeout; expiry → reopen | pending |
| R22 | availability 20 → 8 m³; assess 12 → 8 | unsafe → null/unsafe; expired → `STALE_DATA` | pending |
| R14 | 12 vs 15 kW available → plan | 20 kW insufficient → HOLD; expired E1 → HOLD; unknown → HOLD; stale result → HOLD | pending |
| R19 | zone aggregate with provenance consumed | missing provenance → not published | pending |
| R20 | leak + quality alert to C1; hydrants HYD-DEMO-01/02 fresh | stale hydrants → `STALE_DATA`; none in radius → `[]`; bad radius → `INVALID_INPUT` | pending |
| R21 | REPORT-DEMO-01 verified `OK` | `FIX-MAP-01` → `INVALID_INPUT`; duplicate → 409 | pending |
| R09 | — | asserted: no message ever targets `healthcare` | n/a |

Generic adapter tests: 401 missing key, 400 invalid envelope, 422 missing/wrong-type field (+ rejected ACK),
409 duplicate message / reused task_id / result-before-ACK, 403 wrong sender / wrong R ID / module mismatch /
spoofed water agent / not addressed to water / disabled link / inbound use of an outbound-only contract,
422 stale event, timeout sweep, Hub transport against a fake hub.
