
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

/* ---------------- application shell ---------------- */
const navButtons = Array.from(document.querySelectorAll('.tabs button'));
const pageCopy = {
  dashboard: ['Water dashboard', 'Real-time network operations, water quality, and service performance across the city.'],
  admin: ['Admin panel', 'Manage incidents, citizen reports, repairs and water operations.'],
  map: ['Network Map', 'Inspect pipes, tanks, hydrants, roads, incidents, and maintenance activity across the simulated city.'],
  monitoring: ['Water Monitoring', 'Inspect pipe readings, water quality, storage, and service conditions by zone.'],
  incidents: ['Incidents & Maintenance', 'Review detected incidents and manage water network repairs.'],
  citizen: ['Citizen portal', 'Report a water problem, check your area and track your request.'],
  agents: ['AI Agents', 'Review agent responsibilities, decisions, and collaboration.'],
  integrations: ['Sector Integrations', 'Monitor partner contracts, message outcomes, and scenario evidence.'],
  simulation: ['Simulation Lab', 'Run crisis scenarios and submit synthetic readings through the existing agents.'],
  log: ['Technical Logs', 'Inspect the messages exchanged through the integration adapter.'],
};
const mobileLayout = matchMedia('(max-width: 767px)');
const compactLayout = matchMedia('(max-width: 1199px)');

function setSidebarCollapsed(collapsed) {
  document.body.classList.toggle('sidebar-collapsed', collapsed);
  const label = collapsed ? 'Expand sidebar' : 'Collapse sidebar';
  $('collapseSidebar').setAttribute('aria-expanded', String(!collapsed));
  $('collapseSidebar').setAttribute('aria-label', label);
  $('collapseSidebar').title = label;
}

function setMobileMenu(open) {
  document.body.classList.toggle('menu-open', open);
  $('menuScrim').hidden = !open;
  $('openMenu').setAttribute('aria-expanded', String(open));
  $('sidebar').inert = mobileLayout.matches && !open;
  $('appMain').inert = open;
  if (open) $('sidebar').querySelector('[aria-current="page"]').focus();
}

function navigate(tab, {writeHistory = true, focus = false, target} = {}) {
  const next = navButtons.find(button => button.dataset.tab === tab) || navButtons[0];
  const changed = activeTab !== next.dataset.tab;
  activeTab = next.dataset.tab;
  document.body.classList.toggle('citizen-view', activeTab === 'citizen');
  $('resetBtn').hidden = !['admin', 'simulation'].includes(activeTab);
  for (const button of navButtons) {
    button.classList.toggle('active', button === next);
    if (button === next) button.setAttribute('aria-current', 'page');
    else button.removeAttribute('aria-current');
  }
  document.querySelectorAll('.tab').forEach(view => view.classList.toggle('active', view.id === next.getAttribute('aria-controls')));
  const [title, subtitle] = pageCopy[activeTab];
  $('currentPage').textContent = next.dataset.tab === 'dashboard' ? 'Water dashboard' : next.dataset.label;
  $('pageTitle').textContent = title;
  $('pageSubtitle').textContent = subtitle;
  document.title = title + ' | Smart Water Management';
  if (writeHistory && changed) history.pushState(null, '', '#' + activeTab);
  setMobileMenu(false);
  if (focus) {
    window.scrollTo(0, 0);
    const focusTarget = target ? $(target) : $('pageTitle');
    focusTarget.focus();
    if (target) focusTarget.scrollIntoView({block: 'center', behavior: 'smooth'});
  }
  if (S) renderStateView();
  return refresh(true);
}

navButtons.forEach(button => button.onclick = () => navigate(button.dataset.tab, {focus: true}));
document.querySelectorAll('[data-go]').forEach(button => button.onclick = () => navigate(button.dataset.go, {
  focus: true, target: button.dataset.focus,
}));
window.addEventListener('hashchange', () => navigate(location.hash.slice(1), {writeHistory: false, focus: true}));
$('collapseSidebar').onclick = () => setSidebarCollapsed(!document.body.classList.contains('sidebar-collapsed'));
$('openMenu').onclick = () => setMobileMenu(true);
function closeMobileMenu() {
  setMobileMenu(false);
  $('openMenu').focus();
}
$('closeMenu').onclick = closeMobileMenu;
$('menuScrim').onclick = closeMobileMenu;
document.addEventListener('keydown', event => {
  if (event.key === 'Escape' && document.body.classList.contains('menu-open')) closeMobileMenu();
});
mobileLayout.addEventListener('change', () => setMobileMenu(false));
compactLayout.addEventListener('change', () => setSidebarCollapsed(compactLayout.matches));
setSidebarCollapsed(compactLayout.matches);

/* ---------------- helpers ---------------- */
const pill = (txt, cls) => `<span class="pill ${cls}">${esc(txt)}</span>`;
const stateCls = s => ({normal:'ok', safe:'ok', completed:'ok', verified:'ok', resolved:'ok', crew_en_route:'info', open:'ok',
  interrupted:'bad', unsafe:'bad', critical:'bad', rejected:'bad', closure_rejected:'bad', route_unavailable:'bad', timeout:'bad',
  stale_result:'bad', leak:'bad', closed:'bad', major:'warn', advisory:'warn', reduced:'warn', repair_in_progress:'warn',
  suspected:'warn', accepted:'info', requested:'info', under_review:'warn', not_confirmed:'mute', alert:'warn'}[s] || 'mute');
const table = (cols, rows, rowAttr) => rows.length ? `<div class="table-scroll"><table><thead><tr>${cols.map(c => `<th scope="col">${c}</th>`).join('')}</tr></thead><tbody>${
  rows.map((r, i) => `<tr ${rowAttr ? rowAttr(i) : ''}>${r.map(c => `<td>${c}</td>`).join('')}</tr>`).join('')}</tbody></table></div>` : '<div class="empty">Nothing yet.</div>';
const bar = (v, max, cls = '') => `<div class="bar ${cls}"><i style="width:${Math.max(0, Math.min(100, 100 * v / max))}%"></i></div>`;

/* ---------------- operations views ---------------- */
const icon = name => `<svg class="icon" aria-hidden="true"><use href="#i-${name}"/></svg>`;
const number = (value, digits = 1) => Number.isFinite(value)
  ? value.toLocaleString('en-US', {maximumFractionDigits: digits}) : '—';
const words = value => String(value || 'Unknown').replace(/_/g, ' ').replace(/^./, letter => letter.toUpperCase());
const empty = message => `<p class="empty section-empty">${esc(message)}</p>`;
const panelContents = new Map();
function setPanel(id, html) {
  if (panelContents.get(id) === html) return;
  $(id).innerHTML = html;
  panelContents.set(id, html);
}

const displayTime = value => {
  if (!value || !Number.isFinite(Date.parse(value))) return '—';
  const clockTime = new Date(value.slice(0, 19) + 'Z');
  const day = clockTime.toLocaleDateString('en-US', {month: 'short', day: 'numeric', timeZone: 'UTC'});
  return `<time datetime="${esc(value)}" title="${esc(value)}">${day}, ${fmtT(value).slice(0, 5)}</time>`;
};
const zoneName = id => S.zones.find(zone => zone.zone_id === id)?.name || id || 'Unknown zone';
const agentName = id => S.agents.find(agent => agent.agent_id === id)?.name || words(id);
const activeIncidents = () => S.incidents.filter(incident => !['resolved', 'closed'].includes(incident.status));
const qualityIncidents = () => activeIncidents().filter(incident => incident.kind === 'quality');
const networkLabel = status => ({normal: 'Operational', alert: 'Attention needed', critical: 'Critical'}[status] || words(status));

// Normal ranges match classify_parameter in water_app/agents/w2_water_quality.py.
const QUALITY_METRICS = [
  {key: 'ph', label: 'pH', unit: '', min: 6.5, max: 8.5, range: '6.5–8.5', icon: 'flask'},
  {key: 'turbidity_ntu', label: 'Turbidity', unit: 'NTU', min: 0, max: 1, range: '≤ 1 NTU', icon: 'waves'},
  {key: 'chlorine_mg_l', label: 'Chlorine', unit: 'mg/L', min: 0.2, max: 5, range: '0.2–5 mg/L', icon: 'brand'},
];
const outsideNormal = (value, metric) => value < metric.min || value > metric.max;
const tankMeasured = tank => Number.isFinite(tank.level_m3) && Number.isFinite(tank.capacity_m3) && tank.capacity_m3 > 0;
const tankPercent = tank => 100 * tank.level_m3 / tank.capacity_m3;

function renderKpis() {
  const freshPressure = S.pipes.filter(pipe => pipe.reading_fresh).map(pipe => pipe.reading?.pressure_kpa).filter(Number.isFinite);
  const pressure = freshPressure.length ? freshPressure : S.pipes.map(pipe => pipe.reading?.pressure_kpa).filter(Number.isFinite);
  const flow = S.pipes.map(pipe => pipe.reading?.flow_lps).filter(Number.isFinite);
  const measuredTanks = S.tanks.filter(tankMeasured);
  const storage = measuredTanks.reduce((sum, tank) => sum + tank.level_m3, 0);
  const capacity = measuredTanks.reduce((sum, tank) => sum + tank.capacity_m3, 0);
  const active = S.active_incidents;
  const quality = qualityIncidents().length;
  const monitored = readings => `${readings.length} of ${S.pipes.length} pipes reporting`;
  const cards = [
    {label: 'Network status', value: networkLabel(S.network_status), detail: 'Overall service condition', icon: 'brand', tone: stateCls(S.network_status)},
    {label: 'Active incidents', value: active, detail: 'Across all service zones', icon: 'alert', tone: active ? 'warn' : 'ok'},
    {label: !freshPressure.length && pressure.length ? 'Last avg. pressure' : 'Average pressure', value: pressure.length ? number(pressure.reduce((sum, value) => sum + value, 0) / pressure.length) : null,
      unit: 'kPa', detail: monitored(pressure), icon: 'gauge', tone: 'cyan'},
    {label: 'Water flow', value: flow.length ? number(flow.reduce((sum, value) => sum + value, 0)) : null,
      unit: 'L/s', detail: monitored(flow), icon: 'waves', tone: 'blue'},
    {label: 'Storage capacity', value: capacity ? number(100 * storage / capacity) : null, unit: '%',
      detail: capacity ? `${number(storage)} / ${number(capacity)} m³ across ${measuredTanks.length} tanks` : 'Combined tank levels',
      icon: 'storage', tone: 'violet'},
    {label: 'Quality alerts', value: quality, detail: quality ? 'Open quality incidents' : 'No open quality incidents', icon: 'shield', tone: quality ? 'bad' : 'ok'},
  ];
  setPanel('kpis', cards.map(({label, value, unit, detail, icon: metricIcon, tone}, index) => `
    <article class="kpi ${tone}">
      <span class="kpi-icon">${icon(metricIcon)}</span>
      <h2>${label}</h2>
      <div class="kpi-value${value == null || index === 0 ? ' kpi-compact' : ''}">${esc(value ?? 'Data unavailable')}${value != null && unit ? ` <small>${unit}</small>` : ''}</div>
      <p>${esc(detail)}</p>
    </article>`).join(''));
}

function renderPipeChart(title, key, unit, tone) {
  const readings = S.pipes.map(pipe => pipe.reading?.[key]).filter(Number.isFinite);
  if (!readings.length) return `<section class="pipe-chart ${tone}"><h3>${title}</h3>${empty('Awaiting sensor data.')}</section>`;
  const high = Math.max(0, ...readings);
  const low = Math.min(0, ...readings);
  const span = high - low || 1;
  const magnitude = 10 ** Math.floor(Math.log10(span / 3));
  const step = [1, 2, 2.5, 5, 10].map(value => value * magnitude).find(value => value >= span / 3);
  const start = Math.floor(low / step) * step;
  const end = high || low ? Math.ceil(high / step) * step : 3 * step;
  const ticks = Array.from({length: Math.round((end - start) / step) + 1}, (_, index) => start + index * step);
  const position = value => 100 * (value - start) / (end - start);
  const zero = position(0);
  return `<section class="pipe-chart ${tone}">
    <h3><span class="series-key"></span>${title}<small>${unit}</small></h3>
    <div class="plot">
      ${S.pipes.map(pipe => {
        const value = pipe.reading?.[key];
        const available = Number.isFinite(value);
        const stale = available && !pipe.reading_fresh;
        const label = `${pipe.asset_id} · ${zoneName(pipe.zone_id)} · ${available ? `${value} ${unit}${stale ? ' (stale)' : ''}` : 'No reading'}`;
        const shortId = pipe.asset_id.startsWith('PIPE-DEMO-') ? 'Pipe ' + pipe.asset_id.slice('PIPE-DEMO-'.length) : pipe.asset_id;
        return `<div class="plot-row${stale ? ' stale-reading' : ''}" tabindex="0" aria-label="${esc(label)}">
          <span class="plot-label">${esc(shortId)}</span>
          <span class="plot-track" style="--grid-step:${100 / (ticks.length - 1)}%">
            ${available ? `<i style="inset-inline-start:${Math.min(zero, position(value))}%;width:${Math.abs(position(value) - zero)}%"></i>` : ''}
          </span>
          <span class="plot-value">${number(value)}</span>
          <span class="plot-tooltip" aria-hidden="true">${esc(label)}</span>
        </div>`;
      }).join('')}
      <div class="plot-scale" aria-hidden="true"><span></span><div>${ticks.map(value => `<span style="left:${position(value)}%">${number(value, 3)}</span>`).join('')}</div></div>
    </div>
  </section>`;
}

function renderPerformance() {
  const stale = S.pipes.some(pipe => pipe.reading && !pipe.reading_fresh);
  setPanel('performance', `<div class="performance-charts">
    ${renderPipeChart('Pipe Pressure', 'pressure_kpa', 'kPa', 'cyan')}
    ${renderPipeChart('Water Flow', 'flow_lps', 'L/s', 'blue')}
  </div><div class="chart-note"><span>Latest reading per pipe. Historical readings are unavailable.</span>
  ${stale ? '<span class="stale-key">Stale reading</span>' : ''}</div>`);
}

let qualityZone;
function renderQualityOverview() {
  if (!S.zones.length) {
    setPanel('qualityOverview', empty('No service zones are available.'));
    return;
  }
  const zone = S.zones.find(item => item.zone_id === qualityZone)
    || S.zones.find(item => item.zone_id === qualityIncidents()[0]?.zone_id) || S.zones[0];
  const reading = S.quality[zone.zone_id];
  const alerts = qualityIncidents().filter(incident => incident.zone_id === zone.zone_id);
  setPanel('qualityOverview', `
    <div class="quality-controls">
      <select id="qualityZone" aria-label="Water quality zone">${S.zones.map(item => `<option value="${esc(item.zone_id)}"${item === zone ? ' selected' : ''}>${esc(item.name)}</option>`).join('')}</select>
      ${pill(words(zone.quality_state), stateCls(zone.quality_state))}
    </div>
    <div class="quality-metrics">${QUALITY_METRICS.map(metric => {
      const value = reading?.values?.[metric.key];
      const outside = Number.isFinite(value) && outsideNormal(value, metric);
      return `<div class="quality-metric"><span class="metric-icon">${icon(metric.icon)}</span>
        <span><b>${metric.label}</b><small>Normal ${metric.range}</small></span>
        ${Number.isFinite(value) ? `<strong class="${outside ? 'bad' : ''}">${number(value, 3)}${metric.unit ? ` <small>${metric.unit}</small>` : ''}</strong>` : '<small>Data unavailable</small>'}
      </div>`;
    }).join('')}</div>
    <div class="quality-foot">
      <span>${reading?.observed_at ? `Observed ${displayTime(reading.observed_at)}${reading.fresh ? '' : ' · Stale'}` : 'Awaiting sensor data'}</span>
      ${alerts.length ? pill(`${alerts.length} active ${alerts.length === 1 ? 'alert' : 'alerts'}`, 'bad') : ''}
    </div>`);
}

$('qualityOverview').addEventListener('change', event => {
  if (event.target.id !== 'qualityZone') return;
  qualityZone = event.target.value;
  renderCitySummary();
  renderQualityOverview();
  $('qualityZone').focus();
});

function renderTanks() {
  return S.tanks.map(tank => `<div class="storage-row">
    <div><strong>${esc(zoneName(tank.zone_id))}</strong><span>Storage tank ${esc(tank.tank_id.split('-').at(-1))}</span></div>
    ${tankMeasured(tank) ? `<b>${number(tankPercent(tank), 0)}%</b>
      <progress max="${tank.capacity_m3}" value="${tank.level_m3}" aria-label="${esc(tank.tank_id)} storage level"></progress>
      <small>${number(tank.level_m3)} / ${number(tank.capacity_m3)} m³</small>` : '<small>Data unavailable</small>'}
  </div>`).join('') || empty('No tanks are configured.');
}

function irrigation(zone) {
  if (zone.quality_state === 'unsafe') return '<span class="bad">Withheld</span>';
  if (!zone.availability_observed_at || !zone.availability_valid_until) return 'No allocation record';
  if (Date.parse(zone.availability_valid_until) <= Date.parse(S.time)) return '<span class="muted">Expired</span>';
  if (!zone.availability_fresh) return '<span class="muted">Stale</span>';
  if (zone.quality_state !== 'safe' || !Number.isFinite(zone.available_m3)) return 'Unknown';
  return `${number(zone.available_m3)} m³`;
}

function renderDistribution() {
  setPanel('distributionOverview', `<div class="storage-levels">${renderTanks()}</div>
    <div class="availability-list"><div class="availability-caption"><b>Zone service</b><b>Irrigation</b></div>
      ${S.zones.map(zone => `<div class="availability-row">
        <span>${esc(zone.name)}</span>${pill(words(zone.service_state), stateCls(zone.service_state))}<span>${irrigation(zone)}</span>
      </div>`).join('') || empty('No zone availability data.')}
    </div>`);
}

function incidentTable(incidents, detail = false) {
  if (!incidents.length) return empty(detail ? 'No incidents have been recorded.' : 'No active incidents across the network.');
  const type = kind => ({leak: 'Pipe leak', quality: 'Water quality'}[kind] || words(kind));
  if (!detail) return table(['Problem', 'Area', 'Severity', 'Status', 'Updated'], incidents.map(incident => [
    esc(type(incident.kind)), esc(zoneName(incident.zone_id)), pill(words(incident.severity), stateCls(incident.severity)),
    pill(words(incident.status), incident.status === 'open' ? 'warn' : stateCls(incident.status)), displayTime(incident.updated_at || incident.created_at),
  ]));
  return table(['Reference', 'Type', 'Affected Zone', 'Severity', 'Status', 'Detection Source', 'Last Updated'], incidents.map(incident => [
    `<span class="incident-ref">${esc(incident.incident_id)}</span>`,
    esc(type(incident.kind)),
    `${esc(zoneName(incident.zone_id))}${detail && incident.asset_id ? `<small class="table-detail">${esc(incident.asset_id)}</small>` : ''}`,
    pill(words(incident.severity), stateCls(incident.severity)),
    pill(words(incident.status), incident.status === 'open' ? 'warn' : stateCls(incident.status)),
    esc(agentName(incident.detected_by)),
    displayTime(incident.updated_at || incident.created_at),
  ]));
}

function renderCitySummary() {
  const heading = (glyph, title, subtitle) => `<header><span>${icon(glyph)}</span><div><h2>${title}</h2>${subtitle}</div></header>`;
  const zones = S.zones.map(zone => {
    const pipes = S.pipes.filter(p => p.zone_id === zone.zone_id);
    const pressure = pipes.map(p => p.reading?.pressure_kpa).filter(Number.isFinite);
    const flows = pipes.map(p => p.reading?.flow_lps).filter(Number.isFinite);
    return {name:esc(zone.name), pressure:pressure.length ? number(pressure.reduce((a,b)=>a+b)/pressure.length) + ' kPa' : '—',
      flow:flows.length ? flows.reduce((a,b)=>a+b) : null};
  });
  const zone = S.zones.find(z => z.zone_id === qualityZone) || S.zones.find(z => z.zone_id === qualityIncidents()[0]?.zone_id) || S.zones[0];
  const sample = S.quality[zone?.zone_id];
  const values = sample?.fresh ? sample.values : null;
  const peak = Math.max(1,...zones.map(z=>z.flow));
  const points = zones.map((z,i)=>[8+i*84/Math.max(1,zones.length-1),91-72*z.flow/peak]);
  const path = points.map(([x,y],i)=>{
    if (!i) return `M${x} ${y}`;
    const [a,b] = points[i-1], mid=(a+x)/2;
    return `C${mid} ${b} ${mid} ${y} ${x} ${y}`;
  }).join(' ');
  const latest = S.pipes.some(p=>p.reading && !p.reading_fresh) ? 'Last recorded values · Stale readings' : 'Latest readings across service zones';
  setPanel('citySummary', `
    <div class="glassRow">
      <article class="twin">${heading('zones','City Water Network – Digital Twin',latest)}
        <button data-go="map" aria-label="Open network map">${icon('fit')}</button>
        <div class="islands">${zones.map(z=>`<button data-go="map">${icon('map')}<b>${z.name}</b><small>Pressure: ${z.pressure}</small></button>`).join('')}</div>
      </article>
      <article>${heading('brand','Water Quality overview',esc(zone?.name || 'No zone')+' · '+(values?'Latest sample':'Awaiting fresh sample'))}
        <div class="chem"><div class="phRing">pH<strong>${values?.ph ?? '—'}</strong>${pill(words(zone?.quality_state || 'unknown'),stateCls(zone?.quality_state || 'unknown'))}</div>
        <div>${QUALITY_METRICS.slice(1).map(m=>`<div>${icon(m.icon)}<span>${m.label}<b>${Number.isFinite(values?.[m.key]) ? number(values[m.key],3)+' '+m.unit : 'Unavailable'}</b></span></div>`).join('')}
        <div>${icon('alert')}<span>Quality alerts<b>${qualityIncidents().filter(i=>i.zone_id===zone?.zone_id).length}</b></span></div>
        <div>${icon('clock')}<span>Last observation<b>${sample?.observed_at ? displayTime(sample.observed_at) : '—'}</b></span></div></div></div>
      </article>
    </div>
    <div class="glassRow lower">
      <article>${heading('waves','Water flow (citywide)','Distribution by service zone · L/s')}
        <div class="stream">${zones.length && zones.every(z=>z.flow!==null) ? `<svg viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true">
        <defs><linearGradient id="aqua"><stop stop-color="#424aff"/><stop offset="1" stop-color="#00dedb"/></linearGradient><linearGradient id="wash" x2="0" y2="1"><stop stop-color="#00defa" stop-opacity=".6"/><stop offset="1" stop-color="#5195ff" stop-opacity=".08"/></linearGradient></defs>
        <path d="${path} V100 H8 Z" fill="url(#wash)"/><path d="${path}" stroke="url(#aqua)" fill="none" stroke-width="3.5" vector-effect="non-scaling-stroke"/></svg>` : ''}
        ${points.map(([x,y],i)=>`<b style="left:${x}%;top:${y}%">${zones[i].flow ?? '—'}</b><span style="left:${x}%">${zones[i].name}</span>`).join('')}</div>
      </article>
      <article>${heading('gauge','Pipe pressure (by main corridor)',latest)}
      ${zones.map(z=>`<div class="corridor">${z.name}<i><em style="width:${Math.max(0,Math.min(100,parseFloat(z.pressure)/5 || 0))}%"></em></i>${z.pressure}</div>`).join('')}</article>
    </div>`);
}

function renderDashboard() {
  renderCitySummary();
  renderKpis();
  renderPerformance();
  renderQualityOverview();
  renderDistribution();
  setPanel('incidents', incidentTable(activeIncidents().sort((a, b) => b.updated_at.localeCompare(a.updated_at)).slice(0, 5)));
}

function renderMonitoring() {
  setPanel('pipesTable', table(['Asset', 'Zone', 'Pressure', 'Baseline', 'Flow', 'Status'], S.pipes.map(pipe => {
    const reading = pipe.reading;
    const status = !reading ? 'Awaiting sensor data' : !pipe.reading_fresh ? 'Stale'
      : pipe.reading_complete ? pipe.status : 'Incomplete reading';
    return [`<code>${esc(pipe.asset_id)}</code>`, esc(zoneName(pipe.zone_id)),
      Number.isFinite(reading?.pressure_kpa) ? `${number(reading.pressure_kpa)} kPa` : '—',
      Number.isFinite(pipe.baseline_kpa) ? `${number(pipe.baseline_kpa)} kPa` : '—',
      Number.isFinite(reading?.flow_lps) ? `${number(reading.flow_lps)} L/s` : '—',
      pill(words(status), stateCls(status))];
  })));
  setPanel('qualityTable', table(['Zone', ...QUALITY_METRICS.map(metric => metric.label), 'State', 'Latest Reading'], S.zones.map(zone => {
    const reading = S.quality[zone.zone_id];
    return [esc(zone.name), ...QUALITY_METRICS.map(metric => {
      const value = reading?.values?.[metric.key];
      return `<span class="${Number.isFinite(value) && outsideNormal(value, metric) ? 'bad' : ''}">${number(value, 3)}${Number.isFinite(value) && metric.unit ? ' ' + metric.unit : ''}</span><small class="table-detail">Normal ${metric.range}</small>`;
    }), pill(words(zone.quality_state), stateCls(zone.quality_state)), `${displayTime(reading?.observed_at)}${reading?.observed_at && !reading.fresh ? ' · Stale' : ''}`];
  })));
  setPanel('tanks', renderTanks());
  setPanel('zonesTable', table(['Zone', 'Irrigation Availability', 'Valid Until', 'Quality', 'Service', 'Restoration ETA'], S.zones.map(zone => [
    `<b>${esc(zone.name)}</b><small class="table-detail">${esc(zone.zone_id)}</small>`, irrigation(zone),
    displayTime(zone.availability_valid_until), pill(words(zone.quality_state), stateCls(zone.quality_state)),
    pill(words(zone.service_state), stateCls(zone.service_state)), displayTime(zone.restoration_eta),
  ])));
}

const SECTORS = [
  ['R03', 'Transportation', 'truck'], ['R22', 'Agriculture', 'leaf'], ['R14', 'Energy', 'zap'],
  ['R19', 'Education', 'book'], ['R20', 'Emergency', 'emergency'], ['R21', 'Waste', 'waste'],
];
const FAILURE_STATES = ['failed', 'rejected', 'timeout', 'stale_result'];
function renderIntegrationSummary(integrations, messages, health) {
  const mock = integrations.mode === 'mock';
  const hubNote = health?.transport?.last_error ? 'Hub reported a transport error' : 'Based on the latest partner messages';
  $('integrationCaption').textContent = mock ? 'Local mock mode · Joint partner testing pending' : 'Hub mode · ' + hubNote;
  const rows = SECTORS.filter(([id]) => integrations.relationships[id]).map(([id, label, sectorIcon]) => {
    const links = integrations.links.filter(link => link.relationship_id === id && link.enabled);
    const enabled = links.length > 0;
    const partnerIds = new Set(links.map(link => link.direction === 'inbound' ? link.sender_id : link.receiver_id));
    const partnerMessages = messages?.filter(message => message.relationship_id === id && message.direction === 'in'
      && partnerIds.has(message.source_agent_id)
      && (mock ? message.origin === 'local-mock' : ['hub', 'webhook'].includes(message.origin))) || [];
    const message = partnerMessages[0];
    let status = 'Pending', tone = 'warn', note = 'Awaiting partner activity';
    if (!enabled) {
      status = 'Disabled'; tone = 'mute'; note = 'Disabled in configuration';
    } else if (mock) {
      status = 'Local Mock'; tone = 'info'; note = 'Joint partner testing pending';
      if (message) note = message.accepted && !FAILURE_STATES.includes(message.status) ? 'Local response recorded' : 'Local rejection recorded';
      else if (links.some(link => Object.keys(link.partner_outcomes).length)) note = 'Local mock activity recorded';
    } else if (!messages) {
      status = 'Unavailable'; tone = 'mute'; note = 'Partner history unavailable';
    } else if (message) {
      const failed = !message.accepted || FAILURE_STATES.includes(message.status);
      status = failed ? 'Failed' : 'Connected';
      tone = failed ? 'bad' : 'ok';
      note = failed ? 'Latest inbound message failed' : 'Valid inbound partner activity';
    }
    return `<div class="sector-row"><span class="metric-icon">${icon(sectorIcon)}</span>
      <span class="sector-name"><b>${label}</b><small>${note}</small></span>
      ${pill(status, 'status-dot ' + tone)}
    </div>`;
  });
  setPanel('integrationSummary', rows.length ? `<div class="sector-grid">${rows.join('')}</div>` : empty('No sector relationships are configured.'));
}

function renderRecentActivity(data, tasks) {
  const activity = [...data.activity, ...data.decisions].sort((a, b) => b.created_at.localeCompare(a.created_at)
    || Number(Boolean(b.summary)) - Number(Boolean(a.summary)) || b.seq - a.seq).slice(0, 5);
  if (!activity.length) {
    setPanel('recentActivity', empty('No agent activity recorded yet.'));
    return;
  }
  setPanel('recentActivity', `<div class="activity-list">${activity.map(item => {
    const relatedIncident = item.incident_id || (item.correlation_id
      && S.incidents.find(incident => incident.correlation_id === item.correlation_id)?.incident_id);
    const task = item.correlation_id && tasks.find(entry => entry.correlation_id === item.correlation_id);
    const related = relatedIncident ? 'Incident update' : (task && words(task.task_type.split('.').slice(1).join(' ').replace(/-/g, ' ')));
    let description = (item.summary || item.reason || '').replace(/\s*\{[^{}]*\}/g, '').trim().replace(/:\s*$/, '');
    description = friendlyDescription(description);
    const status = item.status || item.decision;
    const tone = ({sending: 'info', waiting: 'warn', HOLD: 'warn', REJECTED: 'bad', QUALITY_ALERT: 'bad'}[status] || stateCls(status));
    const label = status === 'sending' ? 'Hand-off sent' : words(status.toLowerCase());
    return `<div class="activity-row"><span class="metric-icon">${icon('bot')}</span><div>
      <b>${esc(agentName(item.agent_id))}</b><p>${esc(description || words(item.decision))}</p>
      <small>${displayTime(item.created_at)}${related ? ' · ' + esc(related) : ''}</small>
    </div>${pill(label, tone)}</div>`;
  }).join('')}</div>`);
}

function friendlyDescription(text) {
  let description = String(text || '');
  for (const zone of S.zones) description = description.replaceAll(zone.zone_id, zone.name);
  for (const pipe of S.pipes) description = description.replaceAll(pipe.asset_id, `Water pipe ${pipe.asset_id.split('-').at(-1)}`);
  for (const incident of S.incidents) description = description.replaceAll(incident.incident_id, incident.kind === 'leak' ? 'the reported leak' : 'the water quality alert');
  return description;
}

async function renderOverviewExtras() {
  const [activity, tasks, integrations, messages, health] = await Promise.allSettled([
    api('/api/activity?limit=12'), api('/api/tasks'), api('/api/integrations'),
    api('/api/messages?channel=external&limit=300'),
    S.mode === 'hub' ? api('/health').catch(error => {
      if (error.body?.transport) return error.body;
      throw error;
    }) : null,
  ]);
  if (activeTab !== 'dashboard') return;
  if (activity.status === 'fulfilled') renderRecentActivity(activity.value, tasks.value || []);
  else setPanel('recentActivity', empty('Agent activity is unavailable. Refresh to try again.'));
  if (integrations.status === 'fulfilled') renderIntegrationSummary(integrations.value, messages.value, health.value);
  else {
    $('integrationCaption').textContent = 'Configured cross-sector relationships';
    setPanel('integrationSummary', empty('Integration status is unavailable. Refresh to try again.'));
  }
}

/* ---------------- network map ---------------- */
const MAP_BOUNDS = {latMin: 31.507, latMax: 31.555, lonMin: 35.083, lonMax: 35.131, width: 900, height: 640};
const mapPoint = ({lat, lon}) => {
  const east = (lon - MAP_BOUNDS.lonMin) / (MAP_BOUNDS.lonMax - MAP_BOUNDS.lonMin) * MAP_BOUNDS.width;
  const south = (MAP_BOUNDS.latMax - lat) / (MAP_BOUNDS.latMax - MAP_BOUNDS.latMin) * MAP_BOUNDS.height;
  return [510 + .79 * (east - south), 35 + .46 * (east + south)];
};
const mapLine = geometry => (geometry?.coordinates || []).map(([lon, lat]) => mapPoint({lat, lon}));
const MAP_TYPES = {
  zone: ['Service zone', 'zones'], pipe: ['Water pipe', 'pipe'], tank: ['Storage tank', 'storage'],
  hydrant: ['Hydrant', 'hydrant'], pump: ['Pump station', 'zap'], segment: ['Road segment', 'road'],
  incident: ['Incident', 'alert'], maintenance: ['Maintenance task', 'tools'], depot: ['Maintenance depot', 'tools'],
};
let mapItems = [];
let mapLayer = 'all';
let mapZoom = 1;
const isActiveIncident = incident => !['resolved', 'closed'].includes(incident.status);
function canCompleteRepair(request) {
  const status = request.status.startsWith('reopen_')
    ? request.timeline?.findLast(step => !step.status.startsWith('reopen_'))?.status
    : request.status;
  return status === 'crew_en_route' && request.reason_code !== 'STALE_DATA';
}
const repairButton = request => canCompleteRepair(request)
  ? `<button type="button" class="ghost map-repair" data-repair="${esc(request.request_id)}">Mark repair completed</button>` : '';

function makeMapItems() {
  const numbered = (label, id) => {
    const number = id.match(/-DEMO-(\d+)$/)?.[1];
    return number ? label + ' ' + number : label;
  };
  const items = (kind, rows, present) => rows.map(data => {
    const {id, label, points, state, tone, zoneIds = data.zone_id ? [data.zone_id] : [], shape = 'marker'} = present(data);
    const [type, marker] = MAP_TYPES[kind];
    return {kind, id, label, points, state, tone, zoneIds, shape, type, marker, data};
  });
  return [
    ...items('zone', S.zones, zone => {
      const unsafe = zone.quality_state === 'unsafe';
      return {id: zone.zone_id, label: zone.name, state: unsafe ? 'Unsafe water' : words(zone.service_state),
        tone: unsafe ? 'bad' : stateCls(zone.service_state), shape: 'area',
        points: zone.polygon.map(([lat, lon]) => mapPoint({lat, lon}))};
    }),
    ...items('segment', S.segments, road => {
      const closed = road.state === 'closed';
      const zoneIds = [...new Set([...S.pipes, ...S.maintenance]
        .filter(item => item.segment_id === road.segment_id).map(item => item.zone_id).filter(Boolean))];
      return {id: road.segment_id, label: numbered('Road segment', road.segment_id), state: closed ? 'Closed road' : words(road.state),
        tone: closed ? 'bad' : 'ok', shape: 'line', points: mapLine(road.geometry), zoneIds};
    }),
    ...items('maintenance', S.maintenance, request => ({
      id: request.request_id, label: request.route?.geometry && canCompleteRepair(request) ? 'Maintenance route' : 'Maintenance request',
      state: words(request.status), tone: stateCls(request.status), shape: 'line',
      points: request.status !== 'completed' ? mapLine(request.route?.geometry) : [],
    })),
    ...items('pipe', S.pipes, pipe => ({
      id: pipe.asset_id, label: numbered('Pipe', pipe.asset_id), state: ({leak: 'Leak detected', suspected: 'Suspected leak'})[pipe.status] || words(pipe.status),
      tone: stateCls(pipe.status), shape: 'line', points: mapLine(pipe.geometry),
    })),
    ...items('tank', S.tanks, tank => ({
      id: tank.tank_id, label: numbered('Storage tank', tank.tank_id), points: [mapPoint(tank.location)],
      state: Number.isFinite(tank.level_m3) ? 'Level reported' : 'Level unavailable', tone: Number.isFinite(tank.level_m3) ? 'info' : 'mute',
    })),
    ...items('pump', S.pumps, pump => {
      const energy = S.energy.find(supply => supply.facility_id === pump.facility_id);
      const expired = energy && Date.parse(energy.valid_until) <= Date.parse(S.time);
      return {id: pump.asset_id, label: numbered('Pump station', pump.asset_id), points: [mapPoint(pump.location)],
        state: expired ? 'Supply data expired' : energy ? 'Power supply: ' + words(energy.supply_state).toLowerCase() : 'Supply data unavailable',
        tone: expired ? 'warn' : energy?.supply_state === 'available' ? 'ok' : 'mute'};
    }),
    ...items('hydrant', S.hydrants, hydrant => ({
      id: hydrant.hydrant_id, label: numbered(hydrant.dedicated ? 'Dedicated hydrant' : 'Hydrant', hydrant.hydrant_id),
      state: words(hydrant.status), tone: hydrant.status === 'in_service' ? 'ok' : 'mute', points: [mapPoint(hydrant.location)],
    })),
    ...items('depot', S.depot ? [S.depot] : [], depot => ({
      id: depot.depot_id, label: 'Maintenance depot', state: 'Dispatch location', tone: 'info', points: [mapPoint(depot.location)],
    })),
    ...items('incident', S.incidents, incident => ({
      id: incident.incident_id, label: ({leak: 'Pipe leak', quality: 'Water quality alert'})[incident.kind] || words(incident.kind),
      state: words(incident.status), tone: incident.severity === 'critical' ? 'bad' : 'warn',
      points: isActiveIncident(incident) ? [mapPoint(incident.location)] : [],
    })),
  ];
}

const mapSelection = () => selected && mapItems.find(item => item.kind === selected[0] && item.id === selected[1]);
const mapZoneNames = item => item.zoneIds.map(zoneName).join(', ');
const mapPickAttributes = item => `data-map-pick="${item.kind}" data-id="${esc(item.id)}"`;
const mapMeasure = (value, unit) => Number.isFinite(value) ? `${number(value, 3)}${unit ? ' ' + unit : ''}` : '';
const mapTime = time => time ? displayTime(time) : '';

function zoneLabelBox(zone) {
  const [x, y] = zone.points.reduce((a, b) => a[1] < b[1] ? a : b);
  const width = Math.max(zone.label.length * 9, zone.state.length * 7 + 13);
  const sharedBoundary = mapItems.some(item => item.kind === 'zone' && item !== zone && insideMapZone([x, y - 12], item.points));
  const anchor = sharedBoundary ? zone.points.reduce((a, b) => a[0] < b[0] ? a : b) : [x, y];
  const left = sharedBoundary ? anchor[0] - width - 10 : anchor[0] - width / 2;
  const top = sharedBoundary ? anchor[1] - 19 : anchor[1] - 40;
  return {left, right: left + width, top, bottom: top + 38, anchor};
}

function insideMapZone([x, y], polygon) {
  let inside = false;
  for (let index = 0, previous = polygon.length - 1; index < polygon.length; previous = index++) {
    const [ax, ay] = polygon[previous], [bx, by] = polygon[index];
    if ((ay > y) !== (by > y) && x < ax + (bx - ax) * (y - ay) / (by - ay)) inside = !inside;
  }
  return inside;
}

function placeMapMarkers() {
  const markers = mapItems.filter(item => item.shape === 'marker' && item.points.length);
  markers.sort((a, b) => Number(b.kind === 'incident') - Number(a.kind === 'incident'));
  const zones = new Map(mapItems.filter(item => item.kind === 'zone').map(zone => [zone.id, zone]));
  const labels = Array.from(zones.values(), zoneLabelBox);
  const placed = [];
  for (const marker of markers) {
    const point = marker.points[0];
    const candidates = [point];
    for (const distance of [35, 57, 80]) {
      for (const angle of [0, -Math.PI / 2, Math.PI, Math.PI / 2, -Math.PI / 4, Math.PI / 4, -3 * Math.PI / 4, 3 * Math.PI / 4]) {
        candidates.push([point[0] + Math.cos(angle) * distance, point[1] + Math.sin(angle) * distance]);
      }
    }
    const available = candidates.filter(([x, y]) => {
      const coversLabel = labels.some(label => x + 16 > label.left && x - 16 < label.right && y + 16 > label.top && y - 16 < label.bottom);
      return !coversLabel && placed.every(([px, py]) => Math.hypot(x - px, y - py) >= 58);
    });
    const polygon = zones.get(marker.zoneIds[0])?.points;
    marker.markerPosition = (polygon && available.find(candidate => insideMapZone(candidate, polygon))) || available[0] || point;
    placed.push(marker.markerPosition);
  }
}

function mapBox(points) {
  const xs = points.map(point => point[0]), ys = points.map(point => point[1]);
  return {left: Math.min(...xs), right: Math.max(...xs), top: Math.min(...ys), bottom: Math.max(...ys)};
}

function renderMapCamera() {
  const coordinates = mapItems.flatMap(item => item.markerPosition ? [...item.points, item.markerPosition] : item.points);
  const bounds = coordinates.length ? mapBox(coordinates) : {left: 0, top: 0, right: MAP_BOUNDS.width, bottom: MAP_BOUNDS.height};
  const naturalW = Math.max(180, bounds.right - bounds.left) + 94;
  const naturalH = Math.max(145, bounds.bottom - bounds.top) + 142;
  const aspect = 900 / 640;
  const width = Math.max(naturalW, naturalH * aspect) / mapZoom;
  const height = width / aspect;
  const selectedItem = mapSelection();
  const points = selectedItem?.markerPosition ? [selectedItem.markerPosition] : selectedItem?.points;
  const aim = mapZoom > 1 && points?.length ? mapBox(points) : bounds;
  const left = (aim.left + aim.right - width) / 2, top = (aim.top + aim.bottom - height) / 2;
  $('map').setAttribute('viewBox', [left, top, width, height].join(' '));
  if ($('map').classList.contains('cityView')) {
    const [x,y] = sceneSlot(selectedItem) || [858,458];
    const w = 1717/mapZoom, h = 916/mapZoom;
    const origin = (c,size,limit) => Math.max(0,Math.min(limit-size,c-size/2));
    $('map').setAttribute('viewBox',[origin(x,w,1717),origin(y,h,916),w,h].join(' '));
  }
  $('mapZoomIn').disabled = mapZoom >= 2.25;
  $('mapZoomOut').disabled = mapZoom <= 1;
}

function renderMapFeature(item, interactive) {
  const {kind, id, label, points, state, tone, shape, marker, data} = item;
  if (!points.length) return '';
  const stale = kind === 'hydrant' && !data.fresh ? ' map-stale' : '';
  const style = `map-feature map-kind-${kind} map-tone-${tone}${stale}${interactive ? '' : ' map-context'}`;
  const zones = mapZoneNames(item);
  const severity = kind === 'incident' ? words(data.severity) + ' severity · ' : '';
  const name = [label, zones === label ? '' : zones, severity + state].filter(Boolean).join(' · ');
  const control = interactive ? `role="button" tabindex="0" data-k="${kind}" data-id="${esc(id)}" aria-label="${esc(name)}" aria-pressed="false"` : 'aria-hidden="true"';
  const vertices = points.map(point => point.map(value => value.toFixed(2)).join(',')).join(' ');
  if (shape === 'area') {
    return `<g class="${style}" ${control}><title>${esc(name)}</title><polygon class="map-zone-base" points="${vertices}" transform="translate(0 9)"/><polygon class="map-zone-shape" points="${vertices}"/></g>`;
  }
  if (shape === 'line') {
    return `<g class="${style}" ${control}><title>${esc(name)}</title>
      <polyline class="map-line-hit" points="${vertices}"/><polyline class="map-line-underlay" points="${vertices}"/>
      <polyline class="map-line-stroke" points="${vertices}"/>${kind === 'pipe' ? `<polyline class="map-pipe-shine" points="${vertices}"/><polyline class="map-flow-pulse" points="${vertices}"/>${[points[0], points.at(-1)].map(([x,y]) => `<circle class="map-pipe-joint" cx="${x}" cy="${y}" r="5"/>`).join('')}` : ''}</g>`;
  }
  const [x, y] = item.markerPosition || points[0];
  const dx = points[0][0] - x;
  const dy = points[0][1] - y;
  const equipment = renderEquipment(item);
  const badge = kind === 'incident'
    ? '<path class="map-marker-body" d="M0-21 18-11v22L0 21l-18-10v-22z"/>' : '<rect class="map-marker-body" x="-14" y="-14" width="28" height="28" rx="8"/>';
  return `<g class="${style}" ${control} transform="translate(${x} ${y})"><title>${esc(name)}</title>
    ${dx || dy ? `<path class="map-marker-leader" d="M0 0 ${dx} ${dy}"/><circle class="map-marker-anchor" cx="${dx}" cy="${dy}" r="2.5"/>` : ''}
    <circle class="map-marker-hit" r="${equipment ? 32 : 21}"/><circle class="map-marker-ring" r="${equipment ? 32 : 24}"/>
    ${equipment || `${badge}<use class="map-marker-icon" href="#i-${marker}" x="-10" y="-10" width="20" height="20"/>`}
    ${equipment ? `<text class="equipment-label" y="30" text-anchor="middle">${esc(kind === 'depot' ? 'Depot' : label.replace('Dedicated hydrant', 'Hydrant'))}</text>` : ''}</g>`;
}

function renderZoneLabels(items) {
  return items.filter(item => item.kind === 'zone').map(item => {
    const {left, right, top, anchor} = zoneLabelBox(item);
    const leader = anchor[0] > right ? `<path class="zone-label-leader" d="M${right} ${top + 19} L${anchor[0]} ${anchor[1]}"/>` : '';
    return `<g class="map-feature map-kind-zone map-tone-${item.tone}" aria-hidden="true">${leader}<g class="map-zone-label" transform="translate(${left} ${top + 20})"><text>${esc(item.label)}</text><circle cy="18" r="3.2" cx="3.5"/><text class="map-zone-state" x="13" y="22">${esc(item.state)}</text></g></g>`;
  }).join('');
}

function renderEquipment({kind, data}) {
  if (kind === 'tank') {
    const level = tankMeasured(data) ? Math.max(0, Math.min(100, tankPercent(data))) : 0;
    const waterY = 14 - level * .48;
    return `<g class="equipment"><ellipse class="equipment-shadow" cy="18" rx="31" ry="12"/>
      <path class="equipment-shell" d="M-24-32 V10 A24 10 0 0 0 24 10 V-32Z"/>
      <path class="equipment-water" d="M-22 ${waterY} Q0 ${waterY + 12} 22 ${waterY} V10 A22 8 0 0 1 -22 10Z"/>
      ${[-21,-9,3].map(y => `<path class="equipment-detail" d="M-24 ${y} Q0 ${y + 14} 24 ${y}"/>`).join('')}
      <ellipse class="equipment-top" cy="-32" rx="24" ry="10"/><ellipse class="equipment-detail" cy="-34" rx="8" ry="4"/>
      <path class="equipment-detail" d="M8-34 V-49 L25-40 V-20"/><path class="equipment-detail" d="M-24 5 L-33 10 V18"/>
      <text class="equipment-value" y="-13" text-anchor="middle">${tankMeasured(data) ? Math.round(level) + '%' : '—'}</text></g>`;
  }
  if (kind === 'pump' || kind === 'depot') {
    return `<g class="equipment"><path class="equipment-shadow" d="M-39 7 0-15 39 7 0 30Z"/>
      <path class="equipment-shell" d="M-34-19 0 0V23L-34 4Z"/><path class="equipment-side" d="M0 0 34-19V4L0 23Z"/><path class="equipment-top" d="M-34-19 0-39 34-19 0 0Z"/>
      <path class="equipment-detail" d="M-25-15v17m9-12v17m9-12v17M7 2l18-10v15L7 17Z"/>
      ${kind === 'pump' ? '<path class="equipment-pipe" d="M-34-9 -47-2v15l12 7M15-30v-12l15-8 12 8v14"/><ellipse class="equipment-top" cx="-8" cy="-20" rx="13" ry="7"/><use class="map-marker-icon" href="#i-zap" x="8" y="0" width="16" height="16"/>' : '<path class="equipment-detail" d="M-13-27 7-15 19-22 -1-34Z"/><use class="map-marker-icon" href="#i-tools" x="8" y="0" width="16" height="16"/>'}</g>`;
  }
  if (kind === 'hydrant') {
    return `<g class="equipment"><ellipse class="equipment-shadow" cy="13" rx="15" ry="7"/><path class="equipment-shell" d="M-8-17V8Q0 15 8 8V-17Z"/><ellipse class="equipment-top" cy="-17" rx="9" ry="5"/><path class="equipment-pipe" d="M-8-8h-7v7h7M8-8h7v7H8"/><path class="equipment-detail" d="M-11 10Q0 17 11 10M0-22v-5"/></g>`;
  }
  return '';
}

function mapListRow(item, badge) {
  return `<button type="button" class="map-list-row" ${mapPickAttributes(item)}>
    <span class="map-list-icon map-tone-${item.tone}">${icon(item.marker)}</span>
    <span><b>${esc(item.label)}</b><small>${esc(mapZoneNames(item) || item.type)}</small></span>
    ${badge || icon('chevron')}
  </button>`;
}

// Coordinates in the 1717 x 916 artwork. Equipment numbers follow the demo asset IDs.
const sceneSlots = {
  zone: [[314,414],[616,46],[1170,438],[206,300]],
  tank: [[697,349,78],[846,122,83],[1355,641,82],[263,501,79]],
  hydrant: [[750,473,53],[888,473,53],[895,274,54],[1143,681,53],[439,533,52]],
  pump: [[1010,165,80]], depot: [[667,224,68]]
};
let detailedMap = false;
function sceneSlot(item) {
  if (!item) return;
  return sceneSlots[item.kind]?.[item.kind === 'depot' ? 0 : Number(item.id.split('-').at(-1))-1];
}
function sceneFeature(item) {
  const [x,y,offset] = sceneSlot(item);
  const zone = item.kind === 'zone';
  const label = item.kind === 'depot' ? 'Depot' : item.label.replace('Dedicated hydrant','Hydrant');
  const w = label.length * 11 + 30;
  const level = item.kind === 'tank' && tankMeasured(item.data) ? Math.round(tankPercent(item.data))+'%' : '';
  const color = {ok:'#078649',warn:'#af5600',bad:'#bd2346'}[item.tone] || '#47587d';
  return `<g class="sceneAsset" transform="translate(${x} ${y})" role="button" tabindex="0" data-k="${item.kind}" data-id="${esc(item.id)}" aria-label="${esc([label,level,item.state].join(' '))}">
    <title>${esc(label+' - '+item.state)}</title>
    ${zone ? `<text font-size="32">${esc(label)}</text><circle fill="${color}" cx="10" cy="26" r="7"/><text fill="${color}" x="26" y="34" font-size="23">${esc(item.state)}</text>` :
    `<rect x="${-w/2}" y="${-offset+12}" width="${w}" height="${offset*2}" fill="transparent"/>
    <text text-anchor="middle" font-size="28" y="9">${level}</text>
    <rect class="sceneBadge" x="${-w/2}" y="${offset-19}" width="${w}" height="33" rx="13"/>
    <text text-anchor="middle" y="${offset+5}" font-size="21">${esc(label)}</text>`}
  </g>`;
}
$('mapMode').onclick = () => {
  detailedMap = !detailedMap;
  mapZoom = 1;
  renderMapLayers();
};

function renderMapLayers() {
  const query = $('mapSearch').value.trim().toLowerCase();
  const matches = mapItems.filter(item => {
    if (item.kind === 'incident' && !isActiveIncident(item.data)) return false;
    const layerMatch = mapLayer === 'all' || mapLayer === item.kind || (mapLayer === 'maintenance' && item.kind === 'depot');
    const search = [item.label, item.type, item.id, item.state, mapZoneNames(item), ...item.zoneIds].join(' ').toLowerCase();
    return layerMatch && query.split(/\s+/).every(token => search.includes(token));
  });
  const visible = new Set(matches);
  const focused = $('map').contains(document.activeElement) ? document.activeElement.dataset : null;
  const scene = !detailedMap && mapLayer === 'all' && !query && !matches.some(i => i.kind === 'incident' || (i.kind === 'maintenance' && i.points.length)) && matches.filter(sceneSlot).length === 15;
  $('mapMode').disabled = !scene && !detailedMap;
  $('mapMode').textContent = detailedMap ? 'City view' : 'Detailed schematic';
  $('map').classList.toggle('cityView',scene);
  setPanel('mapFeatures', scene ? '<image href="/static/network.png" width="1717" height="916"/>' + matches.filter(sceneSlot).map(sceneFeature).join('') : mapItems.filter(item => item.kind === 'zone' || visible.has(item))
    .map(item => renderMapFeature(item, visible.has(item))).join('') + renderZoneLabels(mapItems));
  renderMapCamera();
  const current = mapSelection();
  let previousFocus;
  $('mapFeatures').querySelectorAll('[data-k]').forEach(feature => {
    const {k, id} = feature.dataset;
    const picked = current?.kind === k && current.id === id;
    feature.classList.toggle('map-selected', picked);
    feature.setAttribute('aria-pressed', String(picked));
    if (focused?.k === k && focused.id === id) previousFocus = feature;
  });
  if (previousFocus && document.activeElement !== previousFocus) previousFocus.focus({preventScroll: true});
  $('mapFilters').querySelectorAll('button').forEach(button => button.setAttribute('aria-pressed', String(button.dataset.layer === mapLayer)));
  $('mapSearchResults').hidden = !query;
  if (query) setPanel('mapSearchResults', matches.length
    ? `<p class="map-results-count" role="status">${matches.length} ${matches.length === 1 ? 'match' : 'matches'}</p>${matches.map(item => mapListRow(item)).join('')}`
    : empty('No assets or zones match this search.'));
  const hasVisibleFeatures = matches.some(item => item.points.length);
  $('mapEmpty').hidden = hasVisibleFeatures;
  if (!hasVisibleFeatures) $('mapEmpty').textContent = matches.length
    ? 'Matching records are available in the search results or maintenance list.'
    : query ? 'No matching map features.' : 'There are no features in this layer.';
}

function mapDetailsRows(item) {
  const {data, kind} = item;
  const field = (label, value) => [label, esc(value)];
  const reading = (label, value, unit) => field(label, mapMeasure(value, unit));
  const when = (label, value) => [label, mapTime(value)];
  const road = id => mapItems.find(feature => feature.kind === 'segment' && feature.id === id);
  const quality = values => QUALITY_METRICS.map(metric => reading(metric.label, values?.[metric.key], metric.unit));
  switch (kind) {
    case 'zone': {
      const observation = S.quality[data.zone_id];
      return [field('Water quality', words(data.quality_state)), ...quality(observation?.values),
        when('Quality observed', observation?.observed_at), ['Irrigation availability', irrigation(data)],
        when('Availability observed', data.availability_observed_at), when('Restoration estimate', data.restoration_eta)];
    }
    case 'pipe':
      return [reading('Pressure', data.reading?.pressure_kpa, 'kPa'), reading('Flow', data.reading?.flow_lps, 'L/s'),
        field('Reading status', !data.reading ? 'Awaiting sensor data' : !data.reading_fresh ? 'Stale'
          : data.reading_complete ? 'Fresh' : 'Incomplete reading'),
        reading('Baseline pressure', data.baseline_kpa, 'kPa'), reading('Baseline flow', data.baseline_lps, 'L/s'),
        reading('Diameter', data.diameter_mm, 'mm'), field('Associated road', road(data.segment_id)?.state)];
    case 'tank':
      return [reading('Tank level', data.level_m3, 'm³'), reading('Capacity', data.capacity_m3, 'm³'),
        reading('Storage filled', tankMeasured(data) ? tankPercent(data) : null, '%')];
    case 'hydrant':
      return [reading('Pressure', data.pressure_kpa, 'kPa'),
        field('Reading status', Number.isFinite(data.pressure_kpa) ? (data.fresh ? 'Fresh' : 'Stale') : 'Awaiting sensor data')];
    case 'pump': {
      const supply = S.energy.filter(record => record.facility_id === data.facility_id);
      const energy = supply.find(record => record.asset_id === data.asset_id) || supply.find(record => record.asset_id == null);
      const supplyStatus = !energy ? 'No supply record' : !energy.fresh ? 'Stale or expired'
        : energy.supply_state === 'unavailable' ? 'Unavailable'
        : energy.supply_state === 'unknown' || !Number.isFinite(energy.available_kw) ? 'Unknown'
        : energy.available_kw === 0 ? 'No available power' : words(energy.supply_state);
      return [reading('Rated power', data.rated_kw, 'kW'), reading('Reported power', energy?.available_kw, 'kW'),
        field('Supply status', supplyStatus),
        field('Backup supply', energy?.backup_state ? words(energy.backup_state) : ''), when('Supply observed', energy?.observed_at)];
    }
    case 'segment':
      return [when('Status effective from', data.effective_from), when('Closure scheduled until', data.effective_until)];
    case 'incident':
      return [field('Detected by', agentName(data.detected_by)),
        reading('Pressure at detection', data.detail?.pressure_kpa, 'kPa'), reading('Flow at detection', data.detail?.flow_lps, 'L/s'),
        ...quality(data.detail?.values), when('Detected', data.created_at)];
    case 'maintenance':
      return [field('Associated road', road(data.segment_id)?.state), reading('Route estimate', data.route?.eta_s, 's'),
        when('Route valid until', data.route?.valid_until), when('Closure scheduled until', data.effective_until)];
    default:
      return [];
  }
}

function relatedMapItems(item) {
  const assetId = item.data.asset_id || (item.kind === 'tank' ? item.id : null);
  const segmentId = item.data.segment_id || (item.kind === 'segment' ? item.id : S.pipes.find(pipe => pipe.asset_id === assetId)?.segment_id);
  const incidentId = item.data.incident_id;
  const assets = new Set([assetId, ...S.pipes.filter(pipe => segmentId && pipe.segment_id === segmentId).map(pipe => pipe.asset_id)].filter(Boolean));
  const requests = S.maintenance.filter(request => request.request_id === item.id || (assetId && request.asset_id === assetId)
    || (segmentId && request.segment_id === segmentId) || (incidentId && request.incident_id === incidentId)
    || (item.kind === 'zone' && request.zone_id === item.id));
  const incidents = new Set(requests.map(request => request.incident_id));
  return mapItems.filter(other => {
    if (other === item) return false;
    if (other.kind === 'incident') return incidents.has(other.id) || assets.has(other.data.asset_id)
      || (item.kind === 'zone' && other.data.zone_id === item.id);
    if (other.kind === 'maintenance') return requests.includes(other.data);
    if (other.kind === 'pipe') return assets.has(other.id);
    return other.kind === 'segment' && other.id === segmentId;
  });
}

function renderMapDetail() {
  const item = mapSelection();
  $('mapClearSelection').hidden = !item;
  if (!item) {
    setPanel('mapDetail', `<div class="map-detail-empty">${icon('map')}<p>Select an asset or incident on the map to inspect its details.</p></div>`);
    return;
  }
  const {polygon, geometry, ...attributes} = item.data;
  const rows = [
    ['Type', esc(item.type)], ['Zone', esc(mapZoneNames(item) || 'Unavailable')],
    ['Last updated', mapTime(item.data.updated_at) || 'Unavailable'],
    ...mapDetailsRows(item).filter(([, value]) => value),
  ];
  const related = relatedMapItems(item);
  const techOpen = $('mapDetail').querySelector('.map-technical')?.open && $('mapDetail').querySelector('code')?.textContent === item.id;
  setPanel('mapDetail', `<div class="map-selection-heading">
    <span class="map-list-icon map-tone-${item.tone}">${icon(item.marker)}</span>
    <div><h3>${esc(item.label)}</h3><small class="muted">${esc(mapZoneNames(item) || item.type)}</small></div>
  </div>
  <div class="map-selection-status">${pill(item.state, 'status-dot ' + (item.kind === 'incident' ? 'info' : item.tone))}${item.kind === 'incident' ? pill(words(item.data.severity) + ' severity', item.tone) : ''}</div>
  <dl class="map-fields">${rows.map(([label, value]) => `<div><dt>${label}</dt><dd>${value}</dd></div>`).join('')}</dl>
  ${item.kind === 'maintenance' ? repairButton(item.data) : ''}
  ${related.length ? `<div class="map-related"><h3>Related records</h3>${related.map(record => record.kind === 'maintenance'
    ? `<div class="map-related-maintenance">${mapListRow(record, pill(record.state, record.tone))}${repairButton(record.data)}</div>`
    : mapListRow(record, pill(record.state, record.tone))).join('')}</div>` : ''}
  <details class="map-technical"><summary>Technical details</summary><code>${esc(item.id)}</code><pre class="json small">${esc(JSON.stringify(attributes, null, 2))}</pre></details>`);
  if (techOpen) $('mapDetail').querySelector('.map-technical').open = true;
}

function renderMapSummary() {
  const closed = S.segments.filter(segment => segment.state === 'closed').length;
  const metrics = [
    ['Zones', S.zones.length, 'zones', 'water'],
    ['Pipes', S.pipes.length, 'pipe', 'water'],
    ['Active incidents', activeIncidents().length, 'alert', S.network_status === 'critical' ? 'critical' : activeIncidents().length ? 'warning' : 'route'],
    ['Maintenance tasks', S.maintenance.length, 'tools', 'route'],
    ['Closed roads', closed, 'road', closed ? 'critical' : 'road'],
  ];
  setPanel('mapSummary', metrics.map(([label, value, marker, tone]) => `<div class="map-stat">
    <span class="map-stat-icon map-${tone}">${icon(marker)}</span>
    <div><span>${label}</span><strong>${number(value, 0)}</strong></div>
  </div>`).join(''));
}

function renderMap() {
  mapItems = makeMapItems();
  placeMapMarkers();
  if (selected && !mapSelection()) selected = null;
  renderMapSummary();
  renderMapLayers();
  renderMapCamera();
  renderMapDetail();
  const alerts = mapItems.filter(item => item.kind === 'incident' && isActiveIncident(item.data));
  alerts.sort((a, b) => Number(b.tone === 'bad') - Number(a.tone === 'bad') || (b.data.updated_at || '').localeCompare(a.data.updated_at || ''));
  setPanel('mapIncidentList', alerts.length ? alerts.map(item => mapListRow(item, pill(words(item.data.severity), item.tone))).join('')
    : empty('No active incidents across the network.'));
  const maintenance = mapItems.filter(item => item.kind === 'maintenance');
  setPanel('maintList', maintenance.length ? maintenance.map(item => `<div class="map-maintenance-row">
    ${mapListRow(item, pill(item.state, item.tone))}
    ${item.data.closure_state && item.data.closure_state !== 'none' ? `<span class="map-road-state">Road closure: ${esc(words(item.data.closure_state))}</span>` : ''}
    ${recoveryLabel(item.data)}${repairButton(item.data)}
  </div>`).join('') : empty('No maintenance requests.'));
}

function selectMapItem(kind, id, fromMap) {
  selected = [kind, id];
  if (!sceneSlot(mapSelection())) detailedMap = true;
  if (!fromMap) {
    $('mapSearch').value = '';
    mapLayer = 'all';
  }
  renderMapLayers();
  renderMapCamera();
  renderMapDetail();
  const item = mapSelection();
  $('mapSelectionStatus').textContent = item ? 'Selected ' + item.label + '. Details updated.' : '';
  if (matchMedia('(max-width: 1080px)').matches) {
    $('mapDetailTitle').focus({preventScroll: true});
    $('mapDetailsCard').scrollIntoView({block: 'start'});
  } else if (!fromMap) {
    $('mapDetailTitle').focus({preventScroll: true});
  }
}

$('tab-map').addEventListener('click', event => {
  const feature = event.target.closest('[data-k], [data-map-pick]');
  if (feature) selectMapItem(feature.dataset.k || feature.dataset.mapPick, feature.dataset.id, Boolean(feature.dataset.k));
  const filter = event.target.closest('[data-layer]');
  if (filter) {
    mapLayer = filter.dataset.layer;
    renderMapLayers();
  }
});
$('map').addEventListener('keydown', event => {
  const feature = event.target.closest('[data-k]');
  if (!feature || !['Enter', ' '].includes(event.key)) return;
  event.preventDefault();
  selectMapItem(feature.dataset.k, feature.dataset.id, true);
});
$('mapSearch').addEventListener('input', renderMapLayers);
$('mapSearch').addEventListener('keydown', event => {
  if (event.key === 'Escape' && $('mapSearch').value) {
    $('mapSearch').value = '';
    renderMapLayers();
  }
  if (event.key === 'Enter' && !$('mapSearchResults').hidden) {
    $('mapSearchResults').querySelector('button')?.click();
  }
});
$('mapClearSelection').onclick = () => {
  selected = null;
  renderMapLayers();
  renderMapCamera();
  renderMapDetail();
  $('mapSelectionStatus').textContent = 'Selection cleared.';
  $('mapDetailTitle').focus();
};
$('mapFit').onclick = () => { mapZoom = 1; renderMapCamera(); };
$('mapZoomIn').onclick = () => { mapZoom = Math.min(2.25, mapZoom * 1.5); renderMapCamera(); };
$('mapZoomOut').onclick = () => { mapZoom = Math.max(1, mapZoom / 1.5); renderMapCamera(); };
async function renderOperations() {
  const lines = [];
  try {
    if (S.mode === 'hub') {
      // A degraded health response still includes delivery and readiness information.
      const health = await api('/health').catch(error => error.body);
      const t = health.transport;
      if (health.status !== 'ok' || !t.reachable || !t.polling_ready) {
        lines.push('Live Hub connection or registration incomplete. Check connectivity and agent registration before sending requests.');
      }
      for (const [label, counts] of [['Events', t.delivery_resolution], ['Task messages', t.task_delivery_resolution]]) {
        for (const row of counts || []) {
          if (row.resolution_status !== 'confirmed') lines.push(label + ' · ' + words(row.resolution_status) + ' × ' + row.count);
        }
      }
      for (const task of t.unresolved_tasks || []) lines.push(task.task_type + ' · ' + words(task.resolution_status));
      if (t.delivery_attention) lines.push('Review unresolved deliveries in Technical Logs before retrying.');
      if (!lines.length && activeTab === 'integrations') lines.push('Live Hub connected · No outstanding deliveries.');
    }
    const jobs = await api('/api/workflows/unresolved');
    if (jobs.length) {
      lines.push('Pending operations · ' + jobs.length);
      for (const job of jobs.slice(0, 4)) {
        lines.push([short(job.agent), job.kind, job.asset_id || job.zone_id, words(job.state),
          job.next_attempt_at && 'Next attempt ' + fmtT(job.next_attempt_at)].filter(Boolean).join(' · '));
      }
    }
  } catch {
    lines.push('Operation status unavailable. Refresh to check pending work.');
  }
  $('operations').hidden = !lines.length;
  $('operations').textContent = lines.join('\n');
}

async function renderRecovery() {
  const nodes = [...document.querySelectorAll('.tab.active [data-recovery]')];
  await Promise.all(nodes.map(async node => {
    try {
      const info = await api('/api/maintenance/' + encodeURIComponent(node.dataset.recovery) + '/recovery');
      const route = info.route_retry_eligible ? 'eligible' : 'on hold';
      const closure = info.closure_retry_eligible ? 'eligible' : 'unavailable';
      node.textContent = `Route retry: ${route} · ${info.remaining_assessments} assessments left · Closure retry: ${closure}`
        + (!info.route_retry_eligible && info.hold_reason ? ' — ' + info.hold_reason : '');
    } catch {
      node.textContent = 'Recovery status unavailable. Try Refresh.';
    }
  }));
}

const recoveryLabel = request => request.status === 'completed' ? '' :
  `<p class="small recovery" data-recovery="${esc(request.request_id)}">Checking recovery options…</p>`;

function renderMaintenance(id) {
  setPanel(id, S.maintenance.length ? S.maintenance.map(m => `<div class="feed it" style="display:block">
    <div class="row"><strong>${esc(zoneName(m.zone_id))}</strong>${pill(words(m.status), stateCls(m.status))}${m.closure_state && m.closure_state !== 'none' ? pill('Road ' + words(m.closure_state).toLowerCase(), stateCls(m.closure_state)) : ''}</div>
    <div class="muted small">${esc(m.asset_id ? 'Water pipe ' + m.asset_id.split('-').at(-1) : 'Repair request')}</div>
    ${recoveryLabel(m)}${canCompleteRepair(m) ? `<button class="ghost" style="margin-top:6px" data-repair="${esc(m.request_id)}">Mark repair completed</button>` : ''}
    <details class="map-technical"><summary>Request details</summary><p>${esc(m.request_id)} · ${esc(m.asset_id || 'No pipe')} · ${esc(m.segment_id || 'No road segment')}${m.road_state_version ? ' · v' + esc(m.road_state_version) : ''}${m.approval_ref ? ' · ' + esc(m.approval_ref) : ''}</p></details>
  </div>`).join('') : empty('No maintenance requests.'));
}
const pendingRepairs = new Set();
for (const list of [$('mapDetail'), $('maintList'), $('incidentMaintenance'), $('adminMaintenance')]) {
  list.addEventListener('click', async event => {
    const button = event.target.closest('[data-repair]');
    if (!button) return;
    const requestId = button.dataset.repair;
    if (pendingRepairs.has(requestId)) return;
    pendingRepairs.add(requestId);
    button.disabled = true;
    try {
      await post('/api/maintenance/' + encodeURIComponent(requestId) + '/complete');
      await refresh(true);
      reportSuccess('Repair marked completed.');
    } catch (error) {
      showFeedback('Repair could not be completed. ' + error.message, 'error');
    } finally {
      pendingRepairs.delete(requestId);
      button.disabled = false;
    }
  });
}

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
  act.activity.forEach(x => { if (x.action === 'local_handoff' && x.counterpart) { const k = short(x.agent_id) + '>' + short(x.counterpart); counts[k] = (counts[k] || 0) + 1; } });
  const s = [`<defs><marker id="ar" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto"><path d="M0,0L10,5L0,10z" fill="#1687eb"/></marker></defs>`];
  for (const [a, b] of LANES) {
    const [x1, y1] = POS[a], [x2, y2] = POS[b], n = counts[a + '>' + b] || 0;
    const dx = x2 - x1, dy = y2 - y1, L = Math.hypot(dx, dy), ux = dx / L, uy = dy / L, off = a === 'W5' ? 8 : -8;
    s.push(`<line x1="${x1 + ux * 34 - uy * off}" y1="${y1 + uy * 34 + ux * off}" x2="${x2 - ux * 36 - uy * off}" y2="${y2 - uy * 36 + ux * off}" stroke="${n ? '#1687eb' : '#b7cde0'}" stroke-width="${n ? Math.min(2 + n, 8) : 1.5}" marker-end="url(#ar)" opacity="${n ? .9 : .7}"/>`,
      `<text x="${(x1 + x2) / 2 - uy * 16}" y="${(y1 + y2) / 2 + ux * 16}" fill="#607082" font-size="11" text-anchor="middle">${n}</text>`);
  }
  for (const a of S.agents) {
    const [x, y] = POS[a.short], c = {active: '#1687eb', waiting: '#d69c3d', error: '#dc6874'}[a.state] || '#b7cde0';
    s.push(`<circle cx="${x}" cy="${y}" r="32" fill="#eaf4ff" stroke="${c}" stroke-width="2.5"/><text x="${x}" y="${y - 2}" fill="#18334d" font-size="15" font-weight="700" text-anchor="middle">${a.short}</text><text x="${x}" y="${y + 14}" fill="#607082" font-size="9" text-anchor="middle">${esc(a.name.split(' ')[0])}</text>`);
  }
  $('lanes').innerHTML = s.join('');
  const feed = [...act.activity.map(x => ({t: x.created_at, seq: x.seq, h: `<span class="badge">${short(x.agent_id)}</span>${x.counterpart ? (x.action === 'local_handoff' ? ' → ' : ' ← ') + '<span class="badge">' + short(x.counterpart) + '</span>' : ''} ${esc(x.summary)}`})),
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
  if (!$('zoneSelect').options.length) {
    $('zoneSelect').innerHTML = '<option value="" disabled selected>Choose your area</option>' + S.zones.map(z => `<option value="${esc(z.zone_id)}">${esc(z.name)}</option>`).join('');
    $('eduZone').innerHTML = S.zones.map(z => `<option value="${esc(z.zone_id)}">${esc(z.name)} (${esc(z.zone_id)})</option>`).join('');
    fillCitizenPipes();
    $('leakPipe').innerHTML = S.pipes.map(p => `<option>${p.asset_id}</option>`).join('');
    $('qualSensor').innerHTML = Object.values(S.quality).map(reading => `<option>${esc(reading.asset_id)}</option>`).join('');
  }
}
function fillCitizenPipes() {
  $('assetSelect').innerHTML = '<option value="">I don\'t know</option>' + (S?.pipes || [])
    .filter(p => p.zone_id === $('zoneSelect').value)
    .map(p => `<option value="${esc(p.asset_id)}">Water pipe ${esc(p.asset_id.split('-').at(-1))}</option>`).join('');
}
$('zoneSelect').addEventListener('change', fillCitizenPipes);
const reportStatusText = status => ({received:'Received', verifying:'Checking your report', verified:'Verified', not_confirmed:'Not yet confirmed', under_review:'Under review', rejected:'Unable to accept'})[status] || words(status);
const issues = [
  ['brand','Water is leaking near the road. When did you first notice it?'],
  ['pipe','Where did the pipe burst? Is water still flowing?'],
  ['gauge','When did the pressure drop? Which taps are affected?'],
  ['waves','When did the water stop? Are nearby buildings affected?'],
  ['flask','Describe the colour and when you noticed it.'],
  ['alert','Describe the change in taste or smell.'],
  ['log','What happened and when?']
];
const reportForm = $('reportForm');
const descriptionField = reportForm.elements.description;
$('issueTiles').innerHTML = Array.from($('reportCategory').options,(option,i) =>
  `<label><input type="radio" name="issueChoice" value="${i}" ${i===0?'checked':''}><span>${icon(issues[i][0])}${esc(option.text)}</span></label>`).join('');
function updateReportHints() {
  descriptionField.placeholder = issues[$('reportCategory').selectedIndex][1];
  $('lengthHint').textContent = descriptionField.value.length + ' / 500 characters';
}
$('issueTiles').onchange = event => {
  $('reportCategory').selectedIndex = Number(event.target.value);
  updateReportHints();
};
descriptionField.oninput = updateReportHints;
updateReportHints();

let publicSnapshot;
function chooseDistrict(id) {
  if ($('zoneSelect').value !== id) {
    $('zoneSelect').value = id;
    fillCitizenPipes();
  }
  showDistricts();
}
$('zoneSelect').addEventListener('change',showDistricts);
$('allAreas').onclick = () => chooseDistrict('');
$('tab-citizen').addEventListener('click',event => {
  const area = event.target.closest('[data-district]');
  if (area) chooseDistrict(area.dataset.district);
});
$('editReport').onclick = () => $('reviewReport').close();
reportForm.onsubmit = event => {
  event.preventDefault();
  const fields = [$('reportCategory'),$('zoneSelect'),$('assetSelect')];
  $('reviewBody').innerHTML = fields.map((field,i) =>
    `<p>${['Problem','Area','Water pipe'][i]}<strong>${esc(field.selectedOptions[0].text)}</strong></p>`).join('') +
    `<p>Details<strong>${esc(descriptionField.value.trim() || 'No additional details')}</strong></p>`;
  $('reviewReport').showModal();
};
$('sendReport').onclick = async () => {
  $('reviewReport').close();
  const data = Object.fromEntries(new FormData(reportForm)); delete data.issueChoice; if (!data.asset_id) delete data.asset_id;
  const submit = reportForm.querySelector('button[type="submit"]');
  submit.disabled = true;
  $('reportResult').textContent = 'Sending your report…';
  try { const r = await post('/api/citizen/reports', data);
    $('reportResult').innerHTML = `<div class="report-receipt"><strong>Thank you. Your report was received.</strong><span>Report number <b>${esc(r.report_id)}</b></span>${pill(reportStatusText(r.status), stateCls(r.status))}<small>Keep this number to check your report later.</small></div>`;
    $('trackId').value = r.report_id; reportForm.reset(); fillCitizenPipes(); updateReportHints(); showDistricts(); refresh();
    const follow = document.createElement('button');
    follow.type = 'button';
    follow.textContent = 'Track this report';
    follow.onclick = () => {
      $('trackId').value = r.report_id;
      $('trackBtn').click();
      $('trackId').scrollIntoView({block:'center'});
    };
    $('reportResult').append(follow);
  } catch (err) { $('reportResult').innerHTML = `<span class="bad">${esc(err.message)}</span>`; }
  finally { submit.disabled = false; }
};
$('trackBtn').onclick = async () => {
  if (!$('trackId').value.trim()) {
    $('trackResult').textContent = 'Enter a report ID to check its status.';
    $('trackId').focus();
    return;
  }
  try { const r = await api('/api/citizen/reports/' + encodeURIComponent($('trackId').value.trim()));
    $('trackResult').innerHTML = `<div class="report-receipt"><strong>${esc(words(r.category))} · ${esc(zoneName(r.zone_id))}</strong>${pill(reportStatusText(r.status), stateCls(r.status))}<span class="muted small">Updated ${displayTime(r.updated_at)}</span></div>`;
  } catch (err) { $('trackResult').innerHTML = `<span class="bad">${esc(err.message === 'unknown report' ? 'We could not find that report number. Please check it and try again.' : err.message)}</span>`; }
};
$('trackId').addEventListener('keydown', event => { if (event.key === 'Enter') $('trackBtn').click(); });
async function renderCitizen() {
  publicSnapshot = await api('/api/citizen/status');
  showDistricts();
}
function showDistricts() {
  if (!publicSnapshot) return;
  const st = publicSnapshot;
  const selectedArea = $('zoneSelect').value;
  $('allAreas').hidden = !selectedArea;
  const notices = st.notices.filter(n=>!selectedArea || !n.zone_id || n.zone_id===selectedArea);
  setPanel('districtMap',st.zones.map(z=>`<button class="districtPin" type="button" data-district="${esc(z.zone_id)}" aria-pressed="${z.zone_id===selectedArea}">${icon('map')}${esc(z.name)}</button>`).join(''));
  setPanel('publicStatus', `<div class="public-zone-list">${st.zones.map(z => `<article class="public-zone"><button type="button" class="districtPick" data-district="${esc(z.zone_id)}" aria-pressed="${z.zone_id===selectedArea}"><strong>${esc(z.name)}</strong>${pill(({normal:'Normal service', advisory:'Service advisory', interrupted:'Service interrupted', reduced:'Reduced service'})[z.service_state] || words(z.service_state), stateCls(z.service_state))}</button><p>Water quality ${pill(({unknown:'Awaiting readings', safe:'Safe', unsafe:'Quality advisory'})[z.quality_state] || words(z.quality_state), stateCls(z.quality_state))}</p>${z.service_state !== 'normal' ? `<small>Estimated restoration: ${z.restoration_eta ? displayTime(z.restoration_eta) : 'Awaiting an update'}</small>` : ''}</article>`).join('')}</div>`);
  setPanel('notices', notices.length ? notices.map(n => `<article class="public-notice"><strong>${esc(zoneName(n.zone_id))}</strong><p>${esc(friendlyDescription(n.message))}</p><small>${displayTime(n.created_at)}</small></article>`).join('') : '<div class="empty">No service interruptions have been announced.</div>');
}

let adminReports = [];
function renderAdminReportQueue() {
  const filter = $('reportFilter').value;
  const reports = adminReports.filter(r => !filter || r.status === filter);
  setPanel('reports', table(['Report number', 'Problem', 'Area', 'Status', 'Updated', 'Details'], reports.map(r => [
    esc(r.report_id), esc(words(r.category)), esc(zoneName(r.zone_id)), pill(reportStatusText(r.status), stateCls(r.status)), displayTime(r.updated_at), `<details><summary>View</summary><p>${esc(r.description || 'No description supplied.')}</p><p class="muted small">${esc(friendlyDescription(r.reason_code || 'Awaiting review'))}</p></details>`])));
}
$('reportFilter').addEventListener('change', renderAdminReportQueue);
async function renderAdmin() {
  adminReports = await api('/api/citizen/reports');
  const summary = [
    ['Open incidents', activeIncidents().length, 'alert'], ['Pending repairs', S.maintenance.filter(m => m.status !== 'completed').length, 'tools'],
    ['Reports received', adminReports.length, 'people'], ['Reports under review', adminReports.filter(r => ['received', 'verifying', 'under_review'].includes(r.status)).length, 'activity'],
  ];
  setPanel('adminSummary', summary.map(([label, value, name]) => `<article class="card admin-stat"><span class="action-symbol">${icon(name)}</span><div><strong>${value}</strong><span>${label}</span></div></article>`).join(''));
  renderAdminReportQueue();
}

/* ---------------- simulation ---------------- */
// Each pair follows the positive and negative fixtures in water_app/scenarios.py.
const scenarioGuides = {
  'SCN-water-emergency-01': [
    ['Leak readings (200 → 195 kPa, 18 → 19 L/s), 8 NTU and two normal samples', 'Crew repaired the leak, the road reopened and water quality recovered.', 'Review the restoration notice in Citizen Services.'],
    ['Leak (200 → 195 kPa, 18 → 19 L/s), 8 NTU alert, no route and 8 kW capacity', 'Dispatch held. The leak and quality advisory remain active.', 'Check routing and power availability. Keep the advisory until fresh samples confirm recovery.'],
  ],
  'SCN-water-road-01': [
    ['200 → 195 kPa, 18 → 19 L/s, approved closure', 'Repair completed and road reopened.', 'Verify the maintenance record in Incidents.'],
    ['200 → 195 kPa, 18 → 19 L/s, closure denied', 'Closure rejected. No route requested. Expired power data blocked redistribution.', 'Resolve the missing approval before scheduling work.'],
  ],
  'SCN-irrigation': [
    ['12 m³ requested, 8 m³ available', 'Demand exceeds available water.', 'Reduce the request to 8 m³ or wait.'],
    ['12 m³ requested with unsafe quality, then expired availability', 'Allocation held and stale data rejected.', 'Refresh quality and availability before reassessment.'],
  ],
  'SCN-building-fire': [
    ['200 m search radius', 'Hydrant assessment completed.', 'Review the returned hydrants in the technical log.'],
    ['Stale records, empty search area and −5 m radius', 'Stale and invalid requests rejected. Empty search returned no hydrants.', 'Refresh hydrant records and check the location and radius.'],
  ],
  'SCN-water-quality': [
    ['Turbidity of 8 NTU', 'Quality alert issued.', 'Monitor fresh readings and review citizen notices.'],
    ['pH 15 and a stale 8 NTU sample', 'No alert issued from invalid or stale data.', 'Collect a fresh valid sample.'],
  ],
  'SCN-drain-report': [
    ['REPORT-DEMO-01 from FIX-WATER-01', 'Report verified without inferring contamination.', 'Review the sensor match before further action.'],
    ['Unknown source and duplicate report', 'Invalid source and duplicate rejected.', 'Verify the source and check the original report.'],
  ],
  'SCN-pump-capacity': [
    ['12 kW requested, 15 kW available', 'Redistribution planned in simulation.', 'Review the W3 decision. No pump was operated.'],
    ['20 kW demand, then expired and unknown supply', 'Redistribution held for insufficient or uncertain capacity.', 'Obtain current capacity and reduce demand.'],
  ],
  'SCN-city-learning': [
    ['ZONE-DEMO-01 consumption with source reference', 'Education received the consumption summary.', 'Review the dataset in the technical log.'],
    ['Missing consumption source reference', 'Publication blocked because the source is missing.', 'Supply a valid source reference before publishing.'],
  ],
};

function runSummary(r) {
  const [input, outcome, next] = scenarioGuides[r.scenario_id][Number(r.variant === 'negative')];
  const failures = r.checks.filter(c => !c.passed);
  const actions = [...new Set(r.agent_activity.map(a => short(a.agent_id)))].sort();
  return `<h3>${r.scenario_id === 'SCN-water-emergency-01' ? 'Five-agent emergency' : esc(r.scenario_id)} · ${esc(words(r.variant))}</h3>
    <p><b>Inputs</b> · ${esc(input)}</p>
    <p><b>Outcome</b> · ${r.passed ? esc(outcome) : 'Expected outcome unconfirmed. ' + failures.map(c => esc(c.name)).join(' · ')}</p>
    <p><b>Next step</b> · ${r.passed ? esc(next) : 'Inspect the failed checks and agent decisions before repeating this run.'}</p>
    <p><b>Recorded agents</b> · ${esc(actions.join(' · ') || 'No activity recorded')}</p>`;
}

async function renderScenarios() {
  $('scenarios').dataset.mode = S.mode;
  if (S.mode !== 'mock') {
    $('scenarios').textContent = 'Built-in runs require Local Mock mode.';
    return;
  }
  const list = await api('/api/scenarios').catch(() => null);
  if (!list?.length) {
    $('scenarios').textContent = list ? 'No built-in scenarios available.' : 'Could not load scenarios. Select Refresh to retry.';
    return;
  }
  list.sort((a, b) => Number(b.scenario_id === 'SCN-water-emergency-01') - Number(a.scenario_id === 'SCN-water-emergency-01'));
  $('scenarios').innerHTML = list.map(s => `<div class="scn"><div class="sid">${s.scenario_id}</div><b>${s.scenario_id === 'SCN-water-emergency-01' ? 'Five-agent emergency · W1–W5' : esc(s.title)}</b>
    <div class="muted small">${s.rids.join(' · ')}</div><div class="acc">${esc(s.accept)}</div>
    <details class="small"><summary>Compare inputs</summary>
      ${scenarioGuides[s.scenario_id].map(([input], i) => `<p><b>${i ? 'Negative' : 'Positive'}</b> · ${esc(input)}</p>`).join('')}
    </details>
    <div class="row"><button data-scn="${s.scenario_id}" data-v="positive">Run positive</button><button class="neg" data-scn="${s.scenario_id}" data-v="negative">Run negative</button>
    ${s.last_positive ? (s.last_positive.passed ? '<span class="ok small">✓ Positive</span>' : '<span class="bad small">✗ Positive</span>') : ''}
    ${s.last_negative ? (s.last_negative.passed ? '<span class="ok small">✓ Negative</span>' : '<span class="bad small">✗ Negative</span>') : ''}</div></div>`).join('');
  $('scenarios').querySelectorAll('button').forEach(b => b.onclick = async () => {
    const result = $('runResult');
    result.textContent = 'Running ' + b.dataset.scn + '…';
    result.focus();
    $('scenarios').querySelectorAll('button').forEach(button => button.disabled = true);
    try { const r = await post(`/api/scenarios/${b.dataset.scn}/run?variant=${b.dataset.v}`);
      result.innerHTML = runSummary(r) + `<div class="row" style="margin-bottom:8px">Checks ${r.passed ? '<b class="ok">PASS</b>' : '<b class="bad">FAIL</b>'} <span class="pill warn">${esc(r.evidence)}</span> <span class="muted small">${r.messages.length} messages</span></div>` +
        `<details class="playback-checks" ${r.passed ? '' : 'open'}><summary>Scenario checks (${r.checks.length})</summary>` +
        r.checks.map(c => `<div class="check"><span class="${c.passed ? 'ok' : 'bad'}">${c.passed ? '✓' : '✗'}</span><span>${esc(c.name)}${c.detail ? ` <span class="muted">— ${esc(c.detail)}</span>` : ''}</span></div>`).join('') +
        `</details><details class="playback-checks"><summary>Recorded agent work</summary>${r.agent_activity.map(a => `<div class="check"><span class="badge">${esc(short(a.agent_id))}</span>${esc(a.summary)}</div>`).join('')}<div class="small"><b>Internal handoffs</b>${(r.agent_activity || []).filter(a => a.action === 'local_handoff').map(a => `<div class="check"><span class="badge">${esc(a.agent_id.split('.').pop())}</span><span>${esc(a.summary)} → ${esc((a.counterpart || '').split('.').pop())}</span></div>`).join('') || '<p class="muted">No handoffs recorded.</p>'}<b>Decisions and reasons</b>${(r.decisions || []).map(d => `<div class="check"><span class="badge">${esc(d.agent_id.split('.').pop())}</span><span><b>${esc(d.decision)}</b> — ${esc(d.reason)}</span></div>`).join('') || '<p class="muted">No decisions recorded.</p>'}<b>External partner messages</b>${r.messages.filter(m => m.relationship_id).map(m => `<div class="check"><span class="badge">${esc(m.relationship_id)} · ${m.direction === 'out' ? 'Water → partner' : 'Partner → Water'}</span><span>${esc(m.source_agent_id || '')}: ${esc(m.msg_key)} — ${esc(m.status || 'recorded')}</span></div>`).join('') || '<p class="muted">No partner messages recorded.</p>'}<b>Citizen notices from W5</b>${(r.service_notices || []).map(n => `<div class="check"><span class="badge">${esc(n.service_state)}</span><span>${esc(n.message)}</span></div>`).join('') || '<p class="muted">No citizen notices recorded.</p>'}</div></details>`;
    } catch (error) {
      $('runResult').textContent = 'Scenario could not be run. ' + error.message;
    } finally {
      $('scenarios').querySelectorAll('button').forEach(button => button.disabled = false);
      refresh(true);
    }
  });
}
document.querySelectorAll('[data-act]').forEach(b => b.onclick = async () => {
  b.disabled = true;
  $('manualOut').textContent = 'Submitting request…';
  const out = x => { $('manualOut').textContent = JSON.stringify(x, null, 2); refresh(); };
  const measurement = id => {
    const value = $(id).valueAsNumber;
    if (!Number.isFinite(value)) throw new Error('Enter a numeric value before submitting.');
    return value;
  };
  try {
    switch (b.dataset.act) {
      case 'leak': { const a = $('leakPipe').value; await post('/api/sensors/pressure-flow', {asset_id: a, pressure_kpa: 190, flow_lps: 19});
        return out(await post('/api/sensors/pressure-flow', {asset_id: a, pressure_kpa: 185, flow_lps: 20})); }
      case 'quality': return out(await post('/api/sensors/quality', {asset_id: $('qualSensor').value, values: {turbidity_ntu: measurement('turb')}}));
      case 'e1': return out(await post('/api/mock/e1/supply-status', {available_kw: measurement('kw')}));
      case 'pump': return out(await post('/api/w3/pump-capacity', {required_kw: measurement('reqkw')}));
      case 'hydrant': return out(await post('/api/mock/c3/hydrant-assess', {lat: 31.53, lon: 35.10, radius_m: measurement('radius')}));
      case 'irrigation': return out(await post('/api/mock/a4/irrigation-assess', {zone_id: 'ZONE-DEMO-01', required_m3: measurement('m3')}));
      case 'review': return out(await post('/api/mock/b2/report-review', {report_id: 'REPORT-UI-' + Date.now() % 10000, zone_id: 'ZONE-DEMO-01', source_ref: $('srcRef').value}));
      case 'edu': return out(await post('/api/w3/consumption-summary', {zone_id: $('eduZone').value}));
    }
  } catch (err) {
    $('manualOut').textContent = 'Request failed. ' + (Array.isArray(err.body?.detail)
      ? err.body.detail.map(item => item.msg).join(' ') : err.message);
  } finally {
    b.disabled = false;
  }
});

/* ---------------- log ---------------- */
$('log').addEventListener('keydown', event => {
  if (event.target.matches('tr.click') && ['Enter', ' '].includes(event.key)) {
    event.preventDefault();
    event.target.click();
  }
});
$('logFilter').onchange = () => refresh(true);
async function renderLog() {
  const ch = $('logFilter').value;
  const msgs = await api('/api/messages?limit=300' + (ch ? '&channel=' + ch : ''));
  if (!msgs.length) {
    $('log').innerHTML = empty(ch ? 'No messages on this channel. Try another filter.' : 'No messages recorded yet.');
    return;
  }
  $('log').innerHTML = table(['#', 'Time', 'Dir', 'Channel', 'R ID', 'Key / action', 'Type', 'Status', 'From', 'To', 'Origin', 'Valid'], msgs.map(m => [
    m.seq, fmtT(m.created_at), `<span class="tag ${m.direction.startsWith('in') ? 'in' : 'out'}">${m.direction}</span>`, m.channel, m.relationship_id || '',
    `<code>${esc(m.msg_key || '')}</code>`, m.message_type, m.status || '', `<span class="small">${esc(m.source_agent_id)}</span>`, m.target,
    m.origin === 'local-mock' ? '<span class="mock">mock</span>' : esc(m.origin), m.accepted ? '<span class="ok">✓</span>' : `<span class="bad" title="${esc((m.errors || []).join('; '))}">✗ ${esc((m.errors || [])[0] || '').slice(0, 40)}</span>`]),
    i => `class="click" tabindex="0" aria-expanded="false" data-i="${i}"`);
  $('log').querySelectorAll('tr.click').forEach(tr => tr.onclick = () => {
    const m = msgs[+tr.dataset.i]; const nx = tr.nextElementSibling;
    const expanded = nx?.classList.contains('jsonrow');
    tr.setAttribute('aria-expanded', String(!expanded));
    if (expanded) return nx.remove();
    tr.insertAdjacentHTML('afterend', `<tr class="jsonrow"><td colspan="12"><pre class="json small">${esc(JSON.stringify(m.envelope, null, 2))}</pre></td></tr>`);
  });
}

/* ---------------- refresh ---------------- */
function renderStateView() {
  if (activeTab === 'dashboard') renderDashboard();
  if (activeTab === 'admin') {
    renderMaintenance('adminMaintenance');
    setPanel('adminIncidents', incidentTable(activeIncidents(), true));
  }
  if (activeTab === 'map') renderMap();
  if (activeTab === 'monitoring') renderMonitoring();
  if (activeTab === 'incidents') {
    setPanel('incidentRegister', incidentTable(S.incidents, true));
    renderMaintenance('incidentMaintenance');
  }
}

let feedbackTimer;
function showFeedback(message, tone, source = '') {
  window.clearTimeout(feedbackTimer);
  const feedback = $('loadState');
  feedback.textContent = message;
  feedback.dataset.tone = tone;
  feedback.dataset.source = source;
  feedback.hidden = !message;
}

function reportSuccess(message) {
  showFeedback(message, 'success');
  feedbackTimer = window.setTimeout(() => showFeedback('', ''), 3000);
}

function renderHeader() {
  const time = $('simTime');
  if (S.time) {
    time.textContent = 'Updated ' + fmtT(S.time);
    time.dateTime = S.time;
    time.title = 'Snapshot time (simulation): ' + S.time;
  }
  $('netStatus').className = 'pill status-dot ' + stateCls(S.network_status);
  $('netStatus').textContent = networkLabel(S.network_status);
  $('netStatus').title = 'Network status: ' + networkLabel(S.network_status);
  $('modeBadge').textContent = ({mock: 'Local simulation', hub: 'Live connection'})[S.mode] || 'Mode unavailable';
  $('modeBadge').className = 'pill ' + (S.mode === 'mock' ? 'warn' : S.mode === 'hub' ? 'info' : 'mute');
  $('modeBadge').title = S.mode === 'mock' ? 'Partner responses use local mocks' : 'Integration mode: ' + words(S.mode);
  const live = S.mode !== 'mock';
  if ($('modeBadge').dataset.mode !== S.mode) {
    $('modeBadge').dataset.mode = S.mode;
    $('resetBtn').disabled = live;
    document.querySelectorAll('[data-act]').forEach(button => {
      button.disabled = live && ['e1', 'hydrant', 'irrigation', 'review'].includes(button.dataset.act);
    });
    document.dispatchEvent(new Event('modechange'));
  }
  $('simulationMode').textContent = S.mode === 'mock'
    ? 'Partner responses use local mocks that follow the V3.0 contracts. Joint partner testing is pending.'
    : 'Live Hub · Playback, reset and mock controls are disabled. Other manual actions can send real partner messages.';
}

const detailRenderers = {
  dashboard: renderOverviewExtras, agents: renderAgents, integrations: renderIntegrations,
  admin: renderAdmin, citizen: renderCitizen, log: renderLog,
};
let pendingRefresh;
let queuedRefresh = false;
function refresh(force = false) {
  if (pendingRefresh) {
    queuedRefresh ||= force;
    return pendingRefresh;
  }
  pendingRefresh = (async () => {
    let requested = force;
    let ok;
    do {
      queuedRefresh = false;
      try {
        S = await api('/api/state');
        renderHeader();
        fillSelects();
        renderStateView();
        if (activeTab !== 'citizen') await Promise.all([renderOperations(), renderRecovery()]);
        else $('operations').hidden = true;
        if (activeTab === 'simulation' && (requested || $('scenarios').dataset.mode !== S.mode)) await renderScenarios();
        else await detailRenderers[activeTab]?.();
        if ($('loadState').dataset.tone === 'error' && $('loadState').dataset.source === 'refresh') showFeedback('', '');
        ok = true;
      } catch {
        if (!S) {
          for (const id of ['kpis', 'performance', 'qualityOverview', 'incidents', 'distributionOverview', 'integrationSummary', 'recentActivity']) {
            setPanel(id, empty('Data unavailable.'));
          }
        }
        showFeedback(S ? 'Some data could not be refreshed. Try Refresh again.' : 'The water service is unavailable. Try Refresh again.', 'error', 'refresh');
        ok = false;
      }
      requested = queuedRefresh;
    } while (requested);
    return ok;
  })().finally(() => { pendingRefresh = null; });
  return pendingRefresh;
}

$('refreshBtn').onclick = async () => {
  $('refreshBtn').disabled = true;
  try {
    if (await refresh(true)) reportSuccess('Data refreshed.');
  } finally {
    $('refreshBtn').disabled = false;
  }
};
$('resetBtn').onclick = async () => {
  $('resetBtn').disabled = true;
  try {
    await post('/api/simulation/reset');
    selected = null;
    qualityZone = undefined;
    await refresh(true);
    reportSuccess('Simulation data reset.');
  } catch (error) {
    showFeedback('Simulation data could not be reset. ' + error.message, 'error');
  } finally {
    $('resetBtn').disabled = false;
  }
};
navigate(location.hash.slice(1), {writeHistory: false});
setInterval(() => { if (!document.hidden && activeTab !== 'log') refresh(); }, 2500);
$('citySummary').addEventListener('click', event => {
  if (event.target.closest('[data-go]')) navigate('map', {focus:true});
});
