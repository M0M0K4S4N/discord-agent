/* Agent dashboard client. Served from /dash/app.js; the page injects TOKEN/REFRESH. */
let TOKEN = (() => {
  const fromUrl = __TOKEN__;
  const saved = localStorage.getItem('dash_token') || '';
  if (fromUrl) localStorage.setItem('dash_token', fromUrl);
  return fromUrl || saved;
})();
const REFRESH_S = __REFRESH_S__;
let widgets = new Map(), notes = [], unread = 0, ws = null, retry = 0, schedules = [];

// Width = grid columns out of 12. Literal class names so Tailwind can see them:
// a template string like `lg:col-span-${w}` would be purged at build time.
const WSPAN = {
  1: 'col-span-2 md:col-span-6 lg:col-span-1',
  2: 'col-span-2 md:col-span-6 lg:col-span-2',
  3: 'col-span-2 md:col-span-6 lg:col-span-3',
  4: 'col-span-2 md:col-span-6 lg:col-span-4',
  5: 'col-span-2 md:col-span-6 lg:col-span-5',
  6: 'col-span-2 md:col-span-6 lg:col-span-6',
  7: 'col-span-2 md:col-span-6 lg:col-span-7',
  8: 'col-span-2 md:col-span-6 lg:col-span-8',
  9: 'col-span-2 md:col-span-6 lg:col-span-9',
  10: 'col-span-2 md:col-span-6 lg:col-span-10',
  11: 'col-span-2 md:col-span-6 lg:col-span-11',
  12: 'col-span-2 md:col-span-12',
};

const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({
  '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const hhmm = iso => { try { return new Date(iso).toLocaleTimeString([], {hour:'2-digit',minute:'2-digit'}); }
                     catch(e) { return ''; } };

async function api(path, opt, retried){
  const r = await fetch(path, {...(opt||{}),
    headers: {'Content-Type':'application/json', ...(TOKEN ? {'X-Auth':TOKEN} : {}),
              ...((opt||{}).headers||{})}});
  if (r.status === 401 && !retried){
    const t = window.prompt('Dashboard token (webui.token):');
    if (t && t.trim()){
      TOKEN = t.trim();
      localStorage.setItem('dash_token', TOKEN);
      try { if (ws) ws.close(); } catch(e){}
      return api(path, opt, true);
    }
  }
  return r;
}

function md(text){
  const lines = esc(text).split('\n'); let out = '', list = false;
  for (const raw of lines){
    let l = raw;
    if (/^\s*[-*]\s+/.test(l)) { if(!list){out+='<ul>';list=true;} out += '<li>'+l.replace(/^\s*[-*]\s+/,'')+'</li>'; continue; }
    if (list){ out += '</ul>'; list = false; }
    if (/^###\s+/.test(l)) out += '<h3>'+l.replace(/^###\s+/,'')+'</h3>';
    else if (/^##\s+/.test(l)) out += '<h2>'+l.replace(/^##\s+/,'')+'</h2>';
    else if (/^#\s+/.test(l)) out += '<h2>'+l.replace(/^#\s+/,'')+'</h2>';
    else if (l.trim()) out += '<p>'+l+'</p>';
  }
  if (list) out += '</ul>';
  return out.replace(/`([^`]+)`/g,'<code>$1</code>');
}

function body(w){
  const p = w.payload || {};
  switch (w.type){
    case 'metric':
      return `<div class="metric">${esc(p.value)}${p.unit?`<span class="u">${esc(p.unit)}</span>`:''}</div>`
        + (p.delta ? `<div class="delta ${p.trend||''}">${p.trend==='up'?'▲':p.trend==='down'?'▼':'◆'} ${esc(p.delta)}</div>` : '');
    case 'stats':
      return `<div class="stats">${(p.items||[]).map(i=>
        `<div class="it"><div class="l">${esc(i.label)}</div><div class="v">${esc(i.value)}</div>`
        + (i.hint?`<div class="l">${esc(i.hint)}</div>`:'') + '</div>').join('')}</div>`;
    case 'bars': {
      const max = p.max || Math.max(...(p.items||[]).map(i=>i.value), 1);
      return `<div class="bars">${(p.items||[]).map(i=>{
        const h = Math.max(2, Math.round(100*i.value/max));
        return `<div class="b"><div class="bv">${esc(i.value)}</div>`
          + `<div class="fill" style="height:${h}%"></div>`
          + `<div class="bl">${esc(i.label)}</div></div>`;}).join('')}</div>`;
    }
    case 'line': {
      const s = p.series || [], W = 300, H = 90, pad = 4;
      const min = Math.min(...s), max = Math.max(...s), rng = (max-min)||1;
      const pts = s.map((v,i)=>[pad + i*(W-2*pad)/((s.length-1)||1), H-pad - (v-min)*(H-2*pad)/rng]);
      const poly = pts.map(([x,y])=>`${x.toFixed(1)},${y.toFixed(1)}`).join(' ');
      const area = `${pad},${H} ` + poly + ` ${W-pad},${H}`;
      return `<svg class="spark" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">
        <defs><linearGradient id="g${esc(w.key)}" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="currentColor" stop-opacity=".45"/>
          <stop offset="100%" stop-color="currentColor" stop-opacity="0"/>
        </linearGradient></defs>
        <polygon points="${area}" fill="url(#g${esc(w.key)})"></polygon>
        <polyline points="${poly}" fill="none" stroke="currentColor" stroke-width="1.8"
          style="filter:drop-shadow(0 0 6px currentColor)"></polyline>
        <circle cx="${pts[pts.length-1][0]}" cy="${pts[pts.length-1][1]}" r="2.6" fill="currentColor"></circle>
      </svg>`;
    }
    case 'table':
      return `<table><thead><tr>${(p.columns||[]).map(c=>`<th>${esc(c)}</th>`).join('')}</tr></thead>
        <tbody>${(p.rows||[]).map(r=>`<tr>${r.map(c=>`<td>${esc(c)}</td>`).join('')}</tr>`).join('')}</tbody></table>`;
    case 'list':
      return `<ul class="li">${(p.items||[]).map(i=>
        `<li><span class="t">${esc(i.title)}</span>`
        + (i.meta?`<span class="m">${esc(i.meta)}</span>`:'')
        + (i.badge?`<span class="bg">${esc(i.badge)}</span>`:'') + '</li>').join('')}</ul>`;
    case 'progress':
      return (p.items||[]).map(i=>{
        const pct = Math.max(0, Math.min(100, 100*i.value/(i.max||100)));
        return `<div class="prog"><div class="lab"><span>${esc(i.label)}</span>
          <b>${esc(i.value)} / ${esc(i.max)}</b></div>
          <div class="track"><div class="fill" style="width:${pct}%"></div></div></div>`;}).join('');
    case 'markdown':
      return `<div class="md">${md(p.text||'')}</div>`;
    case 'gauge': {
      const max = p.max || 100, pct = Math.max(0, Math.min(1, (p.value||0)/max));
      const R = 40, C = 2*Math.PI*R, ARC = C*0.75;
      return `<svg class="gauge" viewBox="0 0 100 100">
        <circle class="gt" cx="50" cy="50" r="${R}" stroke-dasharray="${ARC} ${C}"
          transform="rotate(135 50 50)"></circle>
        <circle class="gv" cx="50" cy="50" r="${R}" stroke-dasharray="${(ARC*pct).toFixed(1)} ${C}"
          transform="rotate(135 50 50)"></circle>
        <text class="gnum" x="50" y="54">${esc(p.value)}<tspan class="gu">${esc(p.unit||'')}</tspan></text>
        <text class="glab" x="50" y="70">${esc(p.label||'')}</text></svg>`;
    }
    case 'heatmap': {
      const vals = p.values||[], mx = Math.max(...vals, 1), cols = p.cols||7;
      return `<div class="heat" style="grid-template-columns:repeat(${cols},1fr)">`
        + vals.map(v=>`<i style="opacity:${(0.1+0.9*Math.min(1,v/mx)).toFixed(2)}" title="${esc(v)}"></i>`).join('')
        + `</div>`;
    }
    case 'timeline':
      return `<ul class="tl">${(p.items||[]).map(i=>
        `<li><span class="tt">${esc(i.time)}</span><div class="tb"><b>${esc(i.title)}</b>`
        + (i.note?`<span>${esc(i.note)}</span>`:'') + '</div></li>').join('')}</ul>`;
    case 'code':
      return `<pre class="code">${p.lang?`<span class="lang">${esc(p.lang)}</span>`:''}`
        + `<code>${esc(p.text)}</code></pre>`;
    default:
      return `<div class="md">unknown widget type ${esc(w.type)}</div>`;
  }
}

const PREVIEW = new URLSearchParams(location.search).get('preview');
if (PREVIEW) document.body.classList.add('preview');

// Panels are shown/hidden with the `hidden` utility — no custom open state.
const isOpen = el => !el.classList.contains('hidden');
function setOpen(el, on){ el.classList.toggle('hidden', !on); }

function cardHTML(w, solo){
  const span = solo ? 'solo-card' : (WSPAN[w.w] || WSPAN[4]);
  return `<div class="card ${esc(w.accent)} ${span}" data-key="${esc(w.key)}" data-w="${solo ? 12 : w.w}">
      <div class="bar"></div>
      <div class="badge-time">${hhmm(w.updated_at)}</div>
      <h2>${esc(w.title)}${w.live?`<i class="lv" title="live feed: ${esc(w.live)}"></i>`:''}</h2>
      <div class="sub">${esc(w.subtitle||w.key)}</div>
      <div class="body">${body(w)}</div></div>`;
}

function render(){
  const grid = document.getElementById('grid');
  const all = [...widgets.values()].sort((a,b)=>a.pos-b.pos || a.key.localeCompare(b.key));
  // A lone widget previewed from the library: same card, full width, still live.
  const list = PREVIEW ? all.filter(w=>w.key===PREVIEW) : all.filter(w=>w.placed);
  document.getElementById('wcount').textContent = list.length;
  grid.classList.toggle('solo', !!PREVIEW);
  const bar = document.getElementById('pbar');
  if (PREVIEW){
    const found = widgets.get(PREVIEW);
    bar.classList.add('on');
    bar.innerHTML = found
      ? `preview · <b class="text-cyan">${esc(found.key)}</b> · ${esc(found.type)} · w=${found.w}`
        + ` · updates live — <a href="/dash">back to dashboard</a>`
      : `preview · <b>${esc(PREVIEW)}</b> · no widget with that key — <a href="/dash">back to dashboard</a>`;
  }
  updateFoot();
  if (!list.length){
    grid.innerHTML = PREVIEW
      ? `<div class="empty"><b>// NO SUCH WIDGET</b>nothing with key “${esc(PREVIEW)}” — check dash_widgets</div>`
      : all.length
        ? `<div class="empty"><b>// EMPTY GRID</b>${all.length} widget(s) are waiting in the library`
          + ` — open ▤ library and press show</div>`
        : `<div class="empty"><b>// NO SIGNAL</b>dashboard is empty — ask the agent to add a widget<br>`
          + `e.g. “add a metric widget for uptime”</div>`;
    return;
  }
  grid.innerHTML = list.map(w=>cardHTML(w, !!PREVIEW)).join('');
}

function updateFoot(){
  const shown = [...widgets.values()].filter(w=>w.placed).length;
  document.getElementById('foot').textContent =
    `// ${new Date().toLocaleTimeString()} · ${shown}/${widgets.size} widgets shown · `
    + `${schedules.filter(s=>s.enabled).length} scheduled · `
    + `ws ${ws && !ws.__closed ? 'link' : 'poll'}`;
}

function renderLib(){
  const all = [...widgets.values()].sort((a,b)=>
    (a.title||a.key).localeCompare(b.title||b.key));
  const drafts = all.filter(w=>!w.placed).length;
  const n = document.getElementById('libn');
  n.textContent = drafts;
  n.classList.toggle('on', drafts > 0);
  document.getElementById('liblist').innerHTML = all.length ? all.map(w=>`
    <div class="lr${w.placed?'':' draft'}" data-key="${esc(w.key)}">
      <div class="lrt"><b>${esc(w.title)}</b><code>${esc(w.key)}</code></div>
      <div class="lrc"><span class="st">${w.placed?'on dashboard':'library'}</span>
        <input type="range" min="1" max="12" step="1" value="${w.w}" data-act="size"
               title="width out of 12 columns">
        <span class="wv">${w.w}</span></div>
      <div class="lrb"><button data-act="toggle">${w.placed?'hide':'show'}</button>
        <a href="/dash?preview=${encodeURIComponent(w.key)}" target="_blank"
           rel="noopener">preview ↗</a></div>
    </div>`).join('')
    : '<div class="b text-[#4d5c7d]">nothing built yet — ask the agent for a widget</div>';
}

// ---------- schedules ----------
const DAYS = ['Mon','Tue','Wed','Thu','Fri','Sat','Sun'];

function ruleText(s){
  const r = s.rule || {};
  if (s.kind === 'daily') return `daily ${r.at||''}`;
  if (s.kind === 'weekly') return `${(r.days||[]).map(d=>DAYS[d]).join(' ')} ${r.at||''}`.trim();
  if (s.kind === 'interval') return `every ${r.every_min}m`;
  return 'once';
}
function rel(ts){
  const d = Math.round(ts - Date.now()/1000);
  const abs = Math.abs(d), unit = abs < 90 ? [Math.round(abs/60)||1,'m'] : abs < 5400 ? [Math.round(abs/60),'m']
    : abs < 172800 ? [Math.round(abs/3600),'h'] : [Math.round(abs/86400),'d'];
  return d >= 0 ? `in ${unit[0]}${unit[1]}` : `${unit[0]}${unit[1]} ago`;
}

function renderSchedules(){
  const active = schedules.filter(s=>s.enabled).length;
  const n = document.getElementById('schedn');
  n.textContent = schedules.length;
  n.classList.toggle('on', schedules.length > 0);
  document.getElementById('schedct').textContent = schedules.length
    ? `${active} active / ${schedules.length}` : '';
  document.getElementById('schedlist').innerHTML = schedules.length ? schedules.map(s=>`
    <div class="sr${s.enabled?'':' paused'}" data-id="${esc(s.id)}">
      <div class="srt"><b>${esc(s.text)}</b><code>#${esc(s.id)}</code></div>
      <div class="srm"><span class="tag">${esc(ruleText(s))}</span>
        <span class="tag ${s.action==='agent'?'ag':''}">${esc(s.action)}</span>
        <span class="nx">${s.enabled?esc(rel(s.due)):'paused'}</span>
        <span class="ch">ch ${esc(s.channel_id)}</span>
        ${s.fires?`<span class="ch">fired ${s.fires}x</span>`:''}</div>
      <div class="srb"><button data-act="toggle">${s.enabled?'pause':'resume'}</button>
        <button data-act="del" class="danger">cancel</button></div>
    </div>`).join('')
    : '<div class="b text-[#4d5c7d]">nothing scheduled — press + new to add one</div>';
}

async function post(path, data){
  const r = await api(path, {method:'POST', body: JSON.stringify(data)});
  const j = await r.json().catch(()=>({}));
  if (!r.ok) throw new Error(j.error || ('HTTP ' + r.status));
  return j;
}

function formKind(){
  const kind = document.getElementById('sf-kind').value;
  document.querySelectorAll('.sf-once').forEach(el=>el.classList.toggle('hidden', kind!=='once'));
  document.querySelectorAll('.sf-at').forEach(el=>el.classList.toggle('hidden', !(kind==='daily'||kind==='weekly')));
  document.querySelectorAll('.sf-week').forEach(el=>el.classList.toggle('hidden', kind!=='weekly'));
  document.querySelectorAll('.sf-every').forEach(el=>el.classList.toggle('hidden', kind!=='interval'));
}

async function submitSchedule(e){
  e.preventDefault();
  const err = document.getElementById('sf-err');
  err.textContent = '';
  const kind = document.getElementById('sf-kind').value;
  const body = {
    text: document.getElementById('sf-text').value.trim(),
    action: document.getElementById('sf-action').value,
    kind,
    channel_id: document.getElementById('sf-ch').value.trim(),
  };
  if (kind === 'once') body.due = document.getElementById('sf-due').value;
  if (kind === 'daily' || kind === 'weekly') body.rule = {at: document.getElementById('sf-at').value};
  if (kind === 'weekly'){
    body.rule.days = [...document.querySelectorAll('#sf-days input:checked')].map(x=>+x.value);
  }
  if (kind === 'interval') body.rule = {every_min: +document.getElementById('sf-every').value};
  if (!body.text){ err.textContent = 'say what to do first'; return; }
  if (!/^\d+$/.test(body.channel_id)){ err.textContent = 'channel id must be numeric'; return; }
  try {
    await post('/api/dash/schedule/add', body);
    localStorage.setItem('dash_channel', body.channel_id);
    document.getElementById('sf-text').value = '';
    document.getElementById('schedform').classList.add('hidden');
    toast({level:'success', title:'scheduled', body:`${ruleText({kind, rule:body.rule})} · ${body.action}`});
  } catch(ex){ err.textContent = String(ex.message||ex); }
}

async function setPlaced(key, placed){
  const w = widgets.get(key);
  if (!w) return;
  w.placed = placed; render(); renderLib();
  try {
    const r = await api('/api/dash/place',
      {method:'POST', body: JSON.stringify({key, placed})});
    if (!r.ok) throw new Error(((await r.json())||{}).error || r.status);
  } catch(e){
    toast({level:'warn', title:`could not ${placed?'show':'hide'} ${key}`,
           body:String(e.message||e)});
    poll();
  }
}

let sizeTimer = null;
async function setSize(key, w){
  const wid = widgets.get(key);
  if (!wid) return;
  wid.w = w; render();     // the grid follows the slider immediately
  clearTimeout(sizeTimer);
  sizeTimer = setTimeout(async () => {
    try {
      const r = await api('/api/dash/size',
        {method:'POST', body: JSON.stringify({key, w})});
      if (!r.ok) throw new Error(((await r.json())||{}).error || r.status);
      const j = await r.json().catch(()=>null);
      if (j && j.widget){ widgets.set(j.widget.key, j.widget); }
      render(); renderLib();
    } catch(e){
      toast({level:'warn', title:`could not resize ${key}`, body:String(e.message||e)});
      poll();
    }
  }, 220);
}

function renderNotes(){
  const n = document.getElementById('belln'), list = document.getElementById('nlist');
  n.textContent = unread; n.classList.toggle('on', unread > 0);
  document.getElementById('nact').classList.toggle('on', notes.length > 0);
  list.innerHTML = notes.length ? notes.map(x=>
    `<div class="nt ${esc(x.level)}${x.read_at?' read':''}"><div class="t">${esc(x.title)}</div>`
    + (x.body?`<div class="b">${esc(x.body)}</div>`:'')
    + `<div class="ts">${esc(hhmm(x.created_at))}${x.read_at?' · seen':''}</div></div>`).join('')
    : '<div class="b text-[#4d5c7d]">no notifications yet</div>';
}

async function markRead(){
  const dirty = unread > 0 || notes.some(x=>!x.read_at);
  unread = 0; notes.forEach(x=>x.read_at = x.read_at || new Date().toISOString());
  renderNotes();
  if (dirty){ try { await api('/api/dash/notes/read', {method:'POST', body:'{}'}); } catch(e){} }
}

async function clearNotes(){
  notes = []; unread = 0; renderNotes();
  try { await api('/api/dash/notes/clear', {method:'POST', body:'{}'}); } catch(e){}
}

function toast(x){
  const el = document.createElement('div');
  el.className = 'toast ' + (x.level || 'info');
  el.innerHTML = `<div class="t">${esc(x.title)}</div>` + (x.body?`<div class="b">${esc(x.body)}</div>`:'');
  document.getElementById('toasts').appendChild(el);
  setTimeout(()=>{ el.style.transition='opacity .4s'; el.style.opacity='0';
                   setTimeout(()=>el.remove(), 420); }, 6500);
}

function pushNote(x, withToast){
  notes.unshift(x);
  notes = notes.slice(0, 50);
  if (isOpen(document.getElementById('panel'))) markRead();
  else { unread++; renderNotes(); }
  if (withToast) toast(x);
}

function applyState(s){
  widgets = new Map((s.widgets||[]).map(w=>[w.key, w]));
  notes = (s.notifications||[]).slice();
  unread = (s.unread !== undefined) ? s.unread : notes.filter(x=>!x.read_at).length;
  schedules = (s.schedules||[]).slice();
  render(); renderNotes(); renderLib(); renderSchedules();
}

function upsert(w){
  const prev = widgets.get(w.key);
  widgets.set(w.key, w);
  render(); renderLib();
  if (prev && prev.updated_at !== w.updated_at){
    const el = document.querySelector('.card[data-key="'+w.key+'"]');
    if (el){ el.classList.add('flash'); setTimeout(()=>el.classList.remove('flash'), 800); }
  }
}

function setLive(on, txt){
  document.getElementById('live').classList.toggle('off', !on);
  document.getElementById('livetxt').textContent = txt;
}

function connect(){
  const proto = location.protocol === 'https:' ? 'wss' : 'ws';
  const q = TOKEN ? '?token=' + encodeURIComponent(TOKEN) : '';
  try { ws = new WebSocket(`${proto}://${location.host}/api/dash/ws${q}`); } catch(e){ return fallback(); }
  ws.onopen = () => { retry = 0; setLive(true, 'live'); };
  ws.onmessage = ev => {
    let m; try { m = JSON.parse(ev.data); } catch(e){ return; }
    if (m.type === 'state') applyState(m);
    else if (m.type === 'widget') upsert(m.widget);
    else if (m.type === 'remove'){ widgets.delete(m.key); render(); renderLib(); }
    else if (m.type === 'notify') pushNote(m.notification, true);
    else if (m.type === 'schedules'){ schedules = (m.schedules||[]).slice(); renderSchedules(); updateFoot(); }
    else if (m.type === 'notes'){
      if (m.cleared) notes = [];
      else notes.forEach(x=>x.read_at = x.read_at || new Date().toISOString());
      unread = m.unread || 0; renderNotes();
    }
  };
  ws.onclose = () => { ws.__closed = true; setLive(false, 'reconnecting'); retry++;
    setTimeout(connect, Math.min(15000, 700 * retry)); };
  ws.onerror = () => { try { ws.close(); } catch(e){} };
}

async function poll(){
  try {
    const r = await api('/api/dash/state');
    if (!r.ok) throw new Error(r.status);
    applyState(await r.json());
    setLive(true, ws && !ws.__closed ? 'live' : 'poll');
  } catch(e){ setLive(false, 'offline'); }
}

document.getElementById('bellbtn').onclick = () => {
  const panel = document.getElementById('panel');
  setOpen(document.getElementById('lib'), false);
  const next = !isOpen(panel);
  setOpen(panel, next);
  if (next) markRead();  // seen persists server-side
};
document.getElementById('libbtn').onclick = () => {
  const lib = document.getElementById('lib');
  setOpen(document.getElementById('panel'), false);
  setOpen(lib, !isOpen(lib));
};
// Library interactions are delegated: rows are rebuilt on every state push.
document.getElementById('liblist').addEventListener('click', e => {
  const btn = e.target.closest('button[data-act="toggle"]');
  if (!btn) return;
  const key = btn.closest('.lr').dataset.key, w = widgets.get(key);
  if (w) setPlaced(key, !w.placed);
});
document.getElementById('liblist').addEventListener('input', e => {
  if (e.target.dataset.act !== 'size') return;
  const row = e.target.closest('.lr');
  row.querySelector('.wv').textContent = e.target.value;
  setSize(row.dataset.key, +e.target.value);
});
document.getElementById('schedbtn').onclick = () => {
  const box = document.getElementById('sched');
  setOpen(document.getElementById('panel'), false);
  setOpen(document.getElementById('lib'), false);
  setOpen(box, !isOpen(box));
};
document.getElementById('schedadd').onclick = () => {
  const f = document.getElementById('schedform');
  setOpen(f, !isOpen(f));
  if (isOpen(f) && !document.getElementById('sf-due').value){
    const d = new Date(Date.now() + 10*60000 - new Date().getTimezoneOffset()*60000);
    document.getElementById('sf-due').value = d.toISOString().slice(0,16);
  }
};
document.getElementById('sf-kind').addEventListener('change', formKind);
document.getElementById('schedform').addEventListener('submit', submitSchedule);
// Schedule rows are rebuilt on every push, so clicks are delegated.
document.getElementById('schedlist').addEventListener('click', async e => {
  const btn = e.target.closest('button[data-act]');
  if (!btn) return;
  const id = btn.closest('.sr').dataset.id;
  const s = schedules.find(x=>x.id===id);
  if (!s) return;
  try {
    if (btn.dataset.act === 'del'){
      await post('/api/dash/schedule/cancel', {id});
      toast({level:'warn', title:`cancelled #${id}`, body:s.text});
    } else {
      await post('/api/dash/schedule/toggle', {id, enabled: !s.enabled});
    }
  } catch(ex){ toast({level:'warn', title:`schedule ${id}`, body:String(ex.message||ex)}); }
});
document.getElementById('nread').onclick = markRead;
document.getElementById('nclear').onclick = clearNotes;
// Clicking anywhere outside the alert panel dismisses it (the bell keeps its toggle:
// the handler above must still be able to open it, so clicks on the button are ignored).
document.addEventListener('click', e => {
  const panel = document.getElementById('panel'), bell = document.getElementById('bellbtn');
  if (isOpen(panel) && !panel.contains(e.target) && !bell.contains(e.target)){
    setOpen(panel, false);
  }
  const lib = document.getElementById('lib'), libbtn = document.getElementById('libbtn');
  if (isOpen(lib) && !lib.contains(e.target) && !libbtn.contains(e.target)){
    setOpen(lib, false);
  }
  const sc = document.getElementById('sched'), scbtn = document.getElementById('schedbtn');
  if (isOpen(sc) && !sc.contains(e.target) && !scbtn.contains(e.target)){
    setOpen(sc, false);
  }
});
document.addEventListener('keydown', e => {
  if (e.key === 'Escape'){
    setOpen(document.getElementById('panel'), false);
    setOpen(document.getElementById('lib'), false);
    setOpen(document.getElementById('sched'), false);
  }
  if (e.key === 'r' && (e.metaKey || e.ctrlKey)) location.reload();
});

poll(); connect();
// Always keep a slow HTTP poll running: a WebSocket can go half-dead (sleep, proxy)
// without firing onclose, and then the page would look frozen while claiming "live".
setInterval(poll, Math.max(10, REFRESH_S) * 1000);
// Relative times ("in 3h") drift; refresh them once a minute without a round-trip.
setInterval(renderSchedules, 60000);
document.getElementById('sf-ch').value = localStorage.getItem('dash_channel') || '';
