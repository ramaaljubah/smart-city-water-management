# The five Water agents

All agents subclass `water_app/agents/base.py::Agent`, are registered at start-up with their exact wire IDs, expose
state (`idle | active | waiting | error`), last action and counters (`GET /api/agents`), and talk to each other and
to other sectors only through the shared `IntegrationAdapter`.

## Internal collaboration

| Lane | Trigger | Context passed |
|---|---|---|
| W1 → W4 | Leak verified | incident, pipe, reading → W4 opens a maintenance request |
| W1 → W3 | Leak verified | zone → W3 marks interruption, cuts irrigation availability (20→8), asks E5 for pump capacity |
| W2 → W3 | Unsafe / restored quality | zone, quality state → W3 republishes availability (null when unsafe) and holds allocations |
| W2 → W5 | Quality alert / restoration | zone advisory → public status |
| W3 → W5 | Interruption, redistribution plan or HOLD | service state, restoration ETA |
| W4 → W5 | Crew en route / repair complete | service state, restoration ETA |
| W5 → W1 | Citizen or waste report | W1 matches against fresh sensor records and replies |

Each hand-off is published as an `agent_activity` envelope (`payload.action = local_handoff`,
`counterpart_agent_id`) and stored in `agent_activity`; decisions (`HOLD`, `LEAK_VERIFIED`, …) are stored in
`decisions` and, when they matter to partners, published as `agent_activity` with `action = local_decision`.

## W1 – Pressure and Flow (`water.pressure-flow`)

* Classifies each pressure/flow reading against the pipe baseline: `pressure_drop` (< 60 % of baseline) or
  `leak_signature` (also flow > 130 %).
* **Verification:** two consecutive, fresh, abnormal readings from a known pipe. One reading → `suspected` only.
  Stale or future-dated readings are never used.
* On verification: incident record (`POST /v1/incidents`), `water.leak.detected` (platform),
  `water.incident.verified` → C1 (R20), hand-offs to W4 and W3.
* `water.hydrant.assess` provider: dedicated hydrant fixtures only, within `radius_m`, fresh hydrant-sensor pressure.
  The shared `FIX-HYDRANT-01` fixture is `HYD-DEMO-01` at latitude 31.53 and longitude 35.10 with 200 kPa.
  Other synthetic hydrants in the map are local display fixtures. The fixture clock supplies observation and
  validity timestamps. A restart preserves those timestamps. An assessment returns an empty list when no eligible
  hydrant is in range, and `STALE_DATA` when eligible hydrants are nearby but none has usable fresh pressure.

W2 tracks each reported quality parameter at its own observation time. Partial samples can raise an evidenced
alert. A safe state or restoration requires fresh observations for all configured parameters. Historical merged
snapshots remain in SQLite for review and do not count as independent measurements.

W3 stores E1 supply by facility and optional asset. A pump plan requires fresh E1 evidence and corroborating E5
capacity that both cover the request. R22 keeps zero allocations, and returns null when valid availability cannot
be confirmed. Republishing availability preserves the original allocation's validity.
* Answers W5's report verification requests (`verified` / `not_confirmed` / `unverified`).

## W2 – Water Quality (`water.water-quality`)

| Parameter | normal | minor | major | critical |
|---|---|---|---|---|
| Turbidity (NTU) | ≤ 1 | ≤ 4 | ≤ 10 | > 10 |
| Free chlorine (mg/L) | 0.2 – 5 | 0.1 – 0.2 | < 0.1 or > 5 | – |
| pH | 6.5 – 8.5 | 6.0–6.5 / 8.5–9.0 | other | < 5 or > 10 |

* Rejects unknown sensors and physically impossible values; ignores stale readings.
* Major/critical: incident, zone `unsafe`, `water.quality.alert` per affected parameter + `water.incident.verified`
  (`category: water_quality`) → C1. Minor: monitored locally.
* Restores `safe` only after two consecutive fresh normal readings (no fabricated safe-water status).
* No direct message to Healthcare (R09 is indirect via Emergency).

## W3 – Distribution and Load (`water.distribution-load`)

* Publishes time-bounded `water.irrigation.availability` per zone (window, `observed_at`, `valid_until`).
* Answers `water.irrigation.assess` with actual availability and quality – an assessment, not a reservation.
* Stores `energy.supply.status` from E1; requests `energy.capacity.assess` from E5; plans **simulated**
  redistribution only when E5 says `available`, the result is fresh, and E1's status is valid. Otherwise HOLD.
* Publishes `water.consumption.summary` (zone aggregate, provenance required) to ED1.

## W4 – Maintenance Dispatch (`water.maintenance-dispatch`)

Maintenance request states:

```
assessing → closure_requested → closure_under_review → closure_approved → route_requested → crew_en_route
          → repair_completed → reopen_requested → reopen_approved → completed
     side exits: closure_rejected (no route requested) · route_unavailable · closure_timeout · reopen_rejected
```

* Requests closure review (with `evidence_ref` = incident ID) from T2 and a route from T5 avoiding the segment.
* Tracks T2's versioned `road.closed` / `road.reopened`; ignores older versions.
* Requests reopening when the repair completes or when `effective_until` passes (`POST /api/maintenance/check-expiry`).
  During expiry-driven reopening, a pending repair keeps its status and reason. When T2 confirms the road is open,
  `closure_state` becomes `reopened`. A repair on hold keeps `route_unavailable` and its open incident.
* Completes maintenance and resolves the incident when repair completion has been recorded and the road is open
  or there is no road closure to clear. W5 receives a service-restoration notice at that point.
* Never approves or publishes closures.

## W5 – Citizen Support (`water.citizen-support`)

* Accepts synthetic reports with `category`, `zone_id`, optional `asset_id`, short description. Fields such as
  `name`, `phone`, `email`, `national_id`, `address` and descriptions containing contact data are rejected.
* Sensor-measurable categories are verified by W1; quality categories are matched against W2's verified alerts.
* Publishes public status per zone (service state, quality, restoration ETA) and a notice feed.
* `water.report.review` provider for B2: verifies/rejects, returns `report_state` + `reason_code`, and never
  changes quality state or raises contamination alerts.
