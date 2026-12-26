// Admin console. Views are functions returning HTML; every interpolated value goes through esc().
const $ = (s, r = document) => r.querySelector(s), $$ = (s, r = document) => [...r.querySelectorAll(s)];
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
const inr = v => v == null ? '–' : '₹' + (v === 0 ? '0' : Math.abs(v) >= 100 ? v.toLocaleString('en-IN', {maximumFractionDigits: 0}) : Math.abs(v) >= 1 ? v.toFixed(2) : v.toPrecision(2).includes('e') ? v.toFixed(6) : v.toPrecision(2));
const num = v => v == null ? '–' : Number(v).toLocaleString('en-IN');
const ms = v => v == null ? '–' : v >= 1000 ? (v / 1000).toFixed(2) + ' s' : Math.round(v) + ' ms';
const pct = v => v == null ? '–' : (v * 100).toFixed(v > 0 && v < .1 ? 1 : 0) + '%';
const when = t => new Date(t).toLocaleString('en-IN', {day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit', second: '2-digit'});
let me = null, timer = null;

async function api(path, method = 'GET', body) {
  const r = await fetch('/admin/api' + path, {method, headers: body ? {'Content-Type': 'application/json'} : {}, body: body ? JSON.stringify(body) : undefined});
  const d = await r.json().catch(() => ({}));
  if (r.status === 401 && path !== '/login') { me = null; login(); throw new Error('Your session ended. Sign in again.'); }
  if (!r.ok) throw new Error(Array.isArray(d.detail) ? d.detail.map(e => `${e.loc.slice(1).join('.')}: ${e.msg}`).join('; ') : d.detail || `Request failed (${r.status})`);
  return d;
}
const toast = t => { $('#toast').textContent = t; clearTimeout(toast.t); toast.t = setTimeout(() => $('#toast').textContent = '', 3500); };
const table = (heads, rows, empty = 'Nothing here yet.') => rows.length
  ? `<div class="wrap"><table><thead><tr>${heads.map(h => h[0] === '#' ? `<th class="num">${esc(h.slice(1))}</th>` : `<th>${esc(h)}</th>`).join('')}</tr></thead><tbody>${rows.join('')}</tbody></table></div>`
  : `<div class="empty">${esc(empty)}</div>`;
const td = (v, n) => `<td${n ? ' class="num"' : ''}>${v}</td>`;
const canEdit = () => me.role === 'admin';
const btn = (id, label, cls = '', attrs = '') => canEdit() ? `<button class="${cls}" data-act="${id}" ${attrs}>${esc(label)}</button>` : '';
const statusPill = (s, code) => `<span class="pill ${s === 200 ? 'good' : s >= 500 ? 'bad' : 'warn'}">${s}${code ? ' ' + esc(code) : ''}</span>`;
const state = s => `<span class="pill ${s === 'closed' ? 'good' : s === 'open' ? 'bad' : 'warn'}">${{closed: 'Closed', open: 'Open', half_open: 'Half-open'}[s]}</span>`;

// ---------- dialog ----------
function dialog(html, onSubmit) {
  const d = $('#dlg');
  d.innerHTML = `<form method="dialog">${html}<p class="err" id="dlg-err"></p><div class="row">${onSubmit ? '<button class="main" value="ok">Save</button>' : ''}<button type="button" id="dlg-x">Close</button></div></form>`;
  $('#dlg-x').onclick = () => d.close();
  $('form', d).onsubmit = async e => {
    e.preventDefault();
    if (!onSubmit) return d.close();
    const b = $('button.main', d); b.disabled = true;
    try { await onSubmit(new FormData(e.target)); if (d.dataset.keep) delete d.dataset.keep; else d.close(); } catch (x) { const el = $('#dlg-err'); if (el) el.textContent = x.message; }
    b.disabled = false;
  };
  if (!d.open) d.showModal();
}
const field = (label, name, value = '', attrs = '', wide) => `<label class="${wide ? 'wide' : ''}">${esc(label)}<input name="${name}" value="${esc(value)}" ${attrs}></label>`;
const area = (label, name, value = '', attrs = '') => `<label class="wide">${esc(label)}<textarea class="mono" name="${name}" ${attrs}>${esc(value)}</textarea></label>`;
const pick = (label, name, opts, sel) => `<label>${esc(label)}<select name="${name}">${opts.map(o => { const [v, t] = Array.isArray(o) ? o : [o, o]; return `<option value="${esc(v)}" ${v === (sel ?? '') ? 'selected' : ''}>${esc(t)}</option>`; }).join('')}</select></label>`;
const showKey = (key, team) => { dialog(`<h1>API key for ${esc(team)}</h1><p>Copy it now. Only a hash is stored, so it cannot be shown again.</p><pre>${esc(key)}</pre>`); };

// ---------- charts ----------
function lineChart(el, series, rows, fmt, floor = 1e-9) {
  const draw = () => {
    const W = el.clientWidth, H = 200, L = 52, R = 10, T = 12, B = 24;
    if (!W) return;
    const xs = rows.map(r => +new Date(r.t)), x0 = Math.min(...xs), x1 = Math.max(...xs), max = Math.max(...rows.flatMap(r => series.map(s => r[s.k] || 0)), floor) * 1.1;
    const x = t => x1 === x0 ? (L + W - R) / 2 : L + (t - x0) / (x1 - x0) * (W - L - R), y = v => H - B - v / max * (H - T - B);
    const long = x1 - x0 > 864e5 * 1.5, lab = t => new Date(t).toLocaleString('en-IN', long ? {day: 'numeric', month: 'short'} : {hour: '2-digit', minute: '2-digit'});
    const ticks = [0, .5, 1].map(f => f * max / 1.1), nx = Math.min(5, rows.length);
    el.innerHTML = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(series.map(s => s.name).join(' and '))} over time">
      ${ticks.map(v => `<line x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}" stroke="var(--line)"/><text x="${L - 8}" y="${y(v) + 4}" text-anchor="end">${esc(fmt(v))}</text>`).join('')}
      ${Array.from({length: nx}, (_, i) => xs[Math.round(i * (rows.length - 1) / Math.max(nx - 1, 1))]).map((t, i) => `<text x="${x(t)}" y="${H - 6}" text-anchor="${nx === 1 ? 'middle' : i === 0 ? 'start' : i === nx - 1 ? 'end' : 'middle'}">${esc(lab(t))}</text>`).join('')}
      ${series.map(s => { const p = rows.filter(r => r[s.k] != null).map(r => [x(+new Date(r.t)), y(r[s.k])]); return `<polyline fill="none" stroke="${s.c}" stroke-width="2" stroke-linejoin="round" points="${p.join(' ')}"/>` + (p.length < 40 ? p.map(q => `<circle cx="${q[0]}" cy="${q[1]}" r="${p.length < 3 ? 4 : 2.5}" fill="${s.c}"/>`).join('') : ''); }).join('')}
      <line id="cross" y1="${T}" y2="${H - B}" stroke="var(--dim)" visibility="hidden"/></svg><div class="tip" hidden></div>`;
    const tip = $('.tip', el), cross = $('#cross', el);
    el.onpointermove = e => {
      const px = e.clientX - el.getBoundingClientRect().left;
      const i = xs.reduce((b, t, j) => Math.abs(x(t) - px) < Math.abs(x(xs[b]) - px) ? j : b, 0), cx = x(xs[i]);
      cross.setAttribute('x1', cx); cross.setAttribute('x2', cx); cross.setAttribute('visibility', 'visible');
      tip.hidden = false; tip.innerHTML = `${esc(when(xs[i]))}<br>` + series.map(s => `${esc(s.name)} ${esc(fmt(rows[i][s.k]))}`).join('<br>') + `<br>${rows[i].requests} requests`;
      tip.style.left = Math.max(0, Math.min(cx + 10, W - tip.offsetWidth - 4)) + 'px'; tip.style.top = '8px';
    };
    el.onpointerleave = () => { tip.hidden = true; cross.setAttribute('visibility', 'hidden'); };
  };
  new ResizeObserver(draw).observe(el);
}
const legend = s => s.map(x => `<span class="key"><i style="background:${x.c}"></i>${esc(x.name)}</span>`).join('');
const spendBar = (v, max) => `<div class="bar"><i style="width:${max ? Math.max(v / max * 100, v > 0 ? 2 : 0) : 0}%"></i></div>`;

// ---------- views ----------
const views = {};
views.overview = async (q) => {
  const h = +(q.get('hours') || 24), d = await api(`/overview?hours=${h}&team=${encodeURIComponent(q.get('team') || '')}`), t = d.totals;
  const max = Math.max(...d.teams.map(x => x.cost_inr), 0), open = d.breakers.filter(b => b.state !== 'closed');
  const lat = [{k: 'p50_ms', name: 'p50', c: 'var(--s1)'}, {k: 'p95_ms', name: 'p95', c: 'var(--s2)'}];
  return {
    title: 'Overview', live: 10000,
    tools: `<select id="hours" aria-label="Time range">${[[1, 'Last hour'], [6, 'Last 6 hours'], [24, 'Last 24 hours'], [168, 'Last 7 days'], [720, 'Last 30 days']].map(([v, l]) => `<option value="${v}" ${v === h ? 'selected' : ''}>${l}</option>`).join('')}</select>${q.get('team') ? `<span class="pill">Team: ${esc(q.get('team'))}</span><a href="#overview?hours=${h}">Show all teams</a>` : ''}`,
    html: `${open.length ? `<p class="bad">Circuit breaker active: ${open.map(b => `${esc(b.model)} (${b.state === 'open' ? `open, probes in ${b.reopens_in_s}s` : 'half-open'})`).join(', ')}. Traffic is falling back.</p>` : ''}
      <div class="kpis"><div><b>${num(t.requests)}</b><span>Requests</span></div><div><b>${inr(t.cost_inr)}</b><span>Spend</span></div><div><b>${ms(t.p50_ms)}</b><span>Latency p50</span></div><div><b>${ms(t.p95_ms)}</b><span>Latency p95</span></div>
      <div><b>${pct(t.error_rate)}</b><span>Error rate (5xx)</span></div><div><b>${pct(t.cache_hit_rate)}</b><span>Cache hit rate, ${inr(t.saved_inr)} saved</span></div><div><b>${pct(t.fallback_rate)}</b><span>Served by fallback</span></div><div><b>${ms(t.overhead_p95_ms)}</b><span>Gateway overhead p95</span></div></div>
      ${d.series.length ? `<div class="two"><section><h2>Latency</h2>${legend(lat)}<div class="chart" id="c-lat"></div></section><section><h2>Error rate</h2><span class="key">Share of requests answered with a 5xx</span><div class="chart" id="c-err"></div></section></div>` : ''}
      <h2>Teams</h2>${table(['Team', '#Spend', '', '#Tokens', '#Requests', '#p50', '#p95', '#Errors', '#Limited (429)', '#Cache hits'], d.teams.map(x => `<tr>${td(`<a href="#overview?hours=${h}&team=${encodeURIComponent(x.team)}">${esc(x.team)}</a>`)}${td(inr(x.cost_inr), 1)}${td(spendBar(x.cost_inr, max))}${td(num(x.tokens), 1)}${td(num(x.requests), 1)}${td(ms(x.p50_ms), 1)}${td(ms(x.p95_ms), 1)}${td(pct(x.error_rate), 1)}${td(pct(x.limited_rate), 1)}${td(x.cache_lookups ? pct(x.cache_hits / x.cache_lookups) : '–', 1)}</tr>`), 'No requests in this period. Send one from the playground.')}
      <h2>Models</h2>${table(['Model', '#Requests', '#First token p50', '#p50', '#p95', '#Errors', '#Spend'], d.models.map(x => `<tr>${td(`<span class="mono">${esc(x.model)}</span>`)}${td(num(x.requests), 1)}${td(ms(x.ttft_p50_ms), 1)}${td(ms(x.p50_ms), 1)}${td(ms(x.p95_ms), 1)}${td(pct(x.error_rate), 1)}${td(inr(x.cost_inr), 1)}</tr>`))}`,
    after() {
      $('#hours').onchange = e => location.hash = `overview?hours=${e.target.value}${q.get('team') ? '&team=' + encodeURIComponent(q.get('team')) : ''}`;
      if (d.series.length) { lineChart($('#c-lat'), lat, d.series, ms); lineChart($('#c-err'), [{k: 'error_rate', name: 'Errors', c: 'var(--s1)'}], d.series, pct, .05); }
    },
  };
};

const flags = t => [t.cache === 'hit' && 'cache hit', t.fallback && 'fallback', t.chaos && 'chaos', t.schema_repaired && 'schema repaired', Object.keys(t.pii || {}).length && 'redacted', t.kind === 'guardrail' && 'guardrail', t.ab_variant && 'variant ' + t.ab_variant, t.stream && 'stream'].filter(Boolean).map(f => `<span class="pill">${esc(f)}</span>`).join(' ');
views.traces = async q => {
  const teams = await api('/teams'), rows = await api('/traces?' + q), sel = (id, label, opts) => `<select id="f-${id}" aria-label="${label}"><option value="">${label}</option>${opts.map(([v, l]) => `<option value="${esc(v)}" ${q.get(id) === v ? 'selected' : ''}>${esc(l)}</option>`).join('')}</select>`;
  return {
    title: 'Traces', live: q.get('before') ? 0 : 5000,
    tools: sel('team', 'All teams', teams.map(t => [t.name, t.name])) + sel('status', 'Any status', [['ok', 'Succeeded'], ['rejected', 'Rejected (4xx)'], ['error', 'Failed (5xx)']]) + sel('flag', 'Any event', [['fallback', 'Fallback'], ['cache', 'Cache hit'], ['pii', 'PII redacted'], ['repaired', 'Schema repaired'], ['chaos', 'Chaos test']]) + (q.get('session') ? `<span class="pill">Session ${esc(q.get('session').slice(0, 20))}…</span><a href="#traces">Clear</a>` : ''),
    html: table(['Time', 'Team', 'Route', 'Model', 'Status', '#Tokens', '#Cost', '#Latency', 'Events'], rows.map(t => `<tr class="click" data-trace="${t.id}">${td(`<button class="link">${esc(when(t.ts))}</button>`)}${td(esc(t.team))}${td(esc(t.route || '–'))}${td(`<span class="mono">${esc(t.model || '–')}</span>`)}${td(statusPill(t.status, t.error_code))}${td(num(t.total_tokens), 1)}${td(inr(t.cost_inr), 1)}${td(ms(t.latency_ms), 1)}${td(flags(t))}</tr>`), 'No matching traces.') + (rows.length === 50 ? `<p><button id="older">Older</button></p>` : ''),
    after() {
      for (const id of ['team', 'status', 'flag']) $('#f-' + id).onchange = e => { e.target.value ? q.set(id, e.target.value) : q.delete(id); q.delete('before'); location.hash = 'traces?' + q; };
      $$('[data-trace]').forEach(r => r.onclick = () => openTrace(r.dataset.trace));
      if ($('#older')) $('#older').onclick = () => { q.set('before', rows.at(-1).ts); location.hash = 'traces?' + q; };
    },
  };
};
async function openTrace(id) {
  let t; try { t = await api('/traces/' + id); } catch (e) { return toast(e.message); }
  const out = {ok: ['ok', 'Answered'], circuit_open: ['skip', 'Skipped, circuit open'], outage: ['no', 'Outage'], rate_limit: ['no', 'Rate limited'], config: ['no', 'Misconfigured'], rejected: ['no', 'Rejected request'], cancelled: ['no', 'Cancelled']};
  const msgs = (t.request?.messages || []).map(m => `<b>${esc(m.role)}</b><pre>${esc(typeof m.content === 'string' ? m.content : JSON.stringify(m.content ?? m.tool_calls, null, 1))}</pre>`).join('');
  dialog(`<h1>Trace ${esc(t.id.slice(0, 8))}</h1><div class="row">${statusPill(t.status, t.error_code)}${flags(t)}</div>
    <div class="kpis" style="margin-top:12px"><div><b>${ms(t.latency_ms)}</b><span>Total</span></div><div><b>${ms(t.ttft_ms)}</b><span>First token</span></div><div><b>${ms(t.overhead_ms)}</b><span>Gateway overhead</span></div><div><b>${inr(t.cost_inr)}</b><span>${num(t.prompt_tokens)} in, ${num(t.completion_tokens)} out${t.usage_estimated ? ' (estimated)' : ''}</span></div></div>
    <p style="margin-top:12px"><small>${esc(when(t.ts))}. Team ${esc(t.team)}. Asked for <code>${esc(t.requested_model)}</code>, route <code>${esc(t.route || '–')}</code>${t.policy ? `, policy ${esc(t.policy)}` : ''}. Cache ${esc(t.cache)}${t.cache_similarity != null ? ` (closest ${t.cache_similarity.toFixed(3)})` : ''}.${t.prompt_name ? ` Prompt ${esc(t.prompt_name)} v${t.prompt_version}.` : ''}${Object.keys(t.pii).length ? ` Redacted ${esc(Object.entries(t.pii).map(([k, v]) => `${v} ${k}`).join(', '))}.` : ''}${t.session_id ? ` <a href="#traces?session=${encodeURIComponent(t.session_id)}">Whole session</a>` : ''}</small></p>
    ${t.attempts.length ? `<h2>Provider attempts</h2><ul class="steps">${t.attempts.map(a => `<li class="${(out[a.outcome] || ['no'])[0]}"><span class="mono">${esc(a.model)}</span> ${esc((out[a.outcome] || [0, a.outcome])[1])}${a.status ? ` (${a.status})` : ''}, ${ms(a.ms)}${a.error ? `<br><small class="dim">${esc(a.error)}</small>` : ''}</li>`).join('')}</ul>` : ''}
    <h2>Request, as the provider saw it</h2>${msgs || '<p class="dim">Rejected before parsing.</p>'}<h2>Response</h2><pre>${esc(t.response || '(none)')}</pre>`);
  $$('#dlg a').forEach(a => a.onclick = () => $('#dlg').close());
}

const teamForm = (t, routes) => `<div class="form">${t ? '' : field('Name', 'name', '', 'required maxlength="80"')}
  ${field('Requests per minute, per key', 'rpm', t?.rpm ?? 60, 'type="number" min="0" required')}${field('Budget in ₹ (empty = unlimited)', 'budget_inr', t ? t.budget_inr ?? '' : 500, 'type="number" min="0" step="any"')}
  ${field('Budget in tokens (empty = unlimited)', 'budget_tokens', t?.budget_tokens ?? '', 'type="number" min="0"')}${pick('Budget period', 'budget_period', [['monthly', 'Monthly'], ['daily', 'Daily']], t?.budget_period || 'monthly')}
  ${pick('Default route', 'default_route', routes, t?.default_route || 'auto')}${pick('Semantic cache', 'cache_enabled', [['true', 'On'], ['false', 'Off']], String(t?.cache_enabled ?? true))}
  ${field('Cache similarity threshold', 'cache_threshold', t?.cache_threshold ?? .88, 'type="number" min="0.5" max="1" step="0.01" required')}${field('Cache lifetime (seconds)', 'cache_ttl_s', t?.cache_ttl_s ?? 3600, 'type="number" min="1" required')}
  ${field('Blocked topics, comma separated', 'blocked_topics', (t?.blocked_topics || []).join(', '), '', 1)}${t ? pick('Status', 'disabled', [['false', 'Active'], ['true', 'Disabled']], String(t.disabled)) : ''}</div>`;
const teamBody = f => { const o = Object.fromEntries(f), n = v => v === '' ? null : +v; return {...o, rpm: +o.rpm, budget_inr: n(o.budget_inr), budget_tokens: n(o.budget_tokens), cache_enabled: o.cache_enabled === 'true', cache_threshold: +o.cache_threshold, cache_ttl_s: +o.cache_ttl_s, blocked_topics: o.blocked_topics.split(',').map(s => s.trim()).filter(Boolean), ...(o.disabled ? {disabled: o.disabled === 'true'} : {})}; };
views.teams = async q => {
  const all = await api('/teams'), routing = await api('/routing'), hooks = q.get('eval') === '1', teams = all.filter(t => hooks || t.source !== 'eval-hook'), hidden = all.length - teams.length;
  const names = t => [...new Set(routing.routes.filter(r => !r.team_id || r.team_id === t?.id).map(r => r.name))];
  const budget = t => { const parts = []; if (t.budget_inr != null) parts.push([t.spent_inr / (t.budget_inr || 1e-9), `${inr(t.spent_inr)} of ${inr(t.budget_inr)}`]); if (t.budget_tokens != null) parts.push([t.spent_tokens / (t.budget_tokens || 1e-9), `${num(t.spent_tokens)} of ${num(t.budget_tokens)} tokens`]); return parts.length ? parts.map(([r, l]) => `${esc(l)}<div class="bar ${r >= 1 ? 'over' : ''}"><i style="width:${Math.min(100, r * 100)}%"></i></div>`).join('') + `<small class="dim">${t.budget_period}</small>` : `${inr(t.spent_inr)}, no limit`; };
  return {
    title: 'Teams', tools: btn('new', 'New team', 'main'),
    html: table(['Team', 'Budget used', '#Req/min', 'Default route', 'Cache', 'Blocked topics', 'Keys', ''], teams.map(t => `<tr>${td(`<b>${esc(t.name)}</b>${t.disabled ? '<br><span class="pill bad">Disabled</span>' : ''}`)}${td(budget(t))}${td(num(t.rpm), 1)}${td(esc(t.default_route))}${td(t.cache_enabled ? `≥ ${t.cache_threshold}, ${t.cache_ttl_s}s` : 'Off')}${td(esc(t.blocked_topics.join(', ')) || '–')}
      ${td(t.keys.map(k => `<div><code>${esc(k.prefix)}…</code> ${esc(k.name)}${k.rpm ? ` ${k.rpm}/min` : ''} ${k.name === 'service' ? '' : btn('revoke', 'Revoke', 'link', `data-id="${k.id}"`)}</div>`).join('') + btn('key', 'Add key', 'link', `data-id="${t.id}"`))}${td(btn('edit', 'Edit', '', `data-id="${t.id}"`) + ' ' + btn('flush', 'Clear cache', '', `data-id="${t.id}"`))}</tr>`)) + (hidden || hooks ? `<p><a href="#teams${hooks ? '' : '?eval=1'}">${hooks ? 'Hide' : `Show ${hidden}`} teams made by the test hook</a></p>` : ''),
    acts: {
      new: () => dialog(`<h1>New team</h1>${teamForm(null, names())}`, async f => { const b = teamBody(f), r = await api('/teams', 'POST', b); $('#dlg').dataset.keep = 1; showKey(r.api_key, b.name); render(); }),
      edit: id => { const t = all.find(t => t.id === id); dialog(`<h1>${esc(t.name)}</h1>${teamForm(t, names(t))}`, async f => { await api('/teams/' + id, 'PATCH', teamBody(f)); toast('Saved. Live on every gateway now.'); render(); }); },
      key: id => { const t = all.find(t => t.id === id); dialog(`<h1>New key for ${esc(t.name)}</h1><div class="form">${field('Key name', 'name', '', 'required')}${field('Requests per minute (empty = team default)', 'rpm', '', 'type="number" min="0"')}</div>`, async f => { const r = await api(`/teams/${id}/keys`, 'POST', {name: f.get('name'), rpm: f.get('rpm') ? +f.get('rpm') : null}); $('#dlg').dataset.keep = 1; showKey(r.api_key, t.name); render(); }); },
      revoke: id => dialog('<h1>Revoke this key?</h1><p>Requests using it start failing immediately. This cannot be undone.</p>', async () => { await api('/keys/' + id, 'DELETE'); toast('Key revoked.'); render(); }),
      flush: async id => { const r = await api(`/teams/${id}/cache/flush`, 'POST'); toast(`Removed ${r.deleted} cached answers.`); },
    },
  };
};

const POL = [['cheapest', 'Cheapest'], ['fastest', 'Fastest'], ['quality', 'Best quality']];
views.routing = async () => {
  const d = await api('/routing'), br = Object.fromEntries(d.breakers.map(b => [b.model, b])), on = new Set(d.providers.filter(p => p.configured && p.enabled).map(p => p.name)), ids = d.models.map(m => m.id);
  const routeForm = r => `<div class="form">${field('Name (used as "model" in requests)', 'name', r?.name || '', `required ${r ? 'readonly' : ''}`)}${pick('Policy', 'policy', POL, r?.policy || 'cheapest')}
    ${field('Models, comma separated (empty = all)', 'candidates', (r?.candidates || []).join(', '), '', 1)}
    ${pick('A/B: model A', 'a', [['', 'No A/B test'], ...ids], r?.ab?.variants[0].model)}${pick('A/B: model B', 'b', [['', '–'], ...ids], r?.ab?.variants[1].model)}${field('Traffic to B (%)', 'split', r?.ab ? Math.round(r.ab.variants[1].weight / (r.ab.variants[0].weight + r.ab.variants[1].weight) * 100) : 50, 'type="number" min="1" max="99"')}
    ${pick('Shadow model', 'shadow', [['', 'No shadow traffic'], ...ids], r?.shadow?.model)}${field('Shadow sample (%)', 'rate', r?.shadow ? r.shadow.sample_rate * 100 : 10, 'type="number" min="1" max="100"')}</div>`;
  const save = team_id => async f => {
    const o = Object.fromEntries(f), s = +o.split;
    if (o.a && !o.b) throw new Error('Pick model B for the A/B test.');
    await api('/routes', 'PUT', {team_id, name: o.name, policy: o.policy, candidates: o.candidates.split(',').map(x => x.trim()).filter(Boolean), ab: o.a ? {variants: [{name: 'A', model: o.a, weight: 100 - s}, {name: 'B', model: o.b, weight: s}]} : null, shadow: o.shadow ? {model: o.shadow, sample_rate: +o.rate / 100} : null});
    toast('Route is live.'); render();
  };
  return {
    title: 'Routing', live: 5000, tools: btn('new', 'New route', 'main'),
    html: `<h2>Routes</h2><p class="dim">Teams pick a route by sending its name as <code>model</code>. Unknown model names use the team's default route.</p>
      ${table(['Route', 'Scope', 'Policy', 'Models', 'A/B test', 'Shadow', ''], d.routes.map(r => `<tr>${td(`<b>${esc(r.name)}</b>`)}${td(esc(r.team || 'All teams'))}${td(POL.find(p => p[0] === r.policy)[1])}${td(r.candidates.map(esc).join('<br>') || 'All')}${td(r.ab ? r.ab.variants.map(v => `${esc(v.name)}: ${esc(v.model)} (${v.weight}%)`).join('<br>') : '–')}${td(r.shadow ? `${esc(r.shadow.model)}, ${Math.round(r.shadow.sample_rate * 100)}%` : '–')}${td(btn('edit', 'Edit', '', `data-id="${r.id}"`) + (r.name === 'auto' && !r.team_id ? '' : ' ' + btn('del', 'Delete', '', `data-id="${r.id}"`)))}</tr>`))}
      <h2>Models and circuit breakers</h2>${table(['Model', 'Breaker', '#In, $/1M', '#Out, $/1M', '#Quality', 'Available', ''], d.models.map(m => { const b = br[m.id]; return `<tr>${td(`<span class="mono">${esc(m.id)}</span>`)}${td(state(b?.state || 'closed') + (b?.state === 'open' ? ` <small>probe in ${b.reopens_in_s}s</small>` : ''))}${td(m.input_usd, 1)}${td(m.output_usd, 1)}${td(m.quality, 1)}${td(!on.has(m.provider) ? '<span class="dim">No API key</span>' : m.enabled ? 'Yes' : '<span class="dim">Turned off</span>')}${td(btn('model', 'Edit', '', `data-id="${esc(m.id)}"`))}</tr>`; }))}`,
    acts: {
      new: () => dialog(`<h1>New route</h1>${routeForm()}`, save(null)),
      edit: id => { const r = d.routes.find(r => r.id === id); dialog(`<h1>Route ${esc(r.name)}</h1>${routeForm(r)}`, save(r.team_id)); },
      del: id => dialog('<h1>Delete this route?</h1><p>Requests naming it will use the team\'s default route instead.</p>', async () => { await api('/routes/' + id, 'DELETE'); render(); }),
      model: id => { const m = d.models.find(m => m.id === id); dialog(`<h1>${esc(id)}</h1><div class="form">${field('Input, $ per 1M tokens', 'input_usd', m.input_usd, 'type="number" step="any" min="0"')}${field('Output, $ per 1M tokens', 'output_usd', m.output_usd, 'type="number" step="any" min="0"')}${field('Quality score, 0 to 1', 'quality', m.quality, 'type="number" step="0.01" min="0" max="1"')}${pick('Status', 'enabled', [['true', 'On'], ['false', 'Off']], String(m.enabled))}</div>`, async f => { await api('/models/' + id, 'PUT', {input_usd: +f.get('input_usd'), output_usd: +f.get('output_usd'), quality: +f.get('quality'), enabled: f.get('enabled') === 'true'}); render(); }); },
    },
  };
};

const toText = ms => ms.map(m => `### ${m.role}\n${m.content}`).join('\n\n');
const fromText = s => { const out = []; for (const b of s.split(/^### /m).slice(1)) { const i = b.indexOf('\n'); out.push({role: b.slice(0, i).trim(), content: b.slice(i + 1).trim()}); } if (!out.length) throw new Error('Start each message with a line such as "### system" or "### user".'); return out; };
views.prompts = async () => {
  const ps = await api('/prompts');
  const body = '### system\nYou are a helpful assistant for Tomato.\n\n### user\n{{question}}';
  return {
    title: 'Prompts', tools: btn('new', 'New prompt', 'main'),
    html: `<p class="dim">Call a prompt with <code>"prompt": {"name": "…", "variables": {…}}</code>. Without a version it uses production, so promoting changes live traffic without a deploy.</p>` + ps.map(p => `<div class="section"><div class="head"><div><h2>${esc(p.name)}</h2><span class="dim">${esc(p.description)}</span></div>${btn('ver', 'New version', '', `data-id="${esc(p.name)}"`)}</div>
      ${table(['Version', 'Notes', 'Variables', 'Author', 'Created', ''], p.versions.map(v => `<tr>${td(`v${v.version} ${v.version === p.production_version ? '<span class="pill good">Production</span>' : ''}`)}${td(esc(v.notes) || '–')}${td(v.variables.map(x => `<code>${esc(x)}</code>`).join(' ') || '–')}${td(esc(v.created_by))}${td(esc(when(v.created_at)))}${td(`<button data-act="view" data-id="${esc(p.name)}|${v.version}">View</button> ` + (v.version === p.production_version ? '' : btn('promote', v.version < p.production_version ? 'Roll back to this' : 'Promote', '', `data-id="${esc(p.name)}|${v.version}"`)))}</tr>`))}</div>`).join(''),
    acts: {
      new: () => dialog(`<h1>New prompt</h1><div class="form">${field('Name', 'name', '', 'required')}${field('Description', 'description')}${area('Messages. Use {{variable}} for inputs.', 'text', body, 'rows="12"')}</div>`, async f => { await api('/prompts', 'POST', {name: f.get('name'), description: f.get('description'), messages: fromText(f.get('text'))}); render(); }),
      ver: n => { const p = ps.find(p => p.name === n); dialog(`<h1>New version of ${esc(n)}</h1><div class="form">${area('Messages. Use {{variable}} for inputs.', 'text', toText(p.versions[0].messages), 'rows="14"')}${field('What changed', 'notes', '', '', 1)}</div>`, async f => { const r = await api(`/prompts/${encodeURIComponent(n)}/versions`, 'POST', {messages: fromText(f.get('text')), notes: f.get('notes')}); toast(`Saved v${r.version}. Promote it when it is ready.`); render(); }); },
      view: id => { const [n, v] = id.split('|'), x = ps.find(p => p.name === n).versions.find(y => y.version == v); dialog(`<h1>${esc(n)} v${v}</h1><pre>${esc(toText(x.messages))}</pre>`); },
      promote: async id => { const [n, v] = id.split('|'); await api(`/prompts/${encodeURIComponent(n)}/promote`, 'POST', {version: +v}); toast(`v${v} is now in production.`); render(); },
    },
  };
};

const evalTable = r => { const c = r.summary?.cells || []; return table(['Version', 'Model', '#Accuracy', '#Latency p50', '#Latency p95', '#Cost per 1,000 calls', '#Errors'], c.map(x => `<tr class="${x.version === r.summary.best_version ? 'best' : ''}">${td('v' + x.version)}${td(`<span class="mono">${esc(x.model)}</span>`)}${td(pct(x.accuracy), 1)}${td(ms(x.latency_p50_ms), 1)}${td(ms(x.latency_p95_ms), 1)}${td(inr(x.cost_inr_per_1k), 1)}${td(x.errors, 1)}</tr>`)); };
views.evals = async q => {
  const id = q.get('run');
  if (id) {
    const r = await api('/evals/' + id), cols = r.versions.flatMap(v => r.models.map(m => [v, m])), items = [...new Set(r.results.map(x => x.item))];
    return {
      title: `${r.prompt} on ${r.dataset}`, live: r.status === 'running' || r.status === 'queued' ? 2000 : 0, tools: `<a href="#evals">All runs</a>${r.summary?.best_version ? btn('promote', `Promote v${r.summary.best_version}`, 'main') : ''}`,
      html: (r.status === 'done' ? `<p>Best on accuracy: <b>v${r.summary.best_version}</b>, averaging ${pct(r.summary.version_accuracy[r.summary.best_version])} across models.</p>${evalTable(r)}` : r.status === 'failed' ? `<p class="bad">Run failed: ${esc(r.error)}</p>` : `<p>${r.done} of ${r.total || '…'} calls done. Free-tier rate limits can slow this down.</p>`) +
        `<h2>Every answer</h2>${table(['Expected', ...cols.map(([v, m]) => `v${v}, ${m.split('/')[1]}`)], items.map(i => { const rs = r.results.filter(x => x.item === i); return `<tr>${td(esc(rs[0].expected))}${cols.map(([v, m]) => { const x = rs.find(y => y.version === v && y.model === m); return td(!x ? '…' : x.error ? `<span class="bad">${esc(x.error)}</span>` : `<span class="${x.score >= .5 ? 'good' : 'bad'}">${x.score >= .5 ? '✓' : '✗'}</span> ${esc(x.output.slice(0, 140))}`); }).join('')}</tr>`; }))}`,
      acts: { promote: async () => { await api(`/prompts/${encodeURIComponent(r.prompt)}/promote`, 'POST', {version: r.summary.best_version}); toast(`${r.prompt} v${r.summary.best_version} is now in production.`); } },
    };
  }
  const [runs, ps, ds, rt] = await Promise.all([api('/evals'), api('/prompts'), api('/datasets'), api('/routing')]);
  const on = new Set(rt.providers.filter(p => p.configured).map(p => p.name)), models = rt.models.filter(m => m.enabled && on.has(m.provider)).map(m => m.id), second = models.find(m => m.split('/')[0] !== models[0]?.split('/')[0]) || models[1];
  return {
    title: 'Evals', live: runs.some(r => ['queued', 'running'].includes(r.status)) ? 3000 : 0, tools: btn('data', 'New dataset') + btn('run', 'New run', 'main'),
    html: `<h2>Runs</h2>${table(['Started', 'Prompt', 'Versions', 'Models', 'Dataset', 'Status', 'Accuracy by version'], runs.map(r => `<tr class="click" data-run="${r.id}">${td(`<a href="#evals?run=${r.id}">${esc(when(r.created_at))}</a>`)}${td(esc(r.prompt))}${td(r.versions.map(v => 'v' + v).join(', '))}${td(r.models.map(esc).join('<br>'))}${td(esc(r.dataset))}${td(r.status === 'running' ? `${r.done} of ${r.total}` : `<span class="pill ${r.status === 'done' ? 'good' : r.status === 'failed' ? 'bad' : ''}">${r.status}</span>`)}${td(r.summary ? Object.entries(r.summary.version_accuracy).map(([v, a]) => `v${v}: ${pct(a)}`).join(', ') : '–')}</tr>`), 'No runs yet. Compare refund-triage v1 and v2 to see one.')}
      <h2>Datasets</h2>${table(['Name', 'Description', 'Scorer', '#Items', ''], ds.map(d => `<tr>${td(esc(d.name))}${td(esc(d.description))}${td(`<code>${esc(d.scorer)}</code>`)}${td(d.items.length, 1)}${td(`<button data-act="view" data-id="${esc(d.name)}">View</button>`)}</tr>`))}`,
    after() { $$('[data-run]').forEach(r => r.onclick = () => location.hash = 'evals?run=' + r.dataset.run); },
    acts: {
      view: n => dialog(`<h1>${esc(n)}</h1><pre>${esc(JSON.stringify(ds.find(d => d.name === n).items, null, 1))}</pre>`),
      data: () => dialog(`<h1>New dataset</h1><div class="form">${field('Name', 'name', '', 'required')}${pick('Scorer', 'scorer', [['exact', 'Exact match'], ['contains', 'Contains expected text'], ['llm_judge', 'LLM judge']])}${field('Description', 'description', '', '', 1)}${area('Items (JSON array)', 'items', '[\n  {"variables": {"question": "…"}, "expected": "…"}\n]', 'rows="10"')}</div>`, async f => { await api('/datasets', 'PUT', {name: f.get('name'), scorer: f.get('scorer'), description: f.get('description'), items: JSON.parse(f.get('items'))}); render(); }),
      run: () => { const p = ps.find(p => p.versions.length > 1) || ps[0]; dialog(`<h1>New eval run</h1><div class="form">${pick('Prompt', 'prompt', ps.map(p => p.name), p.name)}${pick('Dataset', 'dataset', ds.map(d => d.name))}${field('Versions to compare', 'versions', '1, 2', 'required')}${pick('Model 1', 'm1', models, models[0])}${pick('Model 2', 'm2', models, second)}</div>`, async f => { const r = await api('/evals', 'POST', {prompt: f.get('prompt'), dataset: f.get('dataset'), versions: f.get('versions').split(',').map(Number), models: [f.get('m1'), f.get('m2')]}); location.hash = 'evals?run=' + r.id; }); },
    },
  };
};

views.experiments = async () => {
  const [ab, sh] = await Promise.all([api('/ab'), api('/shadow')]);
  return {
    title: 'Experiments', live: 10000,
    html: `<h2>A/B tests, last 7 days</h2><p class="dim">Users stay in one variant. Ratings come from <code>POST /v1/feedback</code>. Set a test up on a route under Routing.</p>${table(['Route', 'Variant', '#Requests', '#p50', '#p95', '#Errors', '#Cost per 1,000', '#Ratings', '#Positive'], ab.map(r => `<tr>${td(esc(r.route))}${td(esc(r.variant))}${td(num(r.requests), 1)}${td(ms(r.p50_ms), 1)}${td(ms(r.p95_ms), 1)}${td(pct(r.error_rate), 1)}${td(inr(r.cost_inr_per_1k), 1)}${td(r.ratings, 1)}${td(pct(r.positive_rate), 1)}</tr>`), 'No A/B traffic yet.')}
      <h2>Shadow traffic, last 7 days</h2><p class="dim">A sample of live requests is replayed on a candidate model in the background. Users only ever see the primary answer.</p>${table(['Route', 'Primary', 'Candidate', '#Samples', '#Agree (≥ 0.8)', '#Similarity', '#p50 primary', '#p50 candidate', '#Cost per 1,000 primary', '#Candidate', '#Errors'], sh.groups.map(g => `<tr>${td(esc(g.route))}${td(`<span class="mono">${esc(g.primary_model)}</span>`)}${td(`<span class="mono">${esc(g.shadow_model)}</span>`)}${td(g.samples, 1)}${td(pct(g.agreement), 1)}${td(g.similarity?.toFixed(2) ?? '–', 1)}${td(ms(g.primary_p50_ms), 1)}${td(ms(g.shadow_p50_ms), 1)}${td(inr(g.primary_inr_per_1k), 1)}${td(inr(g.shadow_inr_per_1k), 1)}${td(g.errors, 1)}</tr>`), 'No shadow traffic yet.')}
      ${sh.samples.length ? `<h2>Biggest disagreements</h2>${table(['#Similarity', 'Primary answer', 'Candidate answer'], sh.samples.map(s => `<tr>${td(s.similarity?.toFixed(2) ?? '–', 1)}${td(esc((s.primary_output || '').slice(0, 300)))}${td(s.error ? `<span class="bad">${esc(s.error)}</span>` : esc((s.shadow_output || '').slice(0, 300)))}</tr>`))}` : ''}`,
  };
};

views.playground = async () => {
  const d = await api('/routing'), provs = d.providers.filter(p => p.configured).map(p => p.name);
  return {
    title: 'Playground',
    html: `<form id="play"><div class="form">${pick('Model or route', 'model', [...d.routes.filter(r => !r.team_id).map(r => r.name), ...d.models.filter(m => m.enabled && provs.includes(m.provider)).map(m => m.id)], 'auto')}${pick('Simulate an outage at', 'chaos', [['', 'Nobody'], ...provs])}${pick('Output', 'json', [['', 'Text'], ['1', 'JSON object']])}${pick('Semantic cache', 'cache', [['1', 'On'], ['', 'Off']])}
      <label class="wide">Message<textarea name="message" required maxlength="4000">My number is 98765 43210 and my PAN is ABCDE1234F. In one sentence, what is a refund?</textarea></label></div><button class="main">Send</button></form><p class="err" id="p-err"></p><div id="out"></div>`,
    after() {
      $('#play').onsubmit = async e => {
        e.preventDefault(); const f = new FormData(e.target), b = $('button', e.target); b.disabled = true; $('#p-err').textContent = ''; $('#out').innerHTML = '<p class="dim">Waiting for an answer…</p>';
        try {
          const r = await api('/playground', 'POST', {model: f.get('model'), chaos: f.get('chaos'), message: f.get('message'), json_mode: !!f.get('json'), cache: !!f.get('cache')}), h = r.headers;
          $('#out').innerHTML = `<h2>${r.status === 200 ? 'Answer' : 'Refused'}</h2><pre>${esc(r.status === 200 ? r.body.choices[0].message.content : r.body.error.message)}</pre>${table(['What the gateway did', ''], Object.entries(h).map(([k, v]) => `<tr>${td(esc(k.replace('x-tomato-', '').replaceAll('-', ' ')))}${td(`<span class="mono">${esc(v)}</span>`)}</tr>`))}<p><button id="p-trace">Open trace</button></p>`;
          $('#p-trace').onclick = () => openTrace(h['x-tomato-trace-id']);
        } catch (x) { $('#out').innerHTML = ''; $('#p-err').textContent = x.message; }
        b.disabled = false;
      };
    },
  };
};
views.audit = async () => ({title: 'Audit log', html: table(['Time', 'Who', 'Action', 'Target', 'Detail'], (await api('/audit')).map(a => `<tr>${td(esc(when(a.ts)))}${td(esc(a.actor))}${td(esc(a.action))}${td(esc(a.target))}${td(`<code>${esc(JSON.stringify(a.detail))}</code>`)}</tr>`), 'No changes yet.')});

// ---------- shell ----------
const NAV = [['overview', 'Overview'], ['traces', 'Traces'], ['teams', 'Teams'], ['routing', 'Routing'], ['prompts', 'Prompts'], ['evals', 'Evals'], ['experiments', 'Experiments'], ['playground', 'Playground'], ['audit', 'Audit log']];
let seq = 0;
async function render(quiet) {
  if (!me) return;
  clearTimeout(timer);
  const mine = ++seq, [name, qs] = (location.hash.slice(1) || 'overview').split(/\?(.*)/s), view = views[name] ? name : 'overview';
  $$('nav a').forEach(a => a.classList.toggle('on', a.hash === '#' + view));
  let v;
  try { v = await views[view](new URLSearchParams(qs || '')); } catch (e) { if (me && mine === seq) { if (!quiet) $('main').innerHTML = `<p class="err">${esc(e.message)}</p>`; timer = setTimeout(() => render(true), 10000); } return; }
  if (mine !== seq) return;
  if (!quiet || !$('main').contains(document.activeElement) || document.activeElement.tagName !== 'SELECT') {
    $('main').innerHTML = `<div class="head"><h1>${esc(v.title)}</h1><div class="row">${v.tools || ''}</div></div>${v.html}`;
    v.after?.();
    $$('main [data-act]').forEach(b => b.onclick = async e => { e.stopPropagation(); try { await v.acts[b.dataset.act](b.dataset.id); } catch (x) { toast(x.message); } });
  }
  if (v.live) timer = setTimeout(() => document.hidden ? render.later = 1 : render(true), v.live);
}
function shell() {
  $('#app').innerHTML = `<div id="shell"><nav aria-label="Main"><div class="logo"><img src="/admin/logo.svg" alt="" width="24" height="24"><span>Tomato AI</span></div>${NAV.map(([k, l]) => `<a href="#${k}">${l}</a>`).join('')}<div class="who">${esc(me.user)}${me.role === 'viewer' ? ', read-only' : ''}<br><button class="link" id="out-btn">Sign out</button></div></nav><main><p class="dim">Loading…</p></main></div>`;
  $('#out-btn').onclick = async () => { await api('/logout', 'POST'); me = null; login(); };
  render();
}
function login() {
  clearTimeout(timer); $('#dlg').close();
  $('#app').innerHTML = `<form id="login"><img src="/admin/logo.svg" alt="" width="44" height="44"><h1>Tomato AI Platform</h1><p class="dim">Test logins are in the project README.</p><label>User name<input name="user" autocomplete="username" required></label><label>Password<input name="password" type="password" autocomplete="current-password" required></label><button class="main">Sign in</button><p class="err"></p></form>`;
  $('#login').onsubmit = async e => { e.preventDefault(); try { me = await api('/login', 'POST', Object.fromEntries(new FormData(e.target))); shell(); } catch (x) { $('#login .err').textContent = x.message; } };
}
addEventListener('hashchange', () => { if ($('#dlg').open) $('#dlg').close(); render(); });
document.addEventListener('visibilitychange', () => { if (!document.hidden && render.later) { render.later = 0; render(true); } });
try { me = await api('/me'); shell(); } catch { login(); }
