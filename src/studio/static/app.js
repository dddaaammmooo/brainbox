'use strict';
const $ = id => document.getElementById(id);
const el = (tag, props = {}, ...kids) => { const e = Object.assign(document.createElement(tag), props); e.append(...kids); return e; };
const css = name => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
const store = { get: (k, d) => { try { return JSON.parse(localStorage.getItem(k)) ?? d; } catch { return d; } }, set: (k, v) => localStorage.setItem(k, JSON.stringify(v)) };
const EPOCH = 30, STAGES = [['W', '0'], ['N1', '1'], ['N2', '2'], ['N3', '3'], ['R', '5'], ['U', '9']];
let config, study, scoring, stats, trends, at = 0, panes = [], selected = null, following = false, tab = 'Results', space = 0, timer, lastChart = 0, toastTimer;

async function api(path, data, raw) {
  const r = await fetch('/api/' + path, data === undefined && !raw ? {} : { method: 'POST', headers: { 'X-Studio': '1' }, body: raw ?? JSON.stringify(data) });
  const body = await r.json();
  if (!r.ok) throw new Error(body.error);
  return body;
}
function toast(text) { $('toast').textContent = text; $('toast').hidden = false; clearTimeout(toastTimer); toastTimer = setTimeout(() => $('toast').hidden = true, 5000); }
const guard = f => async (...a) => { try { return await f(...a); } catch (e) { toast(e.message); } };
const clock = s => new Date(new Date(study.start).getTime() + s * 1000).toTimeString().slice(0, 8);
const length = s => `${Math.floor(s / 3600)} h ${String(Math.floor(s / 60) % 60).padStart(2, '0')} min`;
const num = (v, d = 1) => v === null || v === undefined ? '–' : v.toFixed(d);

// --- studies ---------------------------------------------------------------
let studies = [];
const home = guard(async () => {
  clearInterval(timer); study = null; $('home').hidden = false; $('study').hidden = true; $('alarm').hidden = true;
  config = await api('config'); $('folder').textContent = config.folder;
  studies = await api('studies'); listStudies();
});
function listStudies() {
  const q = $('search').value.toLowerCase(), found = studies.filter(s => `${s.patient.name} ${s.patient.id}`.toLowerCase().includes(q));
  $('none').hidden = studies.length > 0;
  $('studies').replaceChildren(...found.map(s => {
    const open = el('button', { textContent: s.start.slice(0, 16).replace('T', ' '), onclick: () => openStudy(s.id) });
    const row = el('tr', {}, el('td', {}, open), ...[s.patient.name || (s.live ? 'Live session' : '–'), s.patient.id || '–', length(s.seconds) + (s.recording ? ' (recording)' : ''), s.scorers.join(', ') || '–'].map(t => el('td', { textContent: t })));
    const eeg = el('button', { textContent: 'EEG view', onclick: () => openEeg(s.id) }); row.append(el('td', {}, eeg, ...(s.live && !s.recording ? [' ', el('button', { textContent: 'Keep or discard…', onclick: e => { e.stopPropagation(); finishLive(s, 'Later'); } })] : [])));
    row.onclick = e => { if (e.target !== open && e.target !== eeg) openStudy(s.id); };
    return row;
  }));
}
const form = $('new'), message = t => $('message').textContent = t;
let ohms = null;
function target() {
  const id = Number(form.device_id.value);
  if (!form.address.value || !Number.isInteger(id) || id <= 0) throw new Error('Find the amplifier first, or type its address and device ID.');
  return { address: form.address.value.trim(), device_id: id };
}
$('find').onclick = guard(async () => {
  message('Listening for amplifiers (8 s)…'); const found = await api('devices');
  if (!found.length) return message('No amplifier heard. Check that it is on and on this network.');
  form.address.value = found[0].address; form.device_id.value = '0x' + found[0].device_id.toString(16).toUpperCase();
  message(found.map(f => `${f.name} (${f.address})`).join(', '));
});
$('ohms').onclick = guard(async () => {
  message('Measuring…');
  try { ohms = await api('impedance', target()); } catch (e) { message(''); throw e; }
  message('Below 5 kΩ is good for the head; 10 kΩ is the usual limit.');
  $('impedance').replaceChildren(...Object.entries(ohms).map(([k, v]) => el('span', { textContent: `${v === null ? '?' : v < 10000 ? '✓' : '✗'} ${k} ${v === null ? '–' : (v / 1000).toFixed(1) + ' kΩ'}` })));
});
form.onsubmit = guard(async e => {
  e.preventDefault(); const patient = Object.fromEntries(['name', 'id', 'born', 'sex', 'notes'].map(k => [k, form.elements[k].value]));
  const s = await api('record', { ...target(), patient, spares: form.spares.checked, rate: +form.rate.value, impedance: ohms }); ohms = null; form.elements.open.value === 'eeg' ? openEeg(s.id) : openStudy(s.id);
});
$('search').oninput = listStudies;
const openEeg = id => location.href = '/eeg.html?study=' + encodeURIComponent(id);
const goLive = guard(async view => {
  toast('Looking for the amplifier…'); const s = await api('live', { rate: view === 'sleep' ? 256 : 512 }); $('toast').hidden = true; view === 'leads' ? location.href = `/eeg.html?study=${encodeURIComponent(s.id)}&leads=1` : view === 'eeg' ? openEeg(s.id) : openStudy(s.id);
});
$('liveeeg').onclick = () => goLive('eeg'); $('livesleep').onclick = () => goLive('sleep'); $('liveleads').onclick = () => goLive('leads');
$('demoeeg').onclick = guard(async () => { toast('Making a simulated EEG…'); openEeg((await api('demo', { kind: 'eeg' })).id); });
$('demo').onclick = guard(async () => { toast('Making a simulated night…'); openStudy((await api('demo', {})).id); });
$('import').onchange = guard(async e => { const f = e.target.files[0]; e.target.value = ''; if (f) { toast('Importing…'); openStudy((await api('import', null, f)).id); } });

// --- montages and workspaces -----------------------------------------------
const group = name => /^(Leg|EMG)/.test(name) ? 'limb' : /^(Thor|Abdo|Pressure|Airflow|Mic|Resp)/.test(name) ? 'respiratory' : /^(SpO2|Pulse|Pleth)/.test(name) ? 'oximetry' : 'arousal';
function preset(name) {
  const c = study.channels.find(x => x.name === name), volts = c.unit === 'V', head = volts && (c.kind === 'eeg' || c.kind === 'bipolar');
  const muscle = /^(Leg|EMG)/.test(name);
  return { label: name, channel: name, ref: '', hp: muscle ? 10 : head ? 0.3 : 0, lp: muscle ? 100 : name === 'ECG' ? 70 : head ? 35 : c.kind === 'dc' && name !== 'Mic' ? 15 : 0, notch: head ? 50 : 0, scale: name === 'ECG' ? 1e-3 : muscle ? 5e-5 : head ? 1e-4 : 0, ecg_free: false };
}
function standard(which) {
  const has = n => study.names.includes(n), out = [];
  const add = (n, ref, extra) => { if (has(n)) { const r = ref && has(ref) ? ref : ''; out.push({ ...preset(n), ref: r, label: r ? `${n}-${r}` : n, ...extra }); } };
  if (which === 'sleep') { add('F4', 'M1'); add('C4', 'M1'); add('O2', 'M1'); add('E1', 'M2'); add('E2', 'M2'); add('EMG1', 'EMG2'); add('ECG'); add('Leg/L'); add('Leg/R'); }
  for (const n of ['Pressure', 'Airflow', 'Thor', 'Abdo']) add(n);
  if (which === 'breathing') { if (has('Thor') && has('Abdo')) out.push({ label: 'Sum', derive: 'sum', lp: 5, scale: 0 }, { label: 'Phase', derive: 'phase', scale: 0 }); add('Mic'); }
  add('SpO2'); add('Pulse');
  return out.length ? out : study.names.slice(0, 16).map(preset);
}
const layoutKey = () => 'space' + space;
function loadSpace(n) {
  space = n; const saved = store.get(layoutKey(), null), wide = innerWidth > 1700;
  const known = t => t.derive || study.names.includes(t.channel);
  const list = saved ? saved.map(p => ({ ...p, montage: p.montage.filter(known) })).filter(p => p.montage.length) : [];
  const chosen = list.length ? list : [{ seconds: 30, montage: standard('sleep') }, ...(wide ? [{ seconds: 300, montage: standard('breathing') }] : [])];
  $('panes').replaceChildren(); panes = chosen.map(p => new Pane(p)); spaces(); refresh();
}
const saveSpace = () => store.set(layoutKey(), panes.map(p => ({ seconds: p.seconds, montage: p.montage })));
function spaces() {
  $('spaces').replaceChildren('Workspace ', ...[0, 1, 2, 3].map(i => el('button', { textContent: i + 1, className: i === space ? 'on' : '', onclick: () => loadSpace(i) })),
    el('button', { textContent: '+ Pane', onclick: () => { panes.push(new Pane({ seconds: 300, montage: standard('breathing') })); saveSpace(); refresh(); } }),
    el('button', { textContent: 'Reset', title: 'Back to the default layout', onclick: () => { localStorage.removeItem(layoutKey()); loadSpace(space); } }));
}

// --- traces ----------------------------------------------------------------
class Pane {
  constructor({ seconds, montage }) {
    Object.assign(this, { seconds, montage, data: null, drag: null, serial: 0 });
    const times = [30, 60, 120, 300, 600, 1800, 3600];
    this.time = el('select', { onchange: () => { this.seconds = +this.time.value; saveSpace(); this.load(); } }, ...times.map(t => el('option', { value: t, textContent: t < 60 ? t + ' s' : t / 60 + ' min' })));
    this.time.value = seconds;
    this.add = el('select', { onchange: () => { const v = this.add.value; this.add.value = ''; this.montage.push(v === '*sum' ? { label: 'Sum', derive: 'sum', lp: 5, scale: 0 } : v === '*phase' ? { label: 'Phase', derive: 'phase', scale: 0 } : preset(v)); this.changed(); } },
      el('option', { value: '', textContent: 'Add trace' }), ...study.names.map(n => el('option', { value: n, textContent: n })), el('option', { value: '*sum', textContent: 'Chest + belly sum' }), el('option', { value: '*phase', textContent: 'Breathing phase angle' }));
    this.labels = el('div', { className: 'labels' }); this.canvas = el('canvas');
    this.box = el('div', { className: 'pane' }, el('div', { className: 'bar' }, 'Window ', this.time, this.add, el('button', { textContent: 'Remove pane', onclick: () => { if (panes.length > 1) { panes = panes.filter(p => p !== this); this.box.remove(); saveSpace(); } } })), el('div', { className: 'traces' }, this.labels, this.canvas));
    $('panes').append(this.box); this.canvas.onpointerdown = e => this.down(e); this.canvas.onpointermove = e => this.move(e); this.canvas.onpointerup = e => this.up(e);
    this.canvas.addEventListener('wheel', e => { e.preventDefault(); if (following) toast('This is the live view. Press ◀ to look back.'); else go(at + Math.sign(e.deltaY) * EPOCH); }, { passive: false });
    this.names();
  }
  changed() { this.names(); saveSpace(); this.load(); }
  names() {
    this.labels.replaceChildren(...this.montage.map((t, i) => {
      const b = el('button', { className: 'label', draggable: true, title: 'Click for settings; drag to move, or off the list to remove' }, el('span', { textContent: t.label }), el('small'));
      b.onclick = () => settings(this, i);
      b.ondragstart = e => { e.dataTransfer.setData('text/plain', String(i)); e.dataTransfer.effectAllowed = 'move'; this.moving = i; this.dropped = false; };
      b.ondragover = e => { if (this.moving !== undefined) { e.preventDefault(); b.classList.add('over'); } }; b.ondragleave = () => b.classList.remove('over');
      b.ondrop = e => { e.preventDefault(); if (this.moving === undefined) return; this.dropped = true; const [m] = this.montage.splice(this.moving, 1); this.montage.splice(i, 0, m); };
      b.ondragend = e => { const r = this.labels.getBoundingClientRect(), off = e.clientX > r.right + 40 || e.clientX < r.left - 40; if (!this.dropped && off && this.montage.length > 1) this.montage.splice(this.moving, 1); this.moving = undefined; this.changed(); };
      return b;
    }));
  }
  get start() { return following ? Math.max(0, study.seconds - this.seconds) : Math.floor(at / this.seconds) * this.seconds; }
  async load() {
    const serial = ++this.serial, start = this.start, seconds = this.seconds;
    const r = await api(`studies/${study.id}/signals?start=${start}&seconds=${seconds}&traces=${encodeURIComponent(JSON.stringify(this.montage))}`);
    if (serial !== this.serial) return;
    this.data = { start, seconds, rate: r.rate, traces: r.traces.map(b => new Float32Array(Uint8Array.from(atob(b), c => c.charCodeAt(0)).buffer)) }; this.draw();
  }
  group(i) { const t = this.montage[i]; return t.derive ? 'respiratory' : group(t.channel); }
  draw() {
    const c = this.canvas, W = c.clientWidth, H = c.clientHeight, d = devicePixelRatio || 1; if (!W || !this.data) return;
    c.width = W * d; c.height = H * d; const g = c.getContext('2d'); g.scale(d, d);
    const { start, seconds, rate, traces } = this.data, n = this.montage.length, h = H / n, X = t => (t - start) / seconds * W;
    this.X = X; this.h = h; const colors = { respiratory: css('--resp'), oximetry: css('--oxy'), arousal: css('--arousal'), limb: css('--limb'), note: css('--note') };
    const tick = seconds <= 30 ? 1 : seconds <= 120 ? 10 : seconds <= 600 ? 30 : 300; g.strokeStyle = css('--line'); g.lineWidth = 1; g.fillStyle = css('--muted'); g.font = '11px Segoe UI, sans-serif';
    for (let t = Math.ceil(start / tick) * tick; t < start + seconds; t += tick) { g.globalAlpha = t % EPOCH ? .5 : 1; g.beginPath(); g.moveTo(X(t), 0); g.lineTo(X(t), H); g.stroke(); }
    g.globalAlpha = 1; if (seconds > EPOCH) { g.strokeStyle = css('--accent'); g.strokeRect(X(at), .5, EPOCH / seconds * W, H - 1); }
    this.hits = [];
    for (const e of scoring.events) {
      const a = X(e.start), b = X(e.start + e.duration); if (b < 0 || a > W) continue; const kind = config.events[e.type][1], on = selected === e.id;
      const rows = kind === 'note' ? [0] : this.montage.map((_, i) => i).filter(i => this.group(i) === kind && !(kind === 'limb' && e.side && this.montage[i].channel !== e.side) && !(kind === 'limb' && !e.side && /^EMG/.test(this.montage[i].channel ?? '')));
      for (const i of rows) {
        const w = Math.max(3, b - a); g.fillStyle = colors[kind]; g.fillRect(a, i * h + 1, w, h - 2); if (on) { g.strokeStyle = css('--accent'); g.lineWidth = 2; g.strokeRect(a, i * h + 1, w, h - 2); }
        this.hits.push({ e, a, b: a + w, y: i * h });
        if (i === rows[0]) { g.fillStyle = css('--ink'); g.fillText(config.events[e.type][0] + (e.drop ? ` ${e.drop.toFixed(0)} %` : '') + (e.auto ? ' (draft)' : '') + (e.text ? `: ${e.text}` : ''), Math.max(2, a + 3), i * h + 12); }
      }
    }
    traces.forEach((x, i) => {
      const t = this.montage[i], ch = study.channels.find(c => c.name === t.channel), unit = t.derive === 'phase' ? '°' : t.derive ? 'V' : ch?.unit ?? ''; if (!t) return;
      let lo = Infinity, hi = -Infinity; for (const v of x) { if (v < lo) lo = v; if (v > hi) hi = v; }
      const small = this.labels.children[i]?.lastChild, range = t.channel === 'SpO2' ? [Math.min(80, lo), 100] : t.derive === 'phase' ? [0, 180] : null;
      if (lo > hi) { small.textContent = 'no signal'; return; }
      let mid = range ? (range[0] + range[1]) / 2 : t.scale ? 0 : (lo + hi) / 2, half = range ? (range[1] - range[0]) / 2 : t.scale || Math.max((hi - lo) / 2, 1e-9);
      const last = x[x.length - 1]; small.textContent = ['SpO2', 'Pulse'].includes(t.channel) || t.derive === 'phase' ? `${isFinite(last) ? last.toFixed(0) : '–'} ${unit}` : unit === 'V' ? (half < 1e-3 ? `±${(half * 1e6).toPrecision(3)} µV` : `±${(half * 1e3).toPrecision(3)} mV`) : `±${half.toPrecision(2)} ${unit}`;
      const y0 = (i + .5) * h, k = (h / 2 - 2) / half; g.save(); g.beginPath(); g.rect(0, i * h - h * .4, W, h * 1.8); g.clip(); g.strokeStyle = css('--trace'); g.lineWidth = 1; g.lineJoin = 'round'; g.beginPath(); let pen = false;
      for (let j = 0; j < x.length; j++) { const v = x[j]; if (v !== v) { pen = false; continue; } const px = j / rate / seconds * W, py = y0 - (v - mid) * k; pen ? g.lineTo(px, py) : g.moveTo(px, py); pen = true; }
      g.stroke(); g.restore(); g.strokeStyle = css('--line'); g.beginPath(); g.moveTo(0, (i + 1) * h); g.lineTo(W, (i + 1) * h); g.stroke();
    });
    if (this.drag?.mode === 'new') { const a = X(this.drag.a), b = X(this.drag.b); g.fillStyle = css('--accent'); g.globalAlpha = .18; g.fillRect(Math.min(a, b), 0, Math.abs(b - a), H); g.globalAlpha = 1; }
  }
  time_(e) { const r = this.canvas.getBoundingClientRect(); return this.data.start + (e.clientX - r.left) / r.width * this.data.seconds; }
  down(e) {
    if (!this.data || e.button) return; hideMenu(); this.canvas.setPointerCapture(e.pointerId); const t = this.time_(e), hit = this.hit(e), edge = hit && (Math.abs(e.offsetX - hit.a) < 6 ? 'a' : Math.abs(e.offsetX - hit.b) < 6 ? 'b' : '');
    if (hit) { selected = hit.e.id; this.drag = edge ? { mode: edge, e: hit.e, before: { start: hit.e.start, duration: hit.e.duration } } : null; drawAll(); if (tab === 'Events') panel(); }
    else { selected = null; this.drag = { mode: 'new', a: t, b: t, row: Math.floor(e.offsetY / this.h) }; drawAll(); }
  }
  hit(e) { return this.hits?.slice().reverse().find(h => e.offsetX >= h.a - 5 && e.offsetX <= h.b + 5 && e.offsetY >= h.y && e.offsetY < h.y + this.h); }
  move(e) {
    if (!this.drag) { if (this.data) { const h = this.hit(e); this.canvas.style.cursor = h && (Math.abs(e.offsetX - h.a) < 6 || Math.abs(e.offsetX - h.b) < 6) ? 'ew-resize' : ''; } return; }
    const t = Math.max(0, Math.min(study.seconds, this.time_(e))), d = this.drag;
    if (d.mode === 'new') d.b = t; else { const end = d.e.start + d.e.duration; if (d.mode === 'a') { d.e.start = Math.min(t, end - .5); d.e.duration = end - d.e.start; } else d.e.duration = Math.max(.5, t - d.e.start); }
    this.draw();
  }
  up(e) {
    const d = this.drag; if (!d) return;
    if (d.mode !== 'new') { this.drag = null; if (d.e.start !== d.before.start || d.e.duration !== d.before.duration) change({ op: 'update', id: d.e.id, event: { start: d.e.start, duration: d.e.duration } }); return; }
    const a = Math.max(0, Math.min(d.a, d.b)), span = Math.abs(d.b - d.a); if (span < .3) { this.drag = null; const t = d.a; at = Math.floor(t / EPOCH) * EPOCH; if (!following) refresh(); return; }
    const kind = this.group(Math.max(0, Math.min(this.montage.length - 1, d.row))), make = type => { this.drag = null; addEvent(type, a, span); };
    showMenu(e, Object.entries(config.events).filter(([k]) => !['chart', 'biocal'].includes(k)).sort((x, y) => (y[1][1] === kind) - (x[1][1] === kind)).map(([type, [label, , key]]) => [`${label}  [${key}]`, () => make(type)]), make, () => { this.drag = null; this.draw(); });
  }
}
let menuKeys = null, menuClose = null;
function showMenu(e, items, make, close) { const m = $('menu'); m.replaceChildren(...items.map(([t, f]) => el('button', { textContent: t, onclick: () => { menuClose = null; hideMenu(); f(); } }))); m.hidden = false; m.style.left = Math.min(e.clientX, innerWidth - m.offsetWidth - 8) + 'px'; m.style.top = Math.min(e.clientY, innerHeight - m.offsetHeight - 8) + 'px'; menuKeys = make; menuClose = close; }
function hideMenu() { $('menu').hidden = true; menuKeys = null; const c = menuClose; menuClose = null; c?.(); }
function addEvent(type, start, duration) { const text = type === 'note' ? prompt('Note') : undefined; if (text === null) return drawAll(); return change({ op: 'add', event: { type, start, duration, ...(text ? { text } : {}) } }); }

function settings(pane, i) {
  const t = pane.montage[i], d = $('dialog'), f = el('form', { method: 'dialog' }), inputs = {};
  const field = (key, label, input) => { inputs[key] = input; f.append(el('label', {}, label, input)); };
  const pick = (values, v) => { const s = el('select', {}, ...values.map(([a, b]) => el('option', { value: a, textContent: b }))); if (!values.some(([a]) => String(a) === String(v))) s.append(el('option', { value: v, textContent: v })); s.value = v ?? 0; return s; };
  const hz = list => list.map(v => [v, v ? v + ' Hz' : 'Off']); f.append(el('h2', { textContent: t.label })); field('label', 'Label', el('input', { value: t.label }));
  if (!t.derive) { field('channel', 'Channel', pick(study.names.map(n => [n, n]), t.channel)); field('ref', 'Minus', pick([['', 'Nothing'], ...study.names.map(n => [n, n])], t.ref ?? '')); }
  const volts = t.derive ? t.derive === 'sum' : study.channels.find(c => c.name === t.channel).unit === 'V';
  field('scale', 'Scale', pick([[0, 'Automatic'], ...(volts ? [1e-5, 2e-5, 5e-5, 1e-4, 2e-4, 5e-4, 1e-3, 2e-3, .01, .1, 1].map(v => [v, v < 1e-3 ? `±${+(v * 1e6).toFixed(0)} µV` : `±${+(v * 1e3).toFixed(0)} mV`]) : [1, 2, 5, 10, 50].map(v => [v, '±' + v]))], t.scale ?? 0));
  if (t.derive !== 'phase') { field('hp', 'High-pass', pick(hz([0, .1, .3, .5, 1, 5, 10]), t.hp ?? 0)); field('lp', 'Low-pass', pick(hz([0, 5, 15, 30, 35, 70, 100]), t.lp ?? 0)); field('notch', 'Mains filter', pick(hz([0, 50, 60]), t.notch ?? 0)); }
  if (!t.derive && study.names.includes('ECG') && t.channel !== 'ECG') field('ecg_free', 'Remove ECG artifact', el('input', { type: 'checkbox', checked: !!t.ecg_free }));
  f.append(el('div', { className: 'row' }, el('button', { textContent: 'Apply', value: 'ok', className: 'main' }), el('button', { textContent: 'Remove trace', value: 'remove' }), el('button', { textContent: 'Cancel', value: '' })));
  d.replaceChildren(f); d.returnValue = ''; d.onclose = () => {
    if (d.returnValue === 'remove' && pane.montage.length > 1) pane.montage.splice(i, 1);
    else if (d.returnValue === 'ok') { for (const [k, e] of Object.entries(inputs)) t[k] = k === 'ecg_free' ? e.checked : ['scale', 'hp', 'lp', 'notch'].includes(k) ? +e.value : e.value; }
    else return; pane.changed();
  }; d.showModal();
}

// --- study -----------------------------------------------------------------
const openStudy = guard(async id => {
  study = await api('studies/' + id); study.names = study.channels.map(c => c.name); at = 0; selected = null; following = !!study.recording; lastChart = Date.now();
  $('home').hidden = true; $('study').hidden = false; $('who').textContent = study.patient.name || study.patient.id || study.id;
  const mine = store.get('scorer', 'Scorer 1'); $('scorer').value = study.scorers.includes(mine) || !study.scorers.length ? mine : study.scorers.find(s => s !== 'Auto') ?? mine;
  $('scorers').replaceChildren(...study.scorers.map(s => el('option', { value: s }))); scoring = { stages: {}, events: [] }; trends = {};
  loadSpace(store.get('space', 0)); await loadScoring(); await loadTrends(); clearInterval(timer); if (study.recording) timer = setInterval(guard(live), 1000);
});
const scorer = () => encodeURIComponent($('scorer').value.trim() || 'Scorer 1');
async function loadScoring() { scoring = await api(`studies/${study.id}/scoring/${scorer()}`); await loadStats(); drawAll(); }
async function loadStats() { stats = await api(`studies/${study.id}/stats/${scorer()}?rule=${$('rule').value}`); panel(); }
async function loadTrends() { trends = await api(`studies/${study.id}/trends`); overview(); }
// Changes are sent one after the other, so that quick typing keeps its order.
let queue = Promise.resolve();
const change = data => queue = queue.then(() => send(data));
const send = guard(async data => { try { scoring = await api(`studies/${study.id}/scoring/${scorer()}`, data); await loadStats(); } catch (e) { scoring = await api(`studies/${study.id}/scoring/${scorer()}`); throw e; } finally { drawAll(); } });
function drawAll() { panes.forEach(p => p.draw()); overview(); head(); }
function head() {
  $('clock').textContent = following ? 'Live ' + clock(study.seconds) : `Epoch ${at / EPOCH + 1} of ${Math.max(1, study.epochs)} · ${clock(at)}`;
  const now = scoring.stages[at / EPOCH]; $('stages').replaceChildren(...STAGES.map(([s, k]) => el('button', { textContent: s === 'U' ? '?' : s, title: 'Key ' + k, className: now === s ? 'on' : '', onclick: () => stage(s) })));
  const r = study.recording; $('stop').hidden = !r; $('live').textContent = r ? `${r.state} · ${length(study.seconds)}` + (r.lost ? ` · ${(r.lost / study.rate).toFixed(1)} s lost` : '') : length(study.seconds); $('live').className = r && r.state !== 'Recording' ? 'bad' : '';
}
function refresh() { head(); overview(); panes.forEach(p => guard(() => p.load())()); if (tab === 'Loops' || tab === 'Results') panel(); }
function go(t) { following = false; const last = Math.max(0, Math.ceil(study.seconds / EPOCH) - 1) * EPOCH; at = Math.max(0, Math.min(last, Math.floor(t / EPOCH) * EPOCH)); refresh(); }
async function stage(s) { const epoch = at / EPOCH; if (following) return toast('Leave the live view (left arrow) to score an epoch.'); if (s !== 'U' && at + EPOCH < study.seconds) go(at + EPOCH); await change({ op: 'stage', epoch, stage: s }); }
async function live() {
  const before = study.epochs, s = await api('studies/' + study.id); Object.assign(study, s); if (!study.recording) { clearInterval(timer); following = false; }
  if (following) refresh(); else head(); if (study.epochs !== before) { await loadTrends(); await loadStats(); }
  const v = await api(`studies/${study.id}/signals?start=${Math.max(0, study.seconds - 5)}&seconds=5&traces=${encodeURIComponent(JSON.stringify(['SpO2', 'Pulse'].filter(n => study.names.includes(n)).map(channel => ({ channel }))))}`);
  const [o, p] = v.traces.map(b => [...new Float32Array(Uint8Array.from(atob(b), c => c.charCodeAt(0)).buffer)].filter(isFinite).at(-1)), a = alarms(), bad = [];
  if (o < a.spo2) bad.push(`SpO2 ${o.toFixed(0)} %`); if (p < a.low || p > a.high) bad.push(`Pulse ${p.toFixed(0)}`); $('alarm').hidden = !bad.length; $('alarm').textContent = 'Limit passed: ' + bad.join(', '); if (bad.length && a.sound) beep();
  if (a.every && Date.now() - lastChart > a.every * 60000 && !$('dialog').open) { lastChart = Date.now(); observe(); }
}
const alarms = () => store.get('alarms', { spo2: 85, low: 40, high: 130, sound: true, every: 0 });
let audio; function beep() { audio ??= new AudioContext(); const o = audio.createOscillator(), g = audio.createGain(); g.gain.value = .15; o.connect(g).connect(audio.destination); o.frequency.value = 880; o.start(); o.stop(audio.currentTime + .25); }
const nowTime = () => following ? Math.max(0, study.seconds - .1) : at;
function observe() {
  const d = $('dialog'), pos = el('select', {}, ...['', 'Supine', 'Left', 'Right', 'Prone', 'Upright'].map(v => el('option', { value: v, textContent: v || 'Unchanged' }))), snore = el('select', {}, ...['', 'none', 'light', 'moderate', 'loud'].map(v => el('option', { value: v, textContent: v || 'Not noted' }))), cm = el('input', { type: 'number', min: 0, max: 40, step: .5 }), text = el('input'), t = nowTime();
  d.replaceChildren(el('form', { method: 'dialog' }, el('h2', { textContent: `Observation at ${clock(t)}` }), el('label', {}, 'Body position', pos), el('label', {}, 'Pressure, cmH2O', cm), el('label', {}, 'Snoring', snore), el('label', {}, 'Comment', text), el('div', { className: 'row' }, el('button', { textContent: 'Save', value: 'ok', className: 'main' }), el('button', { textContent: 'Cancel', value: '' }))));
  d.returnValue = ''; d.onclose = () => { if (d.returnValue !== 'ok') return; const event = { type: 'chart', start: t, duration: 0 }; if (pos.value) event.position = pos.value; if (snore.value) event.snoring = snore.value; if (cm.value) event.pressure = +cm.value; if (text.value) event.text = text.value; change({ op: 'add', event }); }; d.showModal();
}

// --- overview --------------------------------------------------------------
function overview() {
  const c = $('overview'), W = c.clientWidth, H = c.clientHeight, d = devicePixelRatio || 1; if (!W || !study) return; c.width = W * d; c.height = H * d; const g = c.getContext('2d'); g.scale(d, d);
  const L = 92, total = Math.max(EPOCH, study.seconds), X = t => L + t / total * (W - L - 8), ink = css('--muted'), hh = H * .42; g.font = '11px Segoe UI, sans-serif'; g.fillStyle = ink; g.strokeStyle = css('--line');
  const levels = ['W', 'R', 'N1', 'N2', 'N3'], y = s => 10 + levels.indexOf(s) * (hh - 14) / 4; levels.forEach(s => { g.fillText(s, 66, y(s) + 4); g.beginPath(); g.moveTo(L, y(s)); g.lineTo(W, y(s)); g.stroke(); });
  g.strokeStyle = css('--accent'); g.lineWidth = 1.5; g.beginPath(); let pen = false; for (let i = 0; i * EPOCH < study.seconds; i++) { const s = scoring.stages[i]; if (!s || s === 'U') { pen = false; continue; } pen ? g.lineTo(X(i * EPOCH), y(s)) : g.moveTo(X(i * EPOCH), y(s)); g.lineTo(X((i + 1) * EPOCH), y(s)); pen = true; } g.stroke();
  const lanes = [['respiratory', 'Breathing', '--resp'], ['oximetry', 'Oxygen fall', '--oxy'], ['arousal', 'Arousal', '--arousal'], ['limb', 'Limb', '--limb'], ['note', 'Notes', '--note']], lh = (H * .3) / 5;
  lanes.forEach(([k, label, col], i) => { const ly = hh + i * lh; g.fillStyle = ink; g.fillText(label, 6, ly + lh * .8); g.fillStyle = css(col).slice(0, 7); for (const e of scoring.events) if (config.events[e.type][1] === k) g.fillRect(X(e.start), ly + 2, Math.max(1.5, e.duration / total * (W - L)), lh - 3); });
  const top = hh + 5 * lh + 4, sh = H - top - 14, low = trends.spo2_low ?? [], floor = Math.min(80, ...low.filter(v => v !== null)); g.fillStyle = ink; g.fillText('SpO2', 6, top + 12); g.fillText('100', 66, top + 8); g.fillText(floor.toFixed(0), 66, top + sh);
  g.strokeStyle = css('--trace'); g.lineWidth = 1.2; g.beginPath(); pen = false; low.forEach((v, i) => { if (v === null) { pen = false; return; } const p = [X((i + .5) * EPOCH), top + (100 - v) / (100 - floor) * sh]; pen ? g.lineTo(...p) : g.moveTo(...p); pen = true; }); g.stroke();
  g.fillStyle = ink; const step = total > 14400 ? 3600 : total > 3600 ? 1800 : 600; for (let t = 0; t < total; t += step) g.fillText(clock(t).slice(0, 5), X(t), H - 2);
  for (const [k, label] of [['lights_off', 'Lights off'], ['lights_on', 'Lights on']]) if (scoring[k] != null) { g.strokeStyle = css('--warn'); g.beginPath(); g.moveTo(X(scoring[k]), 0); g.lineTo(X(scoring[k]), H - 14); g.stroke(); g.fillStyle = css('--warn'); g.fillText(label, X(scoring[k]) + 3, 10); }
  g.strokeStyle = css('--ink'); g.lineWidth = 2; const a = X(following ? study.seconds : at); g.strokeRect(a, 1, Math.max(3, EPOCH / total * (W - L)), H - 15); c.onclick = e => { if (e.offsetX > L) go((e.offsetX - L) / (W - L - 8) * total); };
}

// --- side panel ------------------------------------------------------------
const table = rows => el('table', {}, el('tbody', {}, ...rows.map(([a, b]) => el('tr', {}, el('td', { textContent: a }), el('td', { textContent: b })))));
const tabs = {
  Leads: p => LEADS.show(p, study),
  Results(p) {
    if (!stats) return; const s = stats.sleep, c = stats.counts, o = stats.oxygen, e = at / EPOCH;
    p.append(el('h2', { textContent: 'This epoch' }), table([['SpO2 mean / low', `${trends.spo2?.[e] ?? '–'} / ${trends.spo2_low?.[e] ?? '–'} %`], ['Pulse', `${trends.pulse?.[e] ?? '–'} bpm`], ['Breaths', `${trends.breaths?.[e] ?? '–'} /min`]]),
      el('h2', { textContent: 'Sleep' }), table([['Not scored', stats.unscored + ' epochs'], ['Time in bed', num(s.tib_min) + ' min'], ['Total sleep time', num(s.tst_min) + ' min'], ['Efficiency', num(s.sleep_efficiency_pct) + ' %'], ['Sleep latency', num(s.sleep_latency_min) + ' min'], ['REM latency', num(s.rem_latency_min) + ' min'], ['Wake after onset', num(s.waso_min) + ' min'], ...['N1', 'N2', 'N3', 'R'].map(k => [k, `${num(s.stage_minutes[k])} min · ${num(s.stage_percentages[k], 0)} %`])]),
      el('h2', { textContent: 'Breathing' }), el('p', { className: 'muted', textContent: stats.rule_text }), table([['AHI', num(stats.ahi) + ' /h'], ['RDI', num(stats.rdi) + ' /h'], ['AHI REM / NREM', `${num(stats.ahi_rem)} / ${num(stats.ahi_nrem)}`], ['AHI supine', num(stats.ahi_supine)], ['Obstructive / central / mixed', `${c.obstructive} / ${c.central} / ${c.mixed}`], ['Hypopneas counted / scored', `${c.hypopnea_counted} / ${c.hypopnea}`], ['Longest event', num(stats.longest_event_s, 0) + ' s']]),
      el('h2', { textContent: 'Oxygen' }), table([['Mean / lowest', `${num(o.mean)} / ${num(o.low, 0)} %`], ['Below 90 %', num(o.below_90_min) + ' min'], ['ODI 3 % / 4 %', `${num(stats.odi3)} / ${num(stats.odi4)}`], ['Hypoxic burden (simplified)', num(o.hypoxic_burden) + ' % min/h']]),
      el('h2', { textContent: 'Other' }), table([['Arousal index', num(stats.arousal_index) + ' /h'], ['Limb / PLM index', `${num(stats.limb_index)} / ${num(stats.plm_index)}`]]));
    if (stats.titration.length) p.append(el('h2', { textContent: 'Treatment pressure' }), table(stats.titration.map(t => [`${t.pressure} cmH2O`, `${num(t.sleep_min, 0)} min · AHI ${num(t.ahi)}`])));
  },
  Events(p) {
    const f = el('select', { onchange: () => { store.set('filter', f.value); panel(); } }, el('option', { value: '', textContent: 'All events' }), ...Object.entries(config.events).map(([k, v]) => el('option', { value: k, textContent: v[0] }))); f.value = store.get('filter', '');
    const list = scoring.events.filter(e => !f.value || e.type === f.value); p.append(f, el('p', { className: 'muted', textContent: `${list.length} events` + (list.length > 500 ? ', first 500 shown' : '') }));
    p.append(el('table', {}, el('tbody', {}, ...list.slice(0, 500).map(e => { const b = el('button', { textContent: clock(e.start) }), r = el('tr', { className: 'go', onclick: () => { selected = e.id; go(e.start); drawAll(); } }, el('td', {}, b), el('td', { textContent: config.events[e.type][0] + (e.text ? ': ' + e.text : '') + (e.position ? ' ' + e.position : '') + (e.pressure != null ? ` ${e.pressure} cmH2O` : '') }), el('td', { textContent: num(e.duration, 0) + ' s' })); if (e.id === selected) r.style.background = css('--bg'); return r; }))));
  },
  Notes(p) {
    const b = (textContent, onclick) => el('button', { textContent, onclick }), a = alarms(), inp = (k, label, type = 'number') => { const i = el('input', { type, size: 5, onchange: () => { a[k] = type === 'checkbox' ? i.checked : +i.value; store.set('alarms', a); } }); type === 'checkbox' ? i.checked = a[k] : i.value = a[k]; i.style.width = type === 'checkbox' ? '' : '80px'; return el('tr', {}, el('td', { textContent: label }), el('td', {}, i)); };
    p.append(el('h2', { textContent: 'Mark this time' }), el('div', { className: 'row' }, b('Lights off', () => change({ op: 'lights', lights_off: nowTime() })), b('Lights on', () => change({ op: 'lights', lights_on: nowTime() })), b('Clear lights', () => change({ op: 'lights', lights_off: null, lights_on: null })), b('Observation…', observe), b('Note…', () => addEvent('note', nowTime(), 0))),
      el('h2', { textContent: 'Biocalibration' }), el('div', { className: 'row' }, ...['Eyes open', 'Eyes closed', 'Look left and right', 'Look up and down', 'Blink 5 times', 'Clench teeth', 'Snore', 'Hold breath', 'Breathe in and out', 'Move left foot', 'Move right foot'].map(t => b(t, () => change({ op: 'add', event: { type: 'biocal', start: nowTime(), duration: 0, text: t } })))),
      el('h2', { textContent: 'While recording' }), el('table', {}, el('tbody', {}, inp('spo2', 'Warn if SpO2 is below, %'), inp('low', 'Warn if pulse is below'), inp('high', 'Warn if pulse is above'), inp('sound', 'Sound', 'checkbox'), inp('every', 'Ask for an observation every, min (0 = never)'))), el('p', { className: 'muted', textContent: 'These warnings are a convenience. Do not rely on them to watch over a person.' }));
    if (Object.keys(study.impedance ?? {}).length) p.append(el('h2', { textContent: 'Electrodes at the start' }), table(Object.entries(study.impedance).map(([k, v]) => [k, v === null ? '–' : (v / 1000).toFixed(1) + ' kΩ'])));
  },
  Loops: guardPanel(async p => {
    const start = following ? Math.max(0, study.seconds - EPOCH) : at, flow = ['Pressure', 'Airflow'].find(n => study.names.includes(n)) ?? '', spec = [{ channel: flow, hp: .1, lp: 5 }, { channel: 'Thor', hp: .1, lp: 3 }, { channel: 'Abdo', hp: .1, lp: 3 }];
    const r = await api(`studies/${study.id}/signals?start=${start}&seconds=${EPOCH}&traces=${encodeURIComponent(JSON.stringify(spec))}`), [f, t, a] = r.traces.map(b => new Float32Array(Uint8Array.from(atob(b), c => c.charCodeAt(0)).buffer));
    let v = 0; const vol = f.map(x => v = v * .9995 + (x || 0) / r.rate), one = el('canvas'), two = el('canvas'); p.append(el('h2', { textContent: `Flow against volume (${flow || 'no flow channel'})` }), one, el('p', { className: 'muted', textContent: 'Volume is the sum of the flow signal, without units.' }), el('h2', { textContent: 'Chest against belly' }), two, el('p', { className: 'muted', textContent: 'A narrow line rising to the right: moving together. A wide loop or a falling line: out of step.' }));
    loop(one, vol, f); loop(two, a, t);
  }),
  Compare(p) {
    const other = el('select', {}, ...study.scorers.filter(s => s !== $('scorer').value).map(s => el('option', { value: s, textContent: s }))), out = el('div');
    p.append(el('div', { className: 'row' }, 'Compare with', other, el('button', { textContent: 'Compare', onclick: guard(async () => {
      if (!other.value) throw new Error('There is no second scoring yet.'); const c = await api(`studies/${study.id}/compare?a=${scorer()}&b=${encodeURIComponent(other.value)}`);
      out.replaceChildren(table([['Epochs scored by both', c.epochs], ['Agreement', c.agreement === null ? '–' : num(c.agreement * 100) + ' %'], ["Cohen's kappa", num(c.kappa, 2)], ...Object.entries(c.events).map(([k, v]) => [k[0].toUpperCase() + k.slice(1) + ' events', `${v.a} / ${v.b}, ${v.matched} overlap`])]), el('h2', { textContent: `Different epochs (${c.differences.length})` }), el('table', {}, el('tbody', {}, ...c.differences.slice(0, 300).map(d => el('tr', { className: 'go', onclick: () => go(d.epoch * EPOCH) }, el('td', {}, el('button', { textContent: 'Epoch ' + (d.epoch + 1) })), el('td', { textContent: `${d.a} / ${d.b}` }))))));
    }) })), el('div', { className: 'row', style: 'margin-top:8px' }, el('button', { textContent: 'Copy the draft into my empty scoring', onclick: guard(async () => { await api(`studies/${study.id}/copy`, { from: 'Auto', to: $('scorer').value.trim() }); await loadScoring(); toast('Copied. Check every epoch and event.'); }) })), out);
  },
  Split(p) {
    const w = store.get('split', { sleep_min: 120, rem_min: 0, ahi: 40, spo2_low: 0 }), names = { sleep_min: 'Sleep, at least (min)', rem_min: 'REM, at least (min)', ahi: 'AHI, at least', spo2_low: 'Lowest SpO2, at most (0 = ignore)' }, out = el('div');
    p.append(el('p', { className: 'muted', textContent: 'Checks your criteria for starting treatment during the night against the current scoring. Set them to the rules of your laboratory.' }), el('table', {}, el('tbody', {}, ...Object.entries(names).map(([k, t]) => { const i = el('input', { type: 'number', value: w[k], onchange: () => { w[k] = +i.value; store.set('split', w); } }); i.style.width = '80px'; return el('tr', {}, el('td', { textContent: t }), el('td', {}, i)); }))), el('button', { textContent: 'Check now', onclick: guard(async () => {
      const q = Object.entries(w).filter(([, v]) => v > 0).map(([k, v]) => `${k}=${v}`).join('&'), r = await api(`studies/${study.id}/split/${scorer()}?rule=${$('rule').value}&${q}`);
      out.replaceChildren(el('h2', { textContent: r.met ? 'All criteria are met' : 'Criteria are not met' }), table(Object.entries(r.checks).map(([k, c]) => [names[k].split(',')[0], `${c.met ? '✓' : '✗'} ${num(c.value)}`])));
    }) }), out);
  },
  Keys(p) { p.append(table([['Previous / next epoch', '← →'], ['First / last epoch', 'Home End'], ...STAGES.map(([s, k]) => [s === 'U' ? 'Clear stage' : 'Stage ' + s, k]), ['Mark an event', 'drag, then its key'], ...Object.values(config.events).filter(v => v[2]).map(v => [v[0], v[2]]), ['Change an event', 'drag its edge'], ['Delete the selected event', 'Del'], ['Undo', 'Ctrl Z']])); },
};
function guardPanel(f) { return p => { f(p).catch(e => p.append(el('p', { textContent: e.message }))); }; }
function loop(c, x, y) { const d = devicePixelRatio || 1, W = c.clientWidth, H = c.clientHeight; c.width = W * d; c.height = H * d; const g = c.getContext('2d'); g.scale(d, d); const fit = (v, n) => { let a = Infinity, b = -Infinity; for (const q of v) if (q === q) { a = Math.min(a, q); b = Math.max(b, q); } return q => 8 + (q - a) / ((b - a) || 1) * (n - 16); }, X = fit(x, W), Y = fit(y, H); g.strokeStyle = css('--trace'); g.beginPath(); for (let i = 0; i < x.length; i += 4) if (x[i] === x[i] && y[i] === y[i]) g.lineTo(X(x[i]), H - Y(y[i])); g.stroke(); }
function panel() { $('tabs').replaceChildren(...Object.keys(tabs).map(t => el('button', { textContent: t, className: t === tab ? 'on' : '', onclick: () => { tab = t; panel(); } }))); const p = el('div', { id: 'panel' }), y = $('panel').scrollTop; $('panel').replaceWith(p); tabs[tab](p); p.scrollTop = y; }

// --- commands --------------------------------------------------------------
const files = (name, q = '') => `/files/${study.id}/${scorer()}/${name}?rule=${$('rule').value}${q}`;
$('back').onclick = home; $('prev').onclick = () => go(at0() - EPOCH); $('next').onclick = () => go(at + EPOCH); const at0 = () => following ? Math.floor(study.seconds / EPOCH) * EPOCH : at;
$('scorer').onchange = guard(async () => { store.set('scorer', $('scorer').value.trim()); selected = null; await loadScoring(); }); $('rule').onchange = guard(loadStats);
$('report').onclick = () => open(files('report.html')); $('csv').onclick = () => location.assign(files('events.csv')); $('edf').onclick = () => location.assign(files('study.edf')); $('edfx').onclick = () => location.assign(files('study.edf', '&anonymous=1'));
$('auto').onclick = guard(async () => { toast('Scoring a draft…'); await api(`studies/${study.id}/analyze`, {}); if (!study.scorers.includes('Auto')) study.scorers.push('Auto'); $('scorer').value = 'Auto'; await loadScoring(); toast('This is a draft under the name "Auto". It needs to be checked by a person.'); });
$('stop').onclick = guard(async () => { if (study.live) return finishLive(study, 'Go on'); if (!confirm('Stop the recording?')) return; await api('stop', {}); clearInterval(timer); await openStudy(study.id); });
$('live').onclick = () => { if (study.recording) { following = true; refresh(); } }; $('live').title = 'Click to follow the recording';
addEventListener('keydown', e => {
  if (!study || $('dialog').open || /INPUT|SELECT|TEXTAREA/.test(e.target.tagName)) return; const k = e.key.toLowerCase();
  if (e.ctrlKey && k === 'z') { e.preventDefault(); return change({ op: 'undo' }); } if (e.ctrlKey || e.altKey || e.metaKey) return;
  if (menuKeys) { const hit = Object.entries(config.events).find(([, v]) => v[2] === k); if (hit) { const make = menuKeys; menuClose = null; hideMenu(); e.preventDefault(); return make(hit[0]); } if (k === 'escape') hideMenu(); return; }
  const s = STAGES.find(([, key]) => key === k); if (s) return stage(s[0]);
  if (k === 'arrowleft') go(at0() - EPOCH); else if (k === 'arrowright') go(at + EPOCH); else if (k === 'home') go(0); else if (k === 'end') go(study.seconds); else if (k === 'delete' && selected !== null) { const id = selected; selected = null; change({ op: 'delete', id }); } else return; e.preventDefault();
});
addEventListener('pointerdown', e => { if (!$('menu').hidden && !$('menu').contains(e.target)) hideMenu(); }, true); addEventListener('resize', () => { if (study) drawAll(); });
guard(async () => { await home(); $('rule').replaceChildren(...Object.entries(config.rules).map(([k, v]) => el('option', { value: k, textContent: k.toUpperCase(), title: v }))); const q = new URLSearchParams(location.search), open = q.get('study') ?? config.recording; history.replaceState(null, '', '/'); if (q.has('live')) await goLive(q.get('live')); else if (open) openStudy(open); })();
