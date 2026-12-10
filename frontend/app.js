
'use strict';
const $ = id => document.getElementById(id);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const fmtT = t => t ? String(t).slice(11, 19) : '—';
const api = async (path, opts = {}) => {
  const r = await fetch(path, {headers: {'Content-Type': 'application/json'}, ...opts});
  const body = await r.json().catch(() => ({}));
  if (!r.ok) throw Object.assign(new Error(body.detail?.detail || body.detail || r.statusText), {body});
  return body;
};
const post = (path, data) => api(path, {method: 'POST', body: JSON.stringify(data ?? {})});
const SHORT = {'water.pressure-flow':'W1','water.water-quality':'W2','water.distribution-load':'W3',
  'water.maintenance-dispatch':'W4','water.citizen-support':'W5'};
const short = id => SHORT[id] || (id || '').split('.')[0];
let S = null, activeTab = 'dashboard', selected = null;

/* ---------------- tabs ---------------- */
document.querySelectorAll('.tabs button').forEach(b => b.onclick = () => {
  document.querySelectorAll('.tabs button').forEach(x => x.classList.toggle('active', x === b));
  document.querySelectorAll('.tab').forEach(t => t.classList.toggle('active', t.id === 'tab-' + b.dataset.tab));
  activeTab = b.dataset.tab; refresh();
});

/* ---------------- helpers ---------------- */
const pill = (txt, cls) => `<span class="pill ${cls}">${esc(txt)}</span>`;
const stateCls = s => ({normal:'ok', safe:'ok', completed:'ok', verified:'ok', resolved:'ok', crew_en_route:'info', open:'ok',
  interrupted:'bad', unsafe:'bad', critical:'bad', rejected:'bad', closure_rejected:'bad', route_unavailable:'bad', timeout:'bad',
  stale_result:'bad', leak:'bad', closed:'bad', major:'warn', advisory:'warn', reduced:'warn', repair_in_progress:'warn',
  suspected:'warn', accepted:'info', requested:'info', under_review:'warn', not_confirmed:'mute', alert:'warn'}[s] || 'mute');
const table = (cols, rows, rowAttr) => rows.length ? `<div class="table-scroll"><table><thead><tr>${cols.map(c => `<th>${c}</th>`).join('')}</tr></thead><tbody>${
  rows.map((r, i) => `<tr ${rowAttr ? rowAttr(i) : ''}>${r.map(c => `<td>${c}</td>`).join('')}</tr>`).join('')}</tbody></table></div>` : '<div class="empty">Nothing yet.</div>';
const bar = (v, max, cls = '') => `<div class="bar ${cls}"><i style="width:${Math.max(0, Math.min(100, 100 * v / max))}%"></i></div>`;

/* ---------------- dashboard ---------------- */
function renderDashboard() {
  const st = S.network_status;
  const pipes = S.pipes, avgP = pipes.reduce((a, p) => a + (p.reading?.pressure_kpa || 0), 0) / pipes.length;
  const flow = pipes.reduce((a, p) => a + (p.reading?.flow_lps || 0), 0);
  const tankPct = 100 * S.tanks.reduce((a, t) => a + t.level_m3, 0) / S.tanks.reduce((a, t) => a + t.capacity_m3, 0);
  const unsafe = S.zones.filter(z => z.quality_state !== 'safe').length;
  $('kpis').innerHTML = [
    ['Network status', `<span class="${stateCls(st)}">${st.toUpperCase()}</span>`, `${S.active_incidents} active incident(s)`],
    ['Avg. pipe pressure', `${avgP.toFixed(0)} <small>kPa</small>`, `${pipes.length} monitored mains`],
    ['Total flow', `${flow.toFixed(1)} <small>L/s</small>`, 'sum of main sensors'],
    ['Storage', `${tankPct.toFixed(0)}<small>%</small>`, `${S.tanks.length} tanks`],
    ['Quality', unsafe ? `<span class="bad">${unsafe} unsafe</span>` : '<span class="ok">All safe</span>', `${S.zones.length} zones`],
  ].map(([l, v, h]) => `<div class="kpi"><div class="label">${l}</div><div class="value">${v}</div><div class="hint">${h}</div></div>`).join('');

  $('pipesTable').innerHTML = table(['Asset', 'Zone', 'Pressure', '', 'Flow', 'Status'], pipes.map(p => {
    const r = p.reading || {}, ratio = (r.pressure_kpa || 0) / p.baseline_kpa;
    return [`<code>${p.asset_id}</code>`, p.zone_id.replace('ZONE-', ''), `<span class="num">${r.pressure_kpa ?? '—'} kPa</span>`,
      bar(r.pressure_kpa || 0, p.baseline_kpa * 1.2, ratio < .6 ? 'bad' : ratio < .8 ? 'warn' : ''), `${r.flow_lps ?? '—'} L/s`,
      pill(p.reading_fresh ? p.status : 'stale', stateCls(p.reading_fresh ? p.status : 'stale'))];
  }));
  $('qualityTable').innerHTML = table(['Zone', 'Chlorine', 'Turbidity', 'pH', 'State'], S.zones.map(z => {
    const q = S.quality[z.zone_id]?.values || {};
    const c = (v, lo, hi) => v == null ? '—' : `<span class="${v < lo || v > hi ? 'bad' : ''}">${v}</span>`;
    return [z.name, c(q.chlorine_mg_l, .2, 5) + ' mg/L', c(q.turbidity_ntu, 0, 1) + ' NTU', c(q.ph, 6.5, 8.5), pill(z.quality_state, stateCls(z.quality_state))];
  }));
  $('tanks').innerHTML = S.tanks.map(t => {
    const pct = 100 * t.level_m3 / t.capacity_m3;
    return `<div class="tank"><div class="vessel"><i style="height:${pct}%"></i></div><div><b>${t.tank_id}</b><div class="muted small">${t.zone_id} · ${t.level_m3} / ${t.capacity_m3} m³ (${pct.toFixed(0)}%)</div></div></div>`;
  }).join('');
  $('zonesTable').innerHTML = table(['Zone', 'Irrigation availability', 'Valid until', 'Quality', 'Service', 'Restoration ETA'], S.zones.map(z => [
    `<b>${esc(z.name)}</b> <span class="muted small">${z.zone_id}</span>`,
    z.quality_state !== 'safe' ? '<span class="bad">withheld (null)</span>' : `${z.available_m3} m³`, fmtT(z.availability_valid_until),
    pill(z.quality_state, stateCls(z.quality_state)), pill(z.service_state, stateCls(z.service_state)), z.restoration_eta ? fmtT(z.restoration_eta) : '—']));
  const act = S.incidents.filter(i => !['resolved', 'closed'].includes(i.status));
  $('incidents').innerHTML = table(['Incident', 'Type', 'Asset / zone', 'Severity', 'Status', 'Detected by', 'Time'], act.map(i => [
    `<code>${i.incident_id}</code>`, i.kind, `${i.asset_id || ''} · ${i.zone_id}`, pill(i.severity, stateCls(i.severity)),
    pill(i.status, stateCls(i.status)), `<span class="badge">${short(i.detected_by)}</span>`, fmtT(i.created_at)]));
}

/* ---------------- map ---------------- */
const B = {latMin: 31.507, latMax: 31.555, lonMin: 35.083, lonMax: 35.131, W: 900, H: 640};
const px = p => [(p.lon - B.lonMin) / (B.lonMax - B.lonMin) * B.W, (B.latMax - p.lat) / (B.latMax - B.latMin) * B.H];
const pxc = c => px({lon: c[0], lat: c[1]});
function renderMap() {
  const s = [];
  for (const z of S.zones) {
    const pts = z.polygon.map(([lat, lon]) => px({lat, lon}).join(',')).join(' ');
    const fill = z.quality_state !== 'safe' ? 'rgba(255,93,108,.16)' : z.service_state !== 'normal' ? 'rgba(245,185,66,.12)' : 'rgba(64,214,223,.05)';
    const stroke = z.quality_state !== 'safe' ? '#ff5d6c' : z.service_state !== 'normal' ? '#f5b942' : '#1d3a4f';
    const [lx, ly] = px({lat: Math.max(...z.polygon.map(q => q[0])), lon: Math.min(...z.polygon.map(q => q[1]))});
    s.push(`<polygon class="map-el" data-k="zone" data-id="${z.zone_id}" points="${pts}" fill="${fill}" stroke="${stroke}" stroke-width="1.5"/>`,
      `<text x="${lx + 10}" y="${ly + 20}" fill="#9fb6c6" font-size="13" font-weight="600">${esc(z.name)} <tspan fill="#5f7a8d" font-weight="400">${z.zone_id}</tspan></text>`);
  }
  for (const g of S.segments) {
    const d = g.geometry.coordinates.map(pxc).map(p => p.join(',')).join(' ');
    s.push(`<polyline class="map-el" data-k="segment" data-id="${g.segment_id}" points="${d}" fill="none" stroke="${g.state === 'closed' ? '#ff5d6c' : '#5b7083'}" stroke-width="${g.state === 'closed' ? 7 : 6}" stroke-dasharray="10 7" opacity=".85"/>`);
  }
  for (const p of S.pipes) {
    const d = p.geometry.coordinates.map(pxc).map(q => q.join(',')).join(' ');
    const c = p.status === 'leak' ? '#ff5d6c' : p.status === 'suspected' ? '#f5b942' : '#40d6df';
    s.push(`<polyline class="map-el" data-k="pipe" data-id="${p.asset_id}" points="${d}" fill="none" stroke="${c}" stroke-width="4" stroke-linecap="round"/>`);
  }
  for (const m of S.maintenance) if (m.route?.geometry && m.status !== 'completed') {
    const d = m.route.geometry.coordinates.map(pxc).map(q => q.join(',')).join(' ');
    s.push(`<polyline points="${d}" fill="none" stroke="#3fd18b" stroke-width="3" stroke-dasharray="2 6" stroke-linecap="round"/>`);
  }
  for (const t of S.tanks) { const [x, y] = px(t.location); s.push(`<rect class="map-el" data-k="tank" data-id="${t.tank_id}" x="${x - 7}" y="${y - 7}" width="14" height="14" rx="3" fill="#4c9cff"/>`); }
  for (const p of S.pumps) { const [x, y] = px(p.location); s.push(`<polygon class="map-el" data-k="pump" data-id="${p.asset_id}" points="${x},${y - 9} ${x + 9},${y + 7} ${x - 9},${y + 7}" fill="#f5b942"/>`); }
  for (const h of S.hydrants) { const [x, y] = px(h.location); s.push(`<circle class="map-el" data-k="hydrant" data-id="${h.hydrant_id}" cx="${x}" cy="${y}" r="6" fill="${h.fresh ? '#a68bff' : '#4b4466'}" stroke="#06111a" stroke-width="2"/>`); }
  { const [x, y] = px(S.depot.location); s.push(`<rect x="${x - 8}" y="${y - 8}" width="16" height="16" fill="none" stroke="#3fd18b" stroke-width="2"/><text x="${x + 12}" y="${y + 4}" fill="#3fd18b" font-size="11">Depot</text>`); }
  for (const i of S.incidents.filter(i => !['resolved', 'closed'].includes(i.status))) {
    const [x, y] = px(i.location);
    s.push(`<circle cx="${x}" cy="${y}" r="8" fill="none" stroke="#ff2d55" stroke-width="2" class="pulse"/>`,
      `<circle class="map-el" data-k="incident" data-id="${i.incident_id}" cx="${x}" cy="${y}" r="7" fill="#ff2d55"/>`);
  }
  $('map').innerHTML = s.join('');
  $('map').querySelectorAll('.map-el').forEach(el => el.onclick = () => { selected = [el.dataset.k, el.dataset.id]; renderMapDetail(); });
  renderMapDetail();
  $('maintList').innerHTML = S.maintenance.length ? S.maintenance.map(m => `<div class="feed it" style="display:block">
    <div class="row"><code>${m.request_id}</code>${pill(m.status, stateCls(m.status))}${m.closure_state && m.closure_state !== 'none' ? pill('road: ' + m.closure_state, stateCls(m.closure_state)) : ''}</div>
    <div class="muted small">${m.asset_id} · ${m.segment_id || 'no road segment'} ${m.road_state_version ? '· v' + m.road_state_version : ''} ${m.approval_ref ? '· ' + m.approval_ref : ''}</div>
    ${!['completed', 'closure_rejected'].includes(m.status) ? `<button class="ghost" style="margin-top:6px" onclick="completeRepair('${m.request_id}')">Mark repair completed</button>` : ''}
  </div>`).join('') : '<div class="empty">No maintenance requests.</div>';
}
function renderMapDetail() {
  if (!selected) return;
  const [k, id] = selected;
  const pick = {zone: S.zones.find(z => z.zone_id === id), pipe: S.pipes.find(p => p.asset_id === id), segment: S.segments.find(s => s.segment_id === id),
    hydrant: S.hydrants.find(h => h.hydrant_id === id), tank: S.tanks.find(t => t.tank_id === id), pump: S.pumps.find(p => p.asset_id === id),
    incident: S.incidents.find(i => i.incident_id === id)}[k];
  if (!pick) return;
  const view = {...pick}; delete view.polygon; delete view.geometry;
  $('mapDetail').innerHTML = `<div class="row" style="margin-bottom:8px"><b>${esc(k)}</b><code>${esc(id)}</code></div><pre class="json small">${esc(JSON.stringify(view, null, 2))}</pre>`;
}
window.completeRepair = async id => { await post(`/api/maintenance/${id}/complete`); refresh(); };

/* ---------------- agents ---------------- */
const LANES = [['W1', 'W3'], ['W1', 'W4'], ['W2', 'W3'], ['W2', 'W5'], ['W3', 'W5'], ['W4', 'W5'], ['W5', 'W1']];
const POS = {W1: [80, 160], W2: [70, 310], W3: [260, 310], W4: [260, 50], W5: [450, 170]};
async function renderAgents() {
  $('agentCards').innerHTML = S.agents.map(a => `<div class="agent ${a.state}">
    <div class="row" style="justify-content:space-between"><span class="badge">${a.short}</span>${pill(a.state, stateCls({idle: 'mute', active: 'info', waiting: 'warn', error: 'bad'}[a.state] || a.state))}</div>
    <div class="nm">${esc(a.name)}</div><div class="id">${a.agent_id}</div>
    <div class="last">${esc(a.last_action || 'No activity yet')}</div>
    <div class="cnt"><span>Sent <b>${a.counters.sent}</b></span><span>Received <b>${a.counters.received}</b></span>
      <span>Awaiting <b>${a.counters.tasks_pending}</b></span><span>Done <b>${a.counters.tasks_completed}</b></span>
      <span>Failed <b>${a.counters.tasks_failed}</b></span><span>Errors <b>${a.counters.errors}</b></span></div></div>`).join('');
  const act = await api('/api/activity?limit=120');
  const counts = {};
  act.activity.forEach(x => { if (x.counterpart) { const k = short(x.agent_id) + '>' + short(x.counterpart); counts[k] = (counts[k] || 0) + 1; } });
  const s = [`<defs><marker id="ar" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto"><path d="M0,0L10,5L0,10z" fill="#40d6df"/></marker></defs>`];
  for (const [a, b] of LANES) {
    const [x1, y1] = POS[a], [x2, y2] = POS[b], n = counts[a + '>' + b] || 0;
    const dx = x2 - x1, dy = y2 - y1, L = Math.hypot(dx, dy), ux = dx / L, uy = dy / L, off = a === 'W5' ? 8 : -8;
    s.push(`<line x1="${x1 + ux * 34 - uy * off}" y1="${y1 + uy * 34 + ux * off}" x2="${x2 - ux * 36 - uy * off}" y2="${y2 - uy * 36 + ux * off}" stroke="${n ? '#40d6df' : '#1d3a4f'}" stroke-width="${n ? Math.min(2 + n, 8) : 1.5}" marker-end="url(#ar)" opacity="${n ? .9 : .7}"/>`,
      `<text x="${(x1 + x2) / 2 - uy * 16}" y="${(y1 + y2) / 2 + ux * 16}" fill="#7f9aad" font-size="11" text-anchor="middle">${n}</text>`);
  }
  for (const a of S.agents) {
    const [x, y] = POS[a.short], c = {active: '#40d6df', waiting: '#f5b942', error: '#ff5d6c'}[a.state] || '#2b4a60';
    s.push(`<circle cx="${x}" cy="${y}" r="32" fill="#11283a" stroke="${c}" stroke-width="2.5"/><text x="${x}" y="${y - 2}" fill="#dbe8f0" font-size="15" font-weight="700" text-anchor="middle">${a.short}</text><text x="${x}" y="${y + 14}" fill="#7f9aad" font-size="9" text-anchor="middle">${esc(a.name.split(' ')[0])}</text>`);
  }
  $('lanes').innerHTML = s.join('');
  const feed = [...act.activity.map(x => ({t: x.created_at, seq: x.seq, h: `<span class="badge">${short(x.agent_id)}</span>${x.counterpart ? ' → <span class="badge">' + short(x.counterpart) + '</span>' : ''} ${esc(x.summary)}`})),
    ...act.decisions.map(d => ({t: d.created_at, seq: d.seq + .5, h: `<span class="badge">${short(d.agent_id)}</span> <b class="${d.decision === 'HOLD' || d.decision === 'REJECTED' ? 'warn' : ''}">${esc(d.decision)}</b> ${esc(d.reason)}`}))]
    .sort((a, b) => (b.t || '').localeCompare(a.t || '') || b.seq - a.seq).slice(0, 80);
  $('activity').innerHTML = feed.length ? feed.map(f => `<div class="it"><span class="t">${fmtT(f.t)}</span><span>${f.h}</span></div>`).join('') : '<div class="empty">No activity yet — run a scenario.</div>';
  const tasks = await api('/api/tasks');
  $('tasks').innerHTML = table(['Task', 'R ID', 'Type', 'Water role', 'Water agent', 'Counterpart', 'State', 'Reason', 'Updated'], tasks.slice(0, 40).map(t => [
    `<code>${t.task_id.slice(0, 8)}</code>`, t.relationship_id, `<code>${t.task_type}</code>`, t.role, `<span class="badge">${short(t.water_agent)}</span>`,
    `<span class="small">${esc(t.counterpart)}</span>`, pill(t.state, stateCls(t.state)), esc(t.reason_code || ''), fmtT(t.updated_at)]));
}

/* ---------------- integrations ---------------- */
async function renderIntegrations() {
  const d = await api('/api/integrations');
  $('evidenceNote').innerHTML = d.mode === 'mock'
    ? '<b>Mode: local mock.</b> Every partner (T2, T5, E1, E5, A4, ED1, C1, C3, B2) is a local mock that follows the V3.0 contract. Counts below prove Water\'s side of each contract only — joint tests with the partner teams are still required.'
    : '<b>Mode: Integration Hub.</b> Messages are exchanged with the real Hub; results reflect partner responses.';
  $('links').innerHTML = table(['R ID', 'Partner', 'Contract', 'Type', 'Direction', 'Phase', 'Msgs', 'Task states / partner outcome', 'Last activity', 'Last status', 'Evidence'],
    d.links.map(l => [`<b>${l.relationship_id}</b>`, esc(l.partner), `<code>${l.key}</code>`, l.kind,
      `<span class="tag ${l.direction === 'inbound' ? 'in' : 'out'}">${l.sender} → ${l.receiver}</span>`, 'P' + l.phase,
      `${l.messages}${l.rejected ? ` <span class="bad small">(${l.rejected} rej.)</span>` : ''}`,
      Object.entries({...l.task_states, ...l.partner_outcomes}).map(([k, v]) => `<span class="small">${esc(k)}: ${v}</span>`).join(' · ') || '—',
      fmtT(l.last_activity), l.last_status ? pill(l.last_status, stateCls(l.last_status)) : '—',
      l.messages ? `<span class="pill ${l.evidence === 'local-mock' ? 'warn' : 'info'}">${l.evidence}</span>` : '<span class="muted small">not run</span>']));
  $('runs').innerHTML = table(['Scenario', 'Variant', 'Result', 'Checks', 'Finished', 'Mode'], d.scenario_runs.map(r => [
    `<code>${r.scenario_id}</code>`, r.variant, r.passed ? '<b class="ok">PASS</b>' : '<b class="bad">FAIL</b>',
    `${r.checks.filter(c => c.passed).length}/${r.checks.length}`, fmtT(r.finished_at), pill(r.mode === 'mock' ? 'local mock' : r.mode, 'warn')]));
}

/* ---------------- citizen ---------------- */
function fillSelects() {
  const zones = S.zones.map(z => `<option value="${z.zone_id}">${esc(z.name)} (${z.zone_id})</option>`).join('');
  if (!$('zoneSelect').options.length) {
    $('zoneSelect').innerHTML = zones; $('eduZone').innerHTML = zones;
    $('assetSelect').innerHTML = '<option value="">—</option>' + S.pipes.map(p => `<option>${p.asset_id}</option>`).join('');
    $('leakPipe').innerHTML = S.pipes.map(p => `<option>${p.asset_id}</option>`).join('');
    $('qualSensor').innerHTML = ['PIPE-DEMO-01', 'PIPE-DEMO-02', 'PIPE-DEMO-03', 'PIPE-DEMO-04'].map(p => `<option>${p}</option>`).join('');
  }
}
$('reportForm').onsubmit = async e => {
  e.preventDefault();
  const data = Object.fromEntries(new FormData(e.target)); if (!data.asset_id) delete data.asset_id;
  try { const r = await post('/api/citizen/reports', data);
    $('reportResult').innerHTML = `Report <code>${r.report_id}</code> — ${pill(r.status, stateCls(r.status))} <span class="muted">${esc(r.reason_code || '')}</span>`;
    $('trackId').value = r.report_id; e.target.reset(); refresh();
  } catch (err) { $('reportResult').innerHTML = `<span class="bad">${esc(err.message)}</span>`; }
};
$('trackBtn').onclick = async () => {
  try { const r = await api('/api/citizen/reports/' + encodeURIComponent($('trackId').value.trim()));
    $('trackResult').innerHTML = `${pill(r.status, stateCls(r.status))} ${esc(r.classification || '')} — <span class="muted">${esc(r.reason_code || '')}</span> <span class="muted small">updated ${fmtT(r.updated_at)}</span>`;
  } catch (err) { $('trackResult').innerHTML = `<span class="bad">${esc(err.message)}</span>`; }
};
async function renderCitizen() {
  const st = await api('/api/citizen/status');
  $('publicStatus').innerHTML = table(['Zone', 'Service', 'Water quality', 'Estimated restoration'], st.zones.map(z => [
    esc(z.name), pill(z.service_state, stateCls(z.service_state)), pill(z.quality_state, stateCls(z.quality_state)),
    z.restoration_eta ? esc(z.restoration_eta.replace('T', ' ').slice(0, 16)) : (z.service_state === 'normal' ? '—' : 'not yet available')]));
  $('notices').innerHTML = st.notices.length ? st.notices.map(n => `<div class="it"><span class="t">${fmtT(n.created_at)}</span><span><span class="badge">${short(n.source_agent)}</span> ${esc(n.zone_id)} — ${esc(n.message)}</span></div>`).join('') : '<div class="empty">No interruptions announced.</div>';
  const reps = await api('/api/citizen/reports');
  $('reports').innerHTML = table(['Report', 'Origin', 'Category', 'Zone', 'Status', 'Classification', 'Reason', 'Updated'], reps.map(r => [
    `<code>${r.report_id}</code>`, r.origin, r.category, r.zone_id, pill(r.status, stateCls(r.status)), esc(r.classification || ''), `<span class="small">${esc(r.reason_code || '')}</span>`, fmtT(r.updated_at)]));
}

/* ---------------- simulation ---------------- */
async function renderScenarios() {
  const list = await api('/api/scenarios');
  $('scenarios').innerHTML = list.map(s => `<div class="scn"><div class="sid">${s.scenario_id}</div><b>${esc(s.title)}</b>
    <div class="muted small">${s.rids.join(' · ')}</div><div class="acc">${esc(s.accept)}</div>
    <div class="row"><button data-scn="${s.scenario_id}" data-v="positive">Run</button><button class="neg" data-scn="${s.scenario_id}" data-v="negative">Run negative</button>
    ${s.last_positive ? (s.last_positive.passed ? '<span class="ok small">✓ pos</span>' : '<span class="bad small">✗ pos</span>') : ''}
    ${s.last_negative ? (s.last_negative.passed ? '<span class="ok small">✓ neg</span>' : '<span class="bad small">✗ neg</span>') : ''}</div></div>`).join('');
  $('scenarios').querySelectorAll('button').forEach(b => b.onclick = async () => {
    b.disabled = true;
    try { const r = await post(`/api/scenarios/${b.dataset.scn}/run?variant=${b.dataset.v}`);
      $('runResult').innerHTML = `<div class="row" style="margin-bottom:8px"><code>${r.scenario_id}</code> ${r.variant} — ${r.passed ? '<b class="ok">PASS</b>' : '<b class="bad">FAIL</b>'} <span class="pill warn">${esc(r.evidence)}</span> <span class="muted small">${r.messages.length} messages</span></div>` +
        r.checks.map(c => `<div class="check"><span class="${c.passed ? 'ok' : 'bad'}">${c.passed ? '✓' : '✗'}</span><span>${esc(c.name)}${c.detail && !c.passed ? ` <span class="muted">— ${esc(c.detail)}</span>` : ''}</span></div>`).join('');
    } finally { b.disabled = false; refresh(); renderScenarios(); }
  });
}
document.querySelectorAll('[data-act]').forEach(b => b.onclick = async () => {
  const out = x => { $('manualOut').textContent = JSON.stringify(x, null, 2); refresh(); };
  try {
    switch (b.dataset.act) {
      case 'leak': { const a = $('leakPipe').value; await post('/api/sensors/pressure-flow', {asset_id: a, pressure_kpa: 190, flow_lps: 19});
        return out(await post('/api/sensors/pressure-flow', {asset_id: a, pressure_kpa: 185, flow_lps: 20})); }
      case 'quality': return out(await post('/api/sensors/quality', {asset_id: $('qualSensor').value, values: {turbidity_ntu: +$('turb').value}}));
      case 'e1': return out(await post('/api/mock/e1/supply-status', {available_kw: +$('kw').value}));
      case 'pump': return out(await post('/api/w3/pump-capacity', {required_kw: +$('reqkw').value}));
      case 'hydrant': return out(await post('/api/mock/c3/hydrant-assess', {lat: 31.53, lon: 35.10, radius_m: +$('radius').value}));
      case 'irrigation': return out(await post('/api/mock/a4/irrigation-assess', {zone_id: 'ZONE-DEMO-01', required_m3: +$('m3').value}));
      case 'review': return out(await post('/api/mock/b2/report-review', {report_id: 'REPORT-UI-' + Date.now() % 10000, zone_id: 'ZONE-DEMO-01', source_ref: $('srcRef').value}));
      case 'edu': return out(await post('/api/w3/consumption-summary', {zone_id: $('eduZone').value}));
    }
  } catch (err) { out(err.body || {error: err.message}); }
});

/* ---------------- log ---------------- */
$('logFilter').onchange = () => renderLog();
async function renderLog() {
  const ch = $('logFilter').value;
  const msgs = await api('/api/messages?limit=300' + (ch ? '&channel=' + ch : ''));
  $('log').innerHTML = table(['#', 'Time', 'Dir', 'Channel', 'R ID', 'Key / action', 'Type', 'Status', 'From', 'To', 'Origin', 'Valid'], msgs.map(m => [
    m.seq, fmtT(m.created_at), `<span class="tag ${m.direction.startsWith('in') ? 'in' : 'out'}">${m.direction}</span>`, m.channel, m.relationship_id || '',
    `<code>${esc(m.msg_key || '')}</code>`, m.message_type, m.status || '', `<span class="small">${esc(m.source_agent_id)}</span>`, m.target,
    m.origin === 'local-mock' ? '<span class="mock">mock</span>' : esc(m.origin), m.accepted ? '<span class="ok">✓</span>' : `<span class="bad" title="${esc((m.errors || []).join('; '))}">✗ ${esc((m.errors || [])[0] || '').slice(0, 40)}</span>`]),
    i => `class="click" data-i="${i}"`);
  $('log').querySelectorAll('tr.click').forEach(tr => tr.onclick = () => {
    const m = msgs[+tr.dataset.i]; const nx = tr.nextElementSibling;
    if (nx && nx.classList.contains('jsonrow')) return nx.remove();
    tr.insertAdjacentHTML('afterend', `<tr class="jsonrow"><td colspan="12"><pre class="json small">${esc(JSON.stringify(m.envelope, null, 2))}</pre></td></tr>`);
  });
}

/* ---------------- loop ---------------- */
$('resetBtn').onclick = async () => { await post('/api/simulation/reset'); selected = null; refresh(); };
let busy = false;
async function refresh() {
  if (busy) return; busy = true;
  try {
    S = await api('/api/state');
    $('simTime').textContent = 'sim time ' + S.time.replace('T', ' ');
    $('netStatus').className = 'pill ' + stateCls(S.network_status);
    $('netStatus').textContent = 'Network: ' + S.network_status;
    $('modeBadge').textContent = S.mode === 'mock' ? 'LOCAL MOCK PARTNERS' : 'HUB MODE';
    $('modeBadge').className = 'pill ' + (S.mode === 'mock' ? 'warn' : 'info');
    fillSelects();
    if (activeTab === 'dashboard') renderDashboard();
    if (activeTab === 'map') renderMap();
    if (activeTab === 'agents') await renderAgents();
    if (activeTab === 'integrations') await renderIntegrations();
    if (activeTab === 'citizen') await renderCitizen();
    if (activeTab === 'log') await renderLog();
  } catch (e) { console.error(e); } finally { busy = false; }
}
renderScenarios();
refresh();
setInterval(() => { if (!document.hidden && activeTab !== 'log') refresh(); }, 2500);
