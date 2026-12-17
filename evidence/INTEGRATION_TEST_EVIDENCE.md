# Final integration verification

The Windows UTF-8 suite ran in mock mode with isolated SQLite. **361 passed, 0 failed, 0 skipped.**
The run emitted one AnyIO pytest compatibility deprecation warning.
See the [sanitized JUnit report](pytest_report.xml) and [passed-test list](pytest_passed_tests.txt).

## Management acceptance

| Case | Observed result | Evidence |
|---|---|---|
| Available route | 14/14. Route ROUTE-MOCK-002, 235 seconds, crew dispatched, repair completed, road reopened at v3. | [API capture](management/scenario_success_result.json) · [Screenshot](screenshots/scenario-playback-success.png) |
| Unavailable route | 11/11. NO_ROUTE, dispatch held, no repair completion, and road closed at v2. | [API capture](management/scenario_unavailable_result.json) · [Screenshot](screenshots/scenario-playback-unavailable.png) |

Fresh Chrome runs verified JSON Playback and Manual Entry equivalence in both case orders, recovery after malformed
or incomplete JSON, and the six participating external partners at desktop and mobile widths. A repair-completion
attempt while dispatch was held returned HTTP 409 and preserved the hold.

## Built-in scenarios

All 14 variants passed. The [recorded checks](scenario_results.json) come from fresh local mock executions.
The examples under `docs/examples/` remain reference traces.

| Scenario | Positive | Negative |
|---|---:|---:|
| SCN-water-road-01 | 14/14 | 7/7 |
| SCN-irrigation | 5/5 | 4/4 |
| SCN-building-fire | 5/5 | 3/3 |
| SCN-water-quality | 6/6 | 3/3 |
| SCN-drain-report | 4/4 | 3/3 |
| SCN-pump-capacity | 4/4 | 5/5 |
| SCN-city-learning | 3/3 | 1/1 |

## Integration and recovery checks

- **R03 and W4.** A delayed closure at v2 and reopening at v3 in one Fake Hub batch leave the road open at v3,
  without dispatch or repair completion. Coverage also includes reverse order, duplicates, future effective times,
  interrupted batch recovery, closure expiry, and the normal closed-road dispatch path.
- **Hub and tasks.** Fake Hub tests cover registration, authoritative incident IDs, persistent cursors,
  scoped webhooks, ACK versus completion, timeout, retry, replay, and recovery.
- **Events and Agent Activity.** SQLite preserves event IDs and retries transient delivery failures. Five startup
  records and receiving-side activity are covered, including deduplication and restart.
- **Hydrants, provenance, and unavailable data.** Tests cover dedicated C3 fixtures and stale pressure, observed
  and forecast R19 summaries, withholding mixed or missing provenance, and zero/null/stale behavior in R14 and R22.
  R21 checks report evidence without inferring contamination. R09 remains indirect through Emergency.

Local mock runs exercise simulated sector behavior. Fake Hub tests exercise controlled HTTP and recovery.
Live partner acceptance still needs the Management Hub URL, scoped keys, enabled relationships, shared GIS and
fixture identifiers, and joint execution evidence. [Contribution record](management/contributions.md)
