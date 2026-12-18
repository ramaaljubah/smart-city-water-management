/* Scenario case inputs and results in the Simulation Lab. */
(() => {
  'use strict';

  const scenarioId = 'SCN-water-road-01';
  const scenarioName = 'Pipe Burst & Road Closure';
  const closurePolicy = 'approve_with_evidence';
  const routingLabels = {ok: 'Route Available', no_route: 'Route Unavailable'};
  const waterAgents = {
    W1: 'Pressure & Flow', W2: 'Water Quality', W3: 'Distribution & Load',
    W4: 'Maintenance Dispatch', W5: 'Citizen Support',
  };
  const partnerAgents = {
    'transportation.road-status': ['T2', 'Road Status', 'Transportation and Mobility'],
    'transportation.transportation-coordination': ['T5', 'Transportation Coordination', 'Transportation and Mobility'],
    'energy.energy-monitoring': ['E1', 'Energy Monitoring', 'Energy'],
    'energy.energy-optimization': ['E5', 'Energy Optimization', 'Energy'],
    'emergency.intake-assessment': ['C1', 'Intake and Assessment', 'Emergency and Crisis Response'],
    'agriculture.resource-planning': ['A4', 'Resource Planning', 'Agriculture and Food Security'],
  };
  const messageLabels = {
    'POST /v1/incidents': 'Platform incident',
    'water.leak.detected': 'Leak detection',
    'water.incident.verified': 'Incident verification',
    'water.irrigation.availability': 'Irrigation availability',
    'energy.supply.status': 'Energy supply status',
    'energy.capacity.assess': 'Pump capacity assessment',
    'transportation.road.closure.request': 'Road closure review',
    'transportation.road.closed': 'Road closure',
    'transportation.route.plan': 'Repair route planning',
    'transportation.road.reopen.request': 'Road reopening review',
    'transportation.road.reopened': 'Road reopening',
    local_decision: 'Agent decision',
  };
  const form = $('playbackForm');
  const fileInput = $('playbackFile');
  const runButton = $('playbackRun');
  const status = $('playbackStatus');
  let mode = 'json';
  let selectedFile;
  let fileSelection = 0;
  let uploadError = '';
  let running = false;
  const runs = [];

  function showError(message = '') {
    $('playbackError').textContent = message;
    $('playbackError').hidden = !message;
  }

  document.addEventListener('modechange', updateControls);
  function updateControls() {
    $('playbackJsonMode').setAttribute('aria-pressed', String(mode === 'json'));
    $('playbackManualMode').setAttribute('aria-pressed', String(mode === 'manual'));
    $('playbackJsonMode').disabled = running;
    $('playbackManualMode').disabled = running;
    $('playbackUpload').hidden = mode !== 'json';
    $('playbackManual').hidden = mode !== 'manual';
    $('playbackManual').disabled = running || mode !== 'manual';
    fileInput.disabled = running;
    runButton.disabled = S?.mode !== 'mock' || running || (mode === 'json' && !selectedFile);
    runButton.textContent = running ? 'Running Scenario…' : 'Run Scenario';
    form.setAttribute('aria-busy', String(running));
  }

  function setMode(nextMode) {
    mode = nextMode;
    status.textContent = '';
    showError(mode === 'json' ? uploadError : '');
    updateControls();
  }

  function hasFields(value, fields) {
    return value !== null && typeof value === 'object' && !Array.isArray(value)
      && Object.keys(value).length === fields.length && fields.every(field => Object.hasOwn(value, field));
  }

  function validTimestamp(value) {
    if (typeof value !== 'string' || value !== value.trim()
        || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)$/.test(value)) return false;
    const localTime = new Date(`${value.slice(0, 19)}Z`);
    return !value.startsWith('0000-') && Number.isFinite(localTime.getTime()) && localTime.toISOString().slice(0, 19) === value.slice(0, 19);
  }

  function normalizeCase(value) {
    if (!hasFields(value, ['format_version', 'scenario_id', 'simulation_time', 'mock_policy', 'readings'])) {
      throw new Error('A scenario case needs a format version, scenario ID, simulation timestamp, mock policies and readings.');
    }
    if (value.format_version !== '1.0' || value.scenario_id !== scenarioId) {
      throw new Error(`Use a version 1.0 case for ${scenarioName} (${scenarioId}).`);
    }
    if (!validTimestamp(value.simulation_time)) {
      throw new Error('Enter a valid simulation timestamp with seconds and a UTC offset, such as 2026-12-10T19:44:12+02:00.');
    }
    const policy = value.mock_policy;
    if (!hasFields(policy, ['T2.closure', 'T5.route']) || policy['T2.closure'] !== closurePolicy) {
      throw new Error('Use the approve-with-evidence road closure policy and include a Transportation routing response.');
    }
    const routing = policy['T5.route'];
    if (routing !== 'ok' && routing !== 'no_route') throw new Error('Choose Route Available or Route Unavailable.');

    if (!Array.isArray(value.readings) || value.readings.length !== 2) throw new Error('Provide exactly two leak readings.');
    const readings = value.readings.map((reading, index) => {
      if (!hasFields(reading, ['asset_id', 'pressure_kpa', 'flow_lps'])) {
        throw new Error(`Reading ${index + 1} needs a pipe asset ID, pressure and flow.`);
      }
      const {asset_id, pressure_kpa, flow_lps} = reading;
      if (asset_id !== 'PIPE-DEMO-01') throw new Error('This scenario uses pipe asset PIPE-DEMO-01 for both readings.');
      if (!Number.isFinite(pressure_kpa) || pressure_kpa < 0 || pressure_kpa > 2000
          || !Number.isFinite(flow_lps) || flow_lps < 0 || flow_lps > 1000) {
        throw new Error(`Reading ${index + 1} needs numeric pressure from 0 to 2000 kPa and flow from 0 to 1000 L/s.`);
      }
      return {asset_id, pressure_kpa, flow_lps};
    });
    return {
      format_version: '1.0', scenario_id: scenarioId, simulation_time: value.simulation_time,
      mock_policy: {'T2.closure': closurePolicy, 'T5.route': routing}, readings,
    };
  }

  function manualCase() {
    const fields = form.elements;
    const asset_id = fields.asset_id.value.trim();
    return {
      format_version: '1.0', scenario_id: scenarioId, simulation_time: fields.simulation_time.value.trim(),
      mock_policy: {'T2.closure': closurePolicy, 'T5.route': fields.routing.value},
      readings: [1, 2].map(i => ({asset_id, pressure_kpa: fields[`pressure_${i}`].valueAsNumber,
        flow_lps: fields[`flow_${i}`].valueAsNumber})),
    };
  }

  function fieldsList(items) {
    return `<dl class="playback-facts">${items.map(([label, value]) =>
      `<div><dt>${esc(label)}</dt><dd>${esc(value)}</dd></div>`).join('')}</dl>`;
  }

  function inputSummary(payload) {
    const routing = payload.mock_policy['T5.route'];
    return fieldsList([
      ['Scenario', `${scenarioName} (${payload.scenario_id})`],
      ['Case', routingLabels[routing]],
      ['Simulation timestamp', payload.simulation_time],
      ['Pipe asset ID', payload.readings[0].asset_id],
      ...payload.readings.map(({pressure_kpa, flow_lps}, i) => [`Reading ${i + 1}`, `${pressure_kpa} kPa · ${flow_lps} L/s`]),
      ['Transportation routing response', `${routingLabels[routing]} (${routing})`],
      ['Road closure policy', 'Approve with evidence (approve_with_evidence)'],
    ]);
  }

  fileInput.addEventListener('change', async () => {
    const selection = ++fileSelection;
    selectedFile = undefined;
    uploadError = '';
    showError();
    status.textContent = '';
    const preview = $('playbackPreview');
    preview.innerHTML = '<p class="muted small">Choose a file to preview its inputs.</p>';
    updateControls();
    const [file] = fileInput.files;
    if (!file) return;
    try {
      if (!/\.json$/i.test(file.name)) throw new Error('Choose a file with the .json extension.');
      preview.textContent = 'Reading file…';
      const text = await file.text();
      if (selection !== fileSelection) return;
      let decoded;
      try {
        decoded = JSON.parse(text);
      } catch {
        throw new Error('This file contains malformed JSON. Choose a valid scenario JSON file.');
      }
      const payload = normalizeCase(decoded);
      selectedFile = {payload, name: file.name};
      preview.innerHTML = `${inputSummary(payload)}<details class="playback-raw"><summary>View Raw JSON</summary>
        <pre class="json small">${esc(JSON.stringify(payload, null, 2))}</pre></details>`;
    } catch (error) {
      if (selection !== fileSelection) return;
      fileInput.value = '';
      preview.innerHTML = '<p class="muted small">Choose a valid file to preview its inputs.</p>';
      uploadError = error.message;
      if (mode === 'json') showError(uploadError);
    }
    updateControls();
  });

  function agentLabel(id) {
    const code = SHORT[id];
    const partner = partnerAgents[id];
    return code ? `${code} · ${waterAgents[code]}` : partner ? `${partner[2]} · ${partner[0]}` : id;
  }

  function externalPartners(messages, links) {
    const partners = new Map();
    for (const message of messages) {
      const {relationship_id: relationship, msg_key: key, source_agent_id: sender, target} = message;
      if (!message.accepted || !relationship || !sender) continue;
      const inbound = message.direction === 'in';
      const response = ['task_ack', 'task_status'].includes(message.message_type);
      const from = response ? 'receiver_id' : 'sender_id';
      const to = response ? 'sender_id' : 'receiver_id';
      // The envelope records the target module. Resolve an agent only on an exact catalog match.
      const recipients = new Set(links.filter(link => link.relationship_id === relationship && link.key === key
        && link[from] === sender && link[to].split('.')[0] === target).map(link => link[to]));
      const id = inbound ? sender : recipients.size === 1 ? [...recipients][0] : target;
      if (!id || SHORT[id] || id === 'water' || id === 'platform') continue;
      if (!partners.has(id)) partners.set(id, {relationships: new Set(), sent: new Set(), received: new Set()});
      const partner = partners.get(id);
      partner.relationships.add(relationship);
      partner[inbound ? 'sent' : 'received'].add(messageLabels[key] || key);
    }
    return [...partners].map(([id, {relationships, sent, received}]) => {
      const [code, name, sector] = partnerAgents[id] || [null, id, 'External partner'];
      return `<div class="playback-partner" data-partner-id="${esc(id)}">
        <svg class="icon" aria-hidden="true"><use href="#i-links"/></svg><div>
        <strong>${esc(code ? `${code} · ${name}` : name)}</strong>
        <span>${esc(`${sector} · ${[...relationships].join(', ')}`)}</span>
        ${id !== name ? `<span>${esc(id)}</span>` : ''}
        ${sent.size ? `<span>Sent: ${esc([...sent].join(', '))}</span>` : ''}
        ${received.size ? `<span>Received: ${esc([...received].join(', '))}</span>` : ''}</div></div>`;
    }).join('');
  }

  function activityTimeline(result) {
    const notices = [...(result.service_notices || [])];
    const rows = [];
    for (const message of result.messages) {
      const {source_agent_id: agent, msg_key: key, counterpart_agent_id: counterpart} = message;
      if (!agent || (!SHORT[agent] && message.direction !== 'in')) continue;
      let related = messageLabels[key] || key;
      const taskStatus = message.status ? words(message.status) : null;
      let action = message.summary || ({task_request: `Requested ${related.toLowerCase()}`,
        task_ack: `${taskStatus || 'Acknowledged'} ${related.toLowerCase()}`,
        task_status: `${taskStatus || 'Updated'} ${related.toLowerCase()}`,
        incident: 'Created incident record', event: `Published ${related.toLowerCase()}`}[message.message_type] || related);
      if (message.message_type === 'agent_activity') {
        // Hub activity envelopes are outbound telemetry. The recorded action describes the actual handoff.
        if (key === 'local_handoff' && counterpart) {
          related = `Sent to ${agentLabel(counterpart)}`;
        } else if (key === 'handoff_received' || key === 'message_received') {
          related = `Received by ${agentLabel(agent)}${counterpart ? ` · From ${agentLabel(counterpart)}` : ''}`;
        } else if (key === 'startup') {
          action = 'Agent initialized';
          related = '';
        }
        if (message.status === 'error') action = message.summary || 'Agent activity failed';
      }
      const state = message.status || (message.message_type === 'task_request' ? 'requested' : 'recorded');
      rows.push([agentLabel(agent), action, related, message.accepted ? state : 'rejected', message.reason_code]);
      if (key === 'local_handoff' && counterpart === 'water.citizen-support') {
        const index = notices.findIndex(notice => notice.source_agent === agent && notice.message === message.summary);
        if (index !== -1) {
          const [notice] = notices.splice(index, 1);
          rows.push(['W5 · Citizen Support', notice.message, 'Public service notice', notice.service_state || 'recorded']);
        }
      }
    }
    for (const notice of notices) {
      rows.push(['W5 · Citizen Support', notice.message, 'Public service notice', notice.service_state || 'recorded']);
    }
    return rows.length ? `<ol class="playback-timeline" tabindex="0" aria-label="Recorded actions">${rows.map(([agent, action, related, state, reason]) =>
      `<li><div class="playback-timeline-agent">${esc(agent)}</div><div><strong>${esc(action)}</strong>
        ${related ? `<span>${esc(related)}</span>` : ''}</div>${pill([words(state), reason].filter(Boolean).join(' · '), stateCls(state))}</li>`).join('')}</ol>`
      : '<p class="muted small">No agent actions were recorded for this run.</p>';
  }

  function describeOutcome(result) {
    const maintenance = result.maintenance;
    const route = maintenance?.route;
    const steps = maintenance?.timeline || [];
    const assigned = steps.find(step => step.status === 'crew_en_route');
    const repaired = steps.some(step => step.status === 'repair_completed');
    const routing = result.messages.findLast(message => message.msg_key === 'transportation.route.plan' && message.direction === 'in');
    const unavailable = maintenance?.status === 'route_unavailable';
    return {
      route, assigned, repaired, unavailable,
      decision: route ? 'Route available' : unavailable || routing?.status === 'rejected' ? 'Route unavailable' : 'No route decision recorded',
      maintenance: unavailable ? 'On hold' : maintenance ? words(maintenance.status) : 'No request recorded',
      road: maintenance ? words(maintenance.closure_state) : 'No road status recorded',
      reason: result.explanation || maintenance?.reason_code || (result.passed ? assigned?.note
        : result.checks.find(check => !check.passed)?.name) || 'No further reason was recorded.',
    };
  }

  function renderResult(run) {
    const {result, payload, source, outcome} = run;
    const {route, assigned, repaired, unavailable} = outcome;
    const participants = result.participating_agents.map(code => `<li><span class="badge">${esc(code)}</span>
      ${esc(waterAgents[code] || code)}</li>`).join('');
    const partners = externalPartners(result.messages, run.links);
    const checks = result.checks.map(check => `<li>${pill(check.passed ? 'Passed' : 'Failed', check.passed ? 'ok' : 'bad')}
      ${esc(check.name)}</li>`).join('');
    const pass = result.passed ? pill('Checks passed', 'ok') : pill('Checks failed', 'bad');
    const tone = route ? 'ok' : unavailable ? 'warn' : 'mute';
    const details = route ? fieldsList([
      ['Route ID', route.route_id], ['ETA', `${route.eta_s} seconds`],
      ['Crew assignment', assigned ? 'Crew dispatched' : 'No assignment recorded'],
      ['Repair', repaired ? 'Completed' : 'No completion recorded'], ['Road', outcome.road],
    ]) : fieldsList([['Route', 'No route assigned'], ['Crew dispatch', unavailable ? 'On hold' : 'No dispatch recorded']]);
    const container = $('playbackResult');
    container.innerHTML = `<header class="card-head playback-result-heading">
      <div><h2 id="playbackResultTitle" tabindex="-1">Latest Management run</h2>
      <p>${esc(source)} <span aria-hidden="true">·</span> Run ${runs.length}</p></div>${pass}
    </header>
    <div class="playback-result-grid">
      <section class="playback-panel playback-outcome" data-tone="${tone}">
        <div class="playback-result-label"><h3>Final Outcome</h3>${pill(outcome.decision, tone)}</div>
        <p><b>Next step</b> · ${!result.passed ? 'Review failed checks below and verify the input readings.' : unavailable ? 'Check route recovery in Incidents before dispatching a crew.' : 'Confirm the reopening in the execution timeline.'}</p>
        ${details}${result.explanation ? `<p class="playback-explanation">${esc(result.explanation)}</p>` : ''}
      </section>
      <section class="playback-panel"><h3>Execution Summary</h3>${fieldsList([
        ['Scenario result', result.passed ? 'Passed' : 'Failed'], ['Routing decision', outcome.decision],
        ['Maintenance status', outcome.maintenance], ['Road status', outcome.road], ['Reason', outcome.reason],
      ])}</section>
      <section class="playback-panel"><h3>Scenario Inputs</h3>${inputSummary(payload)}</section>
      <section class="playback-panel"><h3>Participating Agents</h3>
        ${participants ? `<ul class="playback-agents">${participants}</ul>` : '<p class="muted small">No participating agents were recorded.</p>'}
        <h3>External Partners</h3>
        ${partners || '<p class="muted small">No external messages were recorded.</p>'}
      </section>
    </div>
    <section class="playback-panel playback-activity"><h3>Execution Timeline</h3>${activityTimeline(result)}</section>
    <details class="playback-checks"><summary>Scenario checks (${result.checks.length})</summary><ul>${checks}</ul></details>`;
    container.hidden = false;
  }

  function renderHistory() {
    $('playbackHistory').hidden = runs.length < 2;
    $('playbackHistoryRows').innerHTML = table(['Run', 'Input source', 'Result', 'Routing decision', 'Maintenance', 'Road'],
      runs.slice(0, -1).map(({source, result, outcome}, index) => [
        String(index + 1), esc(source), pill(result.passed ? 'Passed' : 'Failed', result.passed ? 'ok' : 'bad'),
        esc(outcome.decision), esc(outcome.maintenance), esc(outcome.road),
      ]).reverse());
  }

  async function executeCase(input, source) {
    if (running) return;
    showError();
    status.textContent = '';
    let payload;
    try {
      payload = normalizeCase(input);
    } catch (error) {
      showError(error.message);
      return;
    }
    running = true;
    updateControls();
    status.textContent = 'Running the scenario through the Water agents…';
    try {
      const [result, integration] = await Promise.all([
        post('/api/scenario-cases/run', payload),
        api('/api/integrations').catch(() => ({links: []})),
      ]);
      const run = {result, payload, source, links: integration.links, outcome: describeOutcome(result)};
      runs.push(run);
      renderResult(run);
      renderHistory();
      status.textContent = 'Scenario run complete.';
      if (activeTab === 'simulation' && (document.activeElement === document.body || form.contains(document.activeElement))) {
        $('playbackResultTitle').focus();
      }
      refresh(true);
    } catch (error) {
      status.textContent = '';
      const detail = error.body?.detail;
      const message = Array.isArray(detail) ? detail.map(item => item.msg).join(' ') : error.message;
      showError(`Scenario could not be run. ${message}`);
    } finally {
      running = false;
      updateControls();
    }
  }

  $('playbackJsonMode').addEventListener('click', () => setMode('json'));
  $('playbackManualMode').addEventListener('click', () => setMode('manual'));
  form.addEventListener('submit', event => {
    event.preventDefault();
    if (mode === 'manual') executeCase(manualCase(), 'Manual Entry');
    else if (selectedFile) executeCase(selectedFile.payload, `JSON Playback · ${selectedFile.name}`);
  });
})();
