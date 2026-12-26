const $ = s => document.querySelector(s), esc = v => String(v ?? '').replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
const TRIES = {C1: ['My biryani never arrived', 'TOM-1002 came more than an hour late', "I didn't like the dosa, refund me"], C2: ['All 8 thalis were spoiled, I want my money back', 'The spring rolls were missing from TOM-2002', 'मेरा नूडल्स का ऑर्डर गलत आया, मेरा नंबर ९८७६५४३२१० है']};
let session = null, busy = false;
async function api(path, body) {
  const r = await fetch('/agent/api' + path, body ? {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)} : {});
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof d.detail === 'string' ? d.detail : `Request failed (${r.status})`);
  return d;
}
const add = (who, text) => { const d = document.createElement('div'); d.className = 'msg ' + who; d.textContent = text; $('#log').append(d); d.scrollIntoView({block: 'end'}); return d; };
const age = h => h < 24 ? `${h} h ago` : `${Math.round(h / 24)} days ago`;
const orders = os => $('#orders').innerHTML = os.map(o => `<div class="order"><code>${esc(o.id)}</code> ${esc(o.restaurant)}, ₹${o.total_inr}<br><span class="dim">${esc(o.items.map(i => `${i[1]} × ${i[0]}`).join(', '))}. ${o.status === 'delivered' ? 'Delivered' : 'Not delivered'}${o.minutes_late > 0 ? `, ${o.minutes_late} min late` : ''}, ${age(o.hours_ago)}</span>${o.refunded_inr != null ? `<br><b class="good">₹${o.refunded_inr} refunded</b>` : ''}</div>`).join('');
const step = s => s.type === 'llm'
  ? `<li>${s.error ? `<span class="bad">Model call failed: ${esc(s.error)}</span>` : `Asked <code>${esc(s.model)}</code>${s.fallback ? ' <b>(fallback)</b>' : ''}${s.redacted ? `, redacted ${esc(s.redacted)}` : ''}`}</li>`
  : `<li><details><summary>Ran <code>${esc(s.name)}</code></summary><pre>${esc(s.arguments)}\n→ ${esc(JSON.stringify(s.result, null, 1))}</pre></details></li>`;
async function start() {
  const c = $('#customer').value;
  $('#log').innerHTML = $('#steps').innerHTML = '';
  $('#tries').innerHTML = (TRIES[c] || []).map(t => `<button>${esc(t)}</button>`).join('');
  document.querySelectorAll('#tries button').forEach(b => b.onclick = () => send(b.textContent));
  try { const r = await api('/sessions', {customer_id: c}); session = r.session_id; orders(r.orders); add('bot', `Hi ${$('#customer').selectedOptions[0].text}, tell me what went wrong and I'll sort it out.`); }
  catch (e) { add('bot', e.message); }
}
async function send(text) {
  if (busy || !session || !text.trim()) return;
  busy = true; $('#say button').disabled = true; $('#tries').innerHTML = '';
  add('you', text); const wait = add('bot', 'Looking into it…');
  try {
    const r = await api('/chat', {session_id: session, message: text, chaos: $('#chaos').value});
    wait.textContent = r.reply; orders(r.orders);
    $('#steps').insertAdjacentHTML('beforeend', r.steps.map(step).join('') + `<li><a href="/admin/#traces?session=${encodeURIComponent(r.session)}" target="_blank">Traces for this chat</a></li>`);
  } catch (e) { wait.textContent = e.message; }
  busy = false; $('#say button').disabled = false; wait.scrollIntoView({block: 'end'}); $('#text').focus();
}
$('#say').onsubmit = e => { e.preventDefault(); const t = $('#text').value; $('#text').value = ''; send(t); };
$('#customer').onchange = $('#restart').onclick = start;
const [cs, ps] = await Promise.all([api('/customers'), api('/providers')]);
$('#customer').innerHTML = cs.map(c => `<option value="${esc(c.id)}">${esc(c.name)}</option>`).join('');
$('#chaos').insertAdjacentHTML('beforeend', ps.map(p => `<option>${esc(p)}</option>`).join(''));
start();
