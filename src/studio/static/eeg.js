'use strict';
const $ = id => document.getElementById(id);
const el = (tag, props = {}, ...kids) => { const e = Object.assign(document.createElement(tag), props); e.append(...kids); return e; };
const css = name => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
const store = { get: (k, d) => { try { return JSON.parse(localStorage.getItem(k)) ?? d; } catch { return d; } }, set: (k, v) => localStorage.setItem(k, JSON.stringify(v)) };
const id = new URLSearchParams(location.search).get('study'), base = `studies/${encodeURIComponent(id)}/eeg`;
const SENS = [1, 2, 3, 5, 7, 10, 15, 20, 30, 50, 70, 100, 200], MM = 96 / 25.4;
let study, config, review, views = [], active, synced = true, tab = 'Events', region = null, cursor = 0, following = false, playing = null, sequence = null, toastTimer, filter = 'all', hv = null, queue = Promise.resolve();

async function api(path, data) {
  const r = await fetch('/api/' + path, data === undefined ? {} : { method: 'POST', headers: { 'X-Studio': '1' }, body: JSON.stringify(data) });
  const body = await r.json(); if (!r.ok) throw new Error(body.error); return body;
}
function toast(text) { $('toast').textContent = text; $('toast').hidden = false; clearTimeout(toastTimer); toastTimer = setTimeout(() => $('toast').hidden = true, 5000); }
const guard = f => async (...a) => { try { return await f(...a); } catch (e) { toast(e.message); } };
const clock = (s, ms) => new Date(new Date(study.start).getTime() + s * 1000).toTimeString().slice(0, 8) + (ms ? '.' + String(Math.floor(s * 1000) % 1000).padStart(3, '0') : '');
const span = s => s < 60 ? `${+s.toFixed(2)} s` : `${Math.floor(s / 60)} min ${Math.round(s % 60)} s`;
const color = e => e.kind === 'seizure' ? '#b3261e' : config.categories[e.category] || (e.kind === 'bookmark' ? '#8a63d2' : '#5a5954');
const montages = () => ({ ...config.builtin, ...config.montages });
const select = (values, value, change, label) => { const s = el('select', { onchange: () => change(s.value) }, ...values.map(v => { const [k, t] = Array.isArray(v) ? v : [v, v]; return el('option', { value: k, textContent: t }); })); s.value = value; if (label) s.ariaLabel = label; return s; };

// Changes go to the server one after the other, so that none is lost.
const change = data => queue = queue.then(guard(async () => { setReview(await api(base, data)); }));
function setReview(r) { review = r; views.forEach(v => v.draw()); drawOverview(); if (['Events', 'Report'].includes(tab)) panel(); }

// --- views -----------------------------------------------------------------
class View {
  constructor(s) {
    Object.assign(this, { at: 0, seconds: 10, montage: 'Longitudinal bipolar', sens: 7, hp: .5, lp: 70, notch: 50, dc: true, only: null, picked: new Set(), own: {}, serial: 0 }, s);
    if (!montages()[this.montage]) this.montage = 'Longitudinal bipolar';
    this.bar = el('div', { className: 'bar' }); this.labels = el('div', { className: 'labels' }); this.canvas = el('canvas'); this.readout = el('div', { className: 'readout' });
    this.box = el('div', { className: 'view' }, this.bar, el('div', { className: 'traces' }, this.labels, this.canvas), this.readout);
    this.box.addEventListener('pointerdown', () => activate(this), true);
    const c = this.canvas; c.onpointerdown = e => this.down(e); c.onpointermove = e => this.move(e); c.onpointerup = e => this.up(e); c.onpointercancel = () => { this.drag = null; this.draw(); };
    c.oncontextmenu = e => { e.preventDefault(); if (!region) cursor = this.time(e); menu(e); };
    c.addEventListener('wheel', e => { // zooms while live, and with Ctrl or a pinch; otherwise it turns pages
      e.preventDefault(); if (!following && !e.ctrlKey) return go(this.at + Math.sign(e.deltaY) * this.seconds, this);
      if (Math.sign(e.deltaY) !== Math.sign(this.turn)) this.turn = 0; this.turn += e.deltaMode ? e.deltaY * 33 : e.deltaY; if (Math.abs(this.turn) < 50) return; zoom(this, Math.sign(this.turn), e); this.turn = 0; }, { passive: false });
    this.load = guard(this.load.bind(this)); this.controls();
  }
  get traces() {
    return (this.draft ?? montages()[this.montage]).map((t, key) => ({ ...t, key })).filter(t => !t.hide && (!this.only || this.only.has(t.key)))
      .map(t => { const o = { ...t, ...this.own[t.key] }; const heart = o.group === 'ECG'; return { ...o, hp: +(o.hp ?? this.hp), lp: +(o.lp ?? this.lp), notch: +(o.notch ?? this.notch), sens: +(o.sens ?? (heart ? 100 : this.sens)), dc: this.dc }; });
  }
  controls() {
    const set = (k, reload = true) => v => { this[k] = k === 'montage' ? v : +v; if (k === 'montage') { this.own = {}; this.only = null; this.draft = null; this.picked.clear(); if (tab === 'Montage') panel(); } if (k === 'at') return; save(); this.controls(); reload ? this.load() : this.draw(); };
    const number = (k, options) => { const i = el('input', { type: 'number', step: 'any', min: 0, value: this[k], onchange: () => { if (i.value !== '' && +i.value >= 0) set(k)(i.value); } }); i.setAttribute('list', options); return i; };
    const names = Object.keys(montages()), step = d => set('montage')(names[(names.indexOf(this.montage) + d + names.length) % names.length]);
    this.bar.replaceChildren(el('span', { className: 'group' }, el('button', { textContent: '‹', title: 'Previous montage', onclick: () => step(-1) }), select(names, this.montage, set('montage'), 'Montage'), el('button', { textContent: '›', title: 'Next montage', onclick: () => step(1) })),
      el('label', {}, 'Page ', select(LENGTHS.map(t => [t, t + ' s']), this.seconds, v => { this.seconds = +v; save(); following ? this.load() : go(this.at, this); })),
      el('label', {}, 'µV/mm ', select([...new Set([...SENS, this.sens])].sort((a, b) => a - b), this.sens, v => { this.sens = +v; save(); if (!this.live) this.load(); })),
      el('label', {}, 'High-pass ', number('hp', 'hps'), ' Hz'), el('label', {}, 'Low-pass ', number('lp', 'lps'), ' Hz'),
      el('label', {}, 'Notch ', select([[0, 'Off'], [50, '50 Hz'], [60, '60 Hz']], this.notch, set('notch'))),
      ...(this.only ? [el('button', { textContent: 'Show all', onclick: () => { this.only = null; this.controls(); this.load(); } })] : []));
  }
  // --- live: new samples join a buffer; finished stretches are kept as pictures (tiles) that only move ---
  turn = 0;
  get smooth() { return following && this.seconds * study.rate <= 40000; }
  async stream() {
    const spec = this.traces.map(t => ({ ...t, dc: false })), rate = study.rate, L = this.live = { spec, rate, size: Math.ceil((this.seconds + 20) * rate), first: 0, end: 0, tiles: new Map(), key: '' };
    L.buf = spec.map(() => new Float32Array(L.size).fill(NaN)); L.end = L.first = Math.max(0, Math.floor((study.seconds - this.seconds - 3) * rate));
    while (this.live === L) {
      const began = performance.now(); let wait = 150;
      try {
        // The last two seconds are read again, because the filters still improve them.
        const from = Math.max(L.first, L.end - 2 * rate), ahead = L.end === L.first ? this.seconds + 5 : (L.end - from) / rate + 1.5;
        const r = await api(base + '/page', { traces: spec, start: (from + .25) / rate, seconds: ahead + .25 / rate, full: true }); if (this.live !== L) return;
        const upto = Math.min(Math.floor(r.available * rate + .5), from + Math.floor(ahead * rate)); if (upto > from) this.take(L, r.traces, from, upto);
      } catch { wait = 1000; }
      await new Promise(done => setTimeout(done, Math.max(20, wait - (performance.now() - began))));
    }
  }
  take(L, traces, from, upto) {
    const drop = upto - L.first - L.size; if (drop > 0) { const cut = Math.min(L.size, drop + 5 * L.rate); for (const b of L.buf) { b.copyWithin(0, cut); b.fill(NaN, L.size - cut); } L.first += cut; }
    const at = from - L.first, fresh = L.end === from && !this.data?.live;
    traces.forEach((b, i) => { const x = new Float32Array(Uint8Array.from(atob(b), c => c.charCodeAt(0)).buffer, 0, upto - from); L.buf[i].set(at < 0 ? x.subarray(-at) : x, Math.max(0, at)); });
    L.end = Math.max(L.end, upto); for (const [j, t] of L.tiles) if (t.to >= from / L.rate) L.tiles.delete(j);
    // Without a high-pass filter the offset of each trace is removed here, and again only when it has drifted.
    L.off ??= L.spec.map(() => 0); L.spec.forEach((t, i) => { if (t.hp) return; const x = L.buf[i].subarray(Math.max(0, L.end - L.first - Math.floor(this.seconds * L.rate)), L.end - L.first); let sum = 0, n = 0; for (const v of x) if (v === v) { sum += v; n++; } const mean = n ? sum / n : 0; if (Math.abs(mean - L.off[i]) * 1e6 / t.sens * MM > 15) { L.off[i] = mean; L.tiles.clear(); } });
    if (fresh || this.data?.source !== L) { const seconds = this.seconds; this.data = { live: true, source: L, start: this.at, seconds, rate: L.rate, spec: L.spec, get traces() { const a = Math.round(this.start * L.rate) - L.first, n = Math.floor(seconds * L.rate); return L.buf.map((b, i) => b.slice(Math.max(0, a), Math.max(0, a + n)).map(v => v - L.off[i])); } }; this.draw(); this.names(); }
  }
  tiles(g, W, H, d) {
    const L = this.data.source, { y } = this.rows(), spec = L.spec.map(t => ({ ...t, sens: this.own[t.key]?.sens ?? (t.group === 'ECG' ? t.sens : this.sens) })), key = [W, H, d, this.sens, this.seconds, css('--trace')].join(); if (key !== L.key) { L.key = key; L.tiles.clear(); }
    const wide = Math.max(8, Math.round(W * d / 10)), T = wide / (W * d) * this.seconds, first = Math.floor(this.at / T), x0 = Math.round((first * T - this.at) / this.seconds * W * d);
    g.save(); g.beginPath(); g.rect(0, 0, Math.max(0, (head.at - this.at) / this.seconds * W), H); g.clip(); g.setTransform(1, 0, 0, 1, 0, 0);
    for (let j = first, x = x0; x < W * d; j++, x += wide) {
      let t = L.tiles.get(j);
      if (!t) { const c = el('canvas', { width: wide, height: H * d }), k = c.getContext('2d'); k.scale(d, d); const a = Math.max(0, Math.floor(j * T * L.rate) - 1 - L.first), b = Math.min(L.end - L.first, Math.ceil((j + 1) * T * L.rate) + 2 - L.first);
        L.buf.forEach((v, i) => trace(k, v, a, b, n => ((n + L.first) / L.rate - j * T) / this.seconds * W, y[i], spec[i], L.off[i])); L.tiles.set(j, t = { c, to: (j + 1) * T }); }
      g.drawImage(t.c, x, 0);
    }
    for (const j of L.tiles.keys()) if (j < first - 1) L.tiles.delete(j); g.restore();
  }
  async load() {
    if (this.smooth) { this.stream(); startLive(); return; }
    this.live = null; const serial = ++this.serial, start = this.at, seconds = this.seconds, traces = this.traces;
    const r = await api(base + '/page', { start, seconds, traces }); if (serial !== this.serial) return;
    this.data = { start, seconds, rate: r.rate, spec: traces, traces: r.traces.map(b => new Float32Array(Uint8Array.from(atob(b), c => c.charCodeAt(0)).buffer)) };
    this.draw(); this.names();
  }
  rows() { // vertical centre of each trace; an overlaid trace shares the row of the one before
    const H = this.canvas.clientHeight, spec = this.data?.spec ?? []; let n = 0; const row = spec.map((t, i) => t.overlay && i ? n - 1 : n++);
    return { h: H / n, y: row.map(k => (k + .5) * H / n), row };
  }
  names() {
    const { h, row } = this.rows();
    this.labels.replaceChildren(...this.data.spec.filter((t, i) => !(t.overlay && i)).map(t => {
      const over = this.data.spec.filter((_, i) => row[i] === row[this.data.spec.indexOf(t)]).map(x => x.label).join(' + ');
      const b = el('button', { className: 'label' + (this.own[t.key] ? ' changed' : '') + (this.picked.has(t.key) ? ' picked' : ''), textContent: over, title: 'Click for settings; Ctrl+click to choose several' });
      b.style.height = h + 'px'; b.disabled = t.a === 'gap'; b.style.visibility = b.disabled ? 'hidden' : '';
      b.onclick = e => { if (e.ctrlKey || e.shiftKey) { this.picked.has(t.key) ? this.picked.delete(t.key) : this.picked.add(t.key); this.names(); } else traceDialog(this, t); };
      b.oncontextmenu = e => { e.preventDefault(); if (!this.picked.size) this.picked.add(t.key); traceMenu(this, e); };
      return b;
    }));
  }
  draw() {
    const c = this.canvas, W = c.clientWidth, H = c.clientHeight, d = devicePixelRatio || 1; if (!W || !this.data) return;
    const pw = Math.round(W * d), ph = Math.round(H * d); if (c.width !== pw || c.height !== ph) { c.width = pw; c.height = ph; } const g = c.getContext('2d'); g.setTransform(d, 0, 0, d, 0, 0); g.fillStyle = css('--card'); g.fillRect(0, 0, W, H);
    const live = this.data.live, traces = live ? [] : this.data.traces, { start, seconds, rate, spec } = this.data, { y } = this.rows(), X = t => (t - start) / seconds * W; this.X = X;
    g.strokeStyle = css('--line'); g.lineWidth = 1; const tick = seconds <= 2 ? .2 : seconds <= 30 ? 1 : seconds <= 60 ? 5 : 30;
    for (let k = Math.ceil(start / tick); k * tick < start + seconds; k++) { g.beginPath(); g.moveTo(X(k * tick), 0); g.lineTo(X(k * tick), H); g.stroke(); }
    for (const [list, fill] of [[review.kept, '#1b8a5f22'], [review.deleted, '#80808055']]) for (const [a, b] of list) if (b > start && a < start + seconds) { g.fillStyle = fill; g.fillRect(X(a), 0, X(b) - X(a), H); }
    if (region) { g.fillStyle = '#2a78d633'; g.fillRect(X(region[0]), 0, X(region[1]) - X(region[0]), H); }
    if (live) this.tiles(g, W, H, d); else traces.forEach((x, i) => trace(g, x, 0, x.length, j => j / rate / seconds * W, y[i], spec[i], 0));
    this.flags = []; g.font = '12px Segoe UI, sans-serif'; const used = [];
    for (const e of review.events) {
      if (e.start + e.duration < start || e.start > start + seconds) continue;
      const x = X(e.start), w = g.measureText(e.text).width + 10; let line = 0; while (used[line] > x) line++; used[line] = x + w; g.fillStyle = color(e);
      if (e.duration) { g.globalAlpha = .13; const only = e.channels.length ? spec.map((t, i) => e.channels.includes(t.label) ? y[i] : null).filter(v => v !== null) : null; const h = this.rows().h;
        (only ?? [null]).forEach(v => g.fillRect(x, v === null ? 0 : v - h / 2, X(e.start + e.duration) - x, v === null ? H : h)); g.globalAlpha = 1; }
      g.fillRect(x, 0, 1.5, H); g.fillRect(x, line * 19, w, 18); g.fillStyle = '#fff'; g.fillText(e.text, x + 5, line * 19 + 13); this.flags.push({ e, x, w, y: line * 19 });
    }
    if (cursor >= start && cursor <= start + seconds) { g.strokeStyle = css('--accent'); g.setLineDash([4, 3]); g.beginPath(); g.moveTo(X(cursor), 0); g.lineTo(X(cursor), H); g.stroke(); g.setLineDash([]); }
    const u = 50 / this.sens * MM; g.strokeStyle = css('--ink'); g.fillStyle = css('--ink'); g.lineWidth = 2; g.beginPath(); g.moveTo(W - 14, H - 12); g.lineTo(W - 14, H - 12 - u); g.stroke(); g.textAlign = 'right'; g.fillText('50 µV', W - 20, H - 12); g.textAlign = 'left';
  }
  time(e) { const r = this.canvas.getBoundingClientRect(); return Math.max(0, Math.min(study.seconds, this.at + (e.clientX - r.left) / r.width * this.seconds)); }
  flag(e) { const r = this.canvas.getBoundingClientRect(), x = e.clientX - r.left, y = e.clientY - r.top; return this.flags?.findLast(f => x >= f.x - 2 && x <= f.x + f.w && y >= f.y && y < f.y + 19); }
  down(e) { if (e.button) return; $('menu').hidden = true; this.canvas.setPointerCapture(e.pointerId); const f = this.flag(e), t = this.time(e); this.drag = { from: t, x: e.clientX, flag: f, off: f ? t - f.e.start : 0 }; }
  move(e) {
    const t = this.time(e), d = this.drag;
    if (d && Math.abs(e.clientX - d.x) > 4) { d.moved = true; if (d.flag) d.flag.e.start = Math.max(0, t - d.off); else region = [Math.min(d.from, t), Math.max(d.from, t)]; this.draw(); }
    this.canvas.style.cursor = this.flag(e) ? 'grab' : 'crosshair'; this.measure(e, t);
  }
  measure(e, t) {
    if (!this.data) return; const r = this.canvas.getBoundingClientRect(), { y, h } = this.rows(), i = y.findIndex(v => Math.abs(v - (e.clientY - r.top)) <= h / 2); if (i < 0) return;
    if (!this.data?.spec[i]) return; const { start, rate, traces, spec } = this.data, value = traces[i][Math.floor((t - start) * rate)]; let text = `${clock(t, true)}   ${spec[i].label}   ${value === undefined || Number.isNaN(value) ? 'no signal' : (value * 1e6).toFixed(1) + ' µV'}`;
    if (region) { const part = traces[i].slice(Math.max(0, Math.floor((region[0] - start) * rate)), Math.max(0, Math.ceil((region[1] - start) * rate))).filter(v => !Number.isNaN(v)), s = region[1] - region[0];
      if (part.length) text += `   Selection ${span(s)} (${(1 / s).toFixed(1)} Hz), ${((part.reduce((a, b) => Math.max(a, b)) - part.reduce((a, b) => Math.min(a, b))) * 1e6).toFixed(0)} µV peak to peak`; }
    this.readout.textContent = text;
  }
  up(e) {
    const d = this.drag; this.drag = null; if (!d) return;
    if (d.flag) { if (d.moved) change({ op: 'update', id: d.flag.e.id, event: { start: d.flag.e.start } }); else annotation(d.flag.e); return; }
    if (d.moved) { menu(e); analysisSoon(); } else { region = null; cursor = d.from; views.forEach(v => v.draw()); analysisSoon(); }
  }
}
function trace(g, x, from, to, X, y, t, off) { // EEG negative up, ECG positive up
  const k = 1e6 / t.sens * MM * (t.group === 'ECG' ? -1 : 1); g.strokeStyle = t.color || (t.group === 'ECG' ? css('--bad') : css('--trace')); g.lineWidth = 1; g.beginPath(); let pen = false;
  for (let j = from; j < to; j++) { const v = x[j]; if (v !== v) { pen = false; continue; } pen ? g.lineTo(X(j), y + (v - off) * k) : g.moveTo(X(j), y + (v - off) * k); pen = true; } g.stroke();
}
// The live page ends LAG seconds behind the newest sample. Its speed adapts gently, so that uneven arrival is not seen.
const LAG = .5, head = { at: 0, last: 0, running: false, text: 0 };
function startLive() { if (!head.running) { head.running = true; head.last = 0; requestAnimationFrame(liveFrame); } }
function liveFrame(now) {
  const shown = views.filter(v => v.live && v.data?.source === v.live); if (!following || !views.some(v => v.live)) { head.running = false; return; }
  requestAnimationFrame(liveFrame); if (!shown.length) return;
  const newest = Math.min(...shown.map(v => v.live.end / v.live.rate)), goal = Math.max(0, newest - LAG), dt = head.last ? Math.min(.25, (now - head.last) / 1000) : 0, off = goal - head.at; head.last = now;
  if (Math.abs(off) > 2) head.at = goal; else head.at = Math.min(newest, head.at + dt * (1 + Math.max(-.9, Math.min(1, off * .5))));
  for (const v of shown) { v.at = v.data.start = Math.max(0, head.at - v.seconds); v.draw(); }
  if (now - head.text > 250) { head.text = now; $('clock').textContent = `${clock(head.at)}  (${span(Math.floor(head.at))})`; }
}
function activate(v) { active = v; views.forEach(x => x.box.classList.toggle('active', x === v && views.length > 1)); }
const save = () => store.set('eeg-views', views.map(({ montage, seconds, sens, hp, lp, notch }) => ({ montage, seconds, sens, hp, lp, notch })));
function layout() { $('views').replaceChildren(...views.map(v => v.box)); $('split').textContent = views.length > 1 ? 'Single view' : 'Split view'; $('sync').hidden = views.length < 2; $('sync').className = synced ? 'on' : ''; activate(views.includes(active) ? active : views[0]); views.forEach(v => v.load()); }

const LENGTHS = [1, 2, 5, 10, 15, 20, 30, 60, 120, 300];
// Change the page length by one step: while live the newest sample stays at the edge, otherwise the time under the pointer stays.
function zoom(view, step, e) {
  const length = step > 0 ? LENGTHS.find(s => s > view.seconds) : LENGTHS.findLast(s => s < view.seconds); if (!length) return;
  const r = view.canvas.getBoundingClientRect(), f = (e.clientX - r.left) / r.width, t = view.at + f * view.seconds;
  for (const v of synced ? views : [view]) { v.seconds = length; v.controls(); if (following) v.load(); } save(); if (!following) go(t - f * length, view);
}
function followButton() { $('follow').className = following ? 'on' : 'main'; $('follow').textContent = following ? 'Live' : '▶ Back to live'; $('follow').title = following ? 'Click to pause' : 'The recording goes on; click to see it live again'; }
function go(t, view = active, user = true) {
  if (user && following) { following = false; followButton(); if (study.recording) toast('Live view paused. The recording goes on. Click “Back to live” to return.'); views.forEach(v => { if (v.live) { v.live = null; if (v !== view && !synced) v.load(); } }); }
  for (const v of synced ? views : [view]) { v.at = Math.max(0, Math.min(t, Math.max(0, study.seconds - Math.min(v.seconds, 1)))); v.load(); }
  $('clock').textContent = `${clock(view.at)}  (${span(view.at)} of ${span(study.seconds)})`; drawOverview();
}
const jump = t => { cursor = t; go(t - active.seconds / 3); analysisSoon(); };

// --- toolbar ---------------------------------------------------------------
const steps = [['⏮', 'Start (Home)', () => go(0)], ['◀◀', 'Back one page (Page Up)', () => go(active.at - active.seconds)], ['◀', 'Back one second (Left)', () => go(active.at - 1)],
  ['▶', 'Forward one second (Right)', () => go(active.at + 1)], ['▶▶', 'Forward one page (Page Down)', () => go(active.at + active.seconds)], ['⏭', 'End (End)', () => go(study.seconds - active.seconds)]];
$('nav').append(...steps.map(([t, title, onclick]) => el('button', { textContent: t, title, onclick, ariaLabel: title })));
function play() {
  if (playing) { clearInterval(playing); playing = null; $('play').textContent = 'Play'; return; }
  const speed = $('speed').value, pages = speed === 'page'; $('play').textContent = 'Stop';
  playing = setInterval(() => { if (active.at + active.seconds >= study.seconds) return play(); go(active.at + (pages ? active.seconds : speed * .25)); }, pages ? 1000 : 250);
}
$('play').onclick = play;
$('clock').onclick = () => ask('Go to time', { time: ['Time of day, or seconds from the start', clock(active.at)] }, v => {
  const m = v.time.match(/^(\d+):(\d+)(?::(\d+))?$/); if (!m) { if (v.time === '' || !(+v.time >= 0)) throw new Error('Type a time such as 22:15:00, or a number of seconds.'); return jump(+v.time); }
  const s = new Date(study.start), t = new Date(s); t.setHours(+m[1], +m[2], +(m[3] || 0)); let d = (t - s) / 1000; if (d < -1) d += 86400; if (d > study.seconds) throw new Error('This time is outside the recording.'); jump(Math.max(0, d));
});
$('annotate').onclick = () => annotation(); $('undo').onclick = () => change({ op: 'undo' });
$('bookmark').onclick = () => change({ op: 'add', event: { kind: 'bookmark', text: 'Bookmark', start: following ? study.seconds : active.at } });
$('seizure').onclick = () => change({ op: 'add', event: { kind: 'seizure', category: 'Finding', text: 'Seizure', ...when() } });
$('split').onclick = () => { if (views.length > 1) views = [active]; else { const a = views[0]; views.push(new View({ at: a.at, seconds: a.seconds, montage: 'Average reference', sens: a.sens, hp: a.hp, lp: a.lp, notch: a.notch })); } save(); layout(); };
$('sync').onclick = () => { synced = !synced; $('sync').className = synced ? 'on' : ''; if (synced) go(active.at); };
$('report').onclick = () => open(`/files/${id}/eeg/report.html`);
$('export').onclick = () => { const a = el('input', { type: 'checkbox' }), get = (n, t) => el('button', { type: 'button', textContent: t, onclick: () => { location.href = `/files/${id}/eeg/${n}${a.checked ? '?anonymous=1' : ''}`; $('dialog').close(); } });
  show('Export', el('label', {}, 'Without name and texts', a), el('p', { className: 'muted', textContent: 'The table always contains the texts.' }), el('div', { className: 'row' }, get('study.edf', 'Whole study (EDF+)'), get('kept.zip', 'Kept regions (EDF+)'), get('annotations.csv', 'Annotations (table)'))); };
$('follow').onclick = () => { if (following) return go(active.at); following = true; followButton(); views.forEach(v => v.load()); };
$('stop').onclick = guard(async () => { if (study.live) return finishLive(study, 'Go on'); if (confirm('Stop the recording?')) { await api('stop', {}); tick(); } });

// --- dialogs and menus -----------------------------------------------------
function show(title, ...content) { $('dialog').replaceChildren(el('h2', { textContent: title }), ...content, el('div', { className: 'row' }, el('button', { type: 'button', textContent: 'Close', onclick: () => $('dialog').close() }))); $('dialog').showModal(); }
function ask(title, fields, done, extra = []) {
  const inputs = {}, f = el('form', { method: 'dialog' });
  for (const [k, [label, value, options]] of Object.entries(fields)) { const i = options ? select(options, value, () => { }) : el('input', { value: value ?? '', autocomplete: 'off' }); inputs[k] = i; f.append(el('label', {}, label, i)); }
  f.append(el('div', { className: 'row' }, el('button', { className: 'main', textContent: 'OK' }), el('button', { type: 'button', textContent: 'Cancel', onclick: () => $('dialog').close() }), ...extra));
  f.onsubmit = guard(async e => { e.preventDefault(); await done(Object.fromEntries(Object.entries(inputs).map(([k, i]) => [k, i.value.trim()]))); $('dialog').close(); });
  $('dialog').replaceChildren(el('h2', { textContent: title }), f); $('dialog').showModal(); return inputs;
}
const when = () => region ? { start: region[0], duration: region[1] - region[0] } : { start: following ? study.seconds : cursor >= active.at && cursor <= active.at + active.seconds ? cursor : active.at, duration: 0 };
const pickedLabels = () => active.traces.filter(t => active.picked.has(t.key)).map(t => t.label);
function annotation(e, text = '') {
  const w = e ?? { ...when(), text, category: 'General', detail: '', channels: pickedLabels() };
  const quick = el('input', { type: 'checkbox' }), i = ask(e ? 'Change annotation' : 'Annotate', { text: ['Text', w.text], category: ['Category', w.category, [...new Set([...Object.keys(config.categories), w.category])]], start: ['Start (s)', +w.start.toFixed(3)], duration: ['Duration (s)', +w.duration.toFixed(3)], channels: ['Channels', w.channels.join(', ')], detail: ['Details', w.detail] }, async v => {
    const event = { kind: w.kind ?? 'annotation', text: v.text, category: v.category, start: +v.start, duration: +v.duration, channels: v.channels.split(',').map(s => s.trim()).filter(Boolean), detail: v.detail };
    if (!v.text) throw new Error('Type a text.');
    if (quick.checked) config = await api('eeg/config', { quick: [...config.quick, { text: v.text, category: v.category, detail: v.detail }] });
    change(e ? { op: 'update', id: e.id, event } : { op: 'add', event });
  }, e ? [el('button', { type: 'button', textContent: 'Delete', onclick: () => { change({ op: 'remove', ids: [e.id] }); $('dialog').close(); } })] : [el('label', { className: 'row' }, quick, 'Add to quick list')]);
  i.text.setAttribute('list', 'texts'); i.text.focus(); i.text.setSelectionRange(99, 99);
}
const quick = i => { const q = config.quick[i]; if (q) change({ op: 'add', event: { kind: 'annotation', ...q, ...when(), channels: pickedLabels() } }); };
function popup(e, items) { const m = $('menu'); m.replaceChildren(...items.map(([t, f]) => el('button', { textContent: t, onclick: () => { m.hidden = true; f(); } }))); m.hidden = false; m.style.left = Math.min(e.clientX, innerWidth - m.offsetWidth - 8) + 'px'; m.style.top = Math.min(e.clientY + 8, innerHeight - m.offsetHeight - 8) + 'px'; }
function menu(e) {
  const r = region && { start: region[0], end: region[1] };
  popup(e, [['Annotate…', () => annotation()], ...config.quick.slice(0, 9).map((q, i) => [`${i + 1}  ${q.text}`, () => quick(i)]),
    ...(r ? [['Keep', () => change({ op: 'keep', ...r })], ['Mark as deleted', () => change({ op: 'delete_region', ...r })], ['Clear mark', () => change({ op: 'clear_region', ...r })], ['Find similar…', similar], ['Zoom to selection', () => { active.seconds = Math.max(1, Math.min(300, Math.ceil(r.end - r.start))); active.controls(); go(r.start); }]] : []),
    ['Page into report', () => tagPage()]]);
}
function similar() {
  if (!region) return toast('Select a waveform first.'); const [start, end] = region;
  ask('Find similar waveforms', { traces: ['Compare', 'all', [['all', 'All shown traces'], ['picked', 'Chosen traces (Ctrl+click labels)']]], correlation: ['Shape, at least %', 80], amplitude: ['Size, at least %', 50], where: ['Search', 'all', [['all', 'Whole study'], ['kept', 'Kept regions']]] }, async v => {
    const traces = active.traces.filter(t => t.a !== 'gap' && t.group !== 'ECG' && (v.traces === 'all' || active.picked.has(t.key))); if (!traces.length) throw new Error('Choose traces first: Ctrl+click their labels.');
    toast('Searching…'); setReview(await api(base + '/similar', { traces, start, seconds: end - start, correlation: v.correlation / 100, amplitude: v.amplitude / 100, kept_only: v.where === 'kept' }));
    const n = review.events.filter(e => e.category === 'Similar waveform').length; filter = 'analysis'; openTab('Events'); toast(`${n} suggestions found. Check each one.`);
  });
}
function traceMenu(v, e) { popup(e, [['Show only these', () => { v.only = new Set(v.picked); v.picked.clear(); v.controls(); v.load(); }], ['Overlay / separate', () => { for (const k of v.picked) v.own[k] = { ...v.own[k], overlay: !v.own[k]?.overlay }; v.picked.clear(); v.load(); }], ['Clear choice', () => { v.picked.clear(); v.names(); }]]); }
function traceDialog(v, t) {
  const o = v.own[t.key] ?? {};
  ask(t.label, { sens: ['µV/mm', o.sens], hp: ['High-pass (Hz)', o.hp], lp: ['Low-pass (Hz)', o.lp], notch: ['Notch (Hz)', o.notch] }, x => {
    const own = Object.fromEntries(Object.entries(x).filter(([, s]) => s !== '').map(([k, s]) => [k, +s])); if (Object.values(own).some(n => !(n >= 0)) || own.sens === 0) throw new Error('Type numbers, or leave a field empty to use the setting of the page.');
    if (o.overlay) own.overlay = true; if (Object.keys(own).length) v.own[t.key] = own; else delete v.own[t.key]; v.load();
  }, [el('button', { type: 'button', textContent: 'Reset', onclick: () => { delete v.own[t.key]; v.load(); $('dialog').close(); } })]);
}
const png = c => c.toDataURL('image/png').split(',')[1];
const figure = guard(async (name, canvas, start) => { setReview(await api(base + '/figure', { name, start, png: png(canvas) })); toast('Added to the report.'); });
function tagPage() { // the page with labels and settings
  const v = active, c = v.canvas, d = devicePixelRatio || 1, left = 110 * d, foot = 30 * d, out = el('canvas', { width: c.width + left, height: c.height + foot }), g = out.getContext('2d'), { y, row } = v.rows();
  g.fillStyle = css('--card'); g.fillRect(0, 0, out.width, out.height); g.drawImage(c, left, 0); g.fillStyle = css('--ink'); g.font = `${13 * d}px Segoe UI, sans-serif`;
  v.data.spec.forEach((t, i) => { if (row.indexOf(row[i]) === i) g.fillText(t.label, 6 * d, y[i] * d + 4 * d); });
  g.fillText(`${clock(v.at)}   ${v.montage}   ${v.seconds} s   ${v.sens} µV/mm   ${v.hp}–${v.lp} Hz   Notch ${v.notch || 'off'}`, 6 * d, c.height + 20 * d);
  ask('Page into report', { name: ['Name', `EEG, ${v.montage}`] }, x => { figure(x.name, out, v.at); });
}

// --- side panel ------------------------------------------------------------
const TABS = { Leads: p => LEADS.show(p, study), Events: eventsTab, Maps: mapsTab, Spectrum: spectrumTab, Montage: montageTab, Regions: regionsTab, Protocol: protocolTab, Report: reportTab, Info: infoTab, Keys: keysTab };
function openTab(t) { tab = t; panel(); }
function panel() { $('tabs').replaceChildren(...Object.keys(TABS).map(t => el('button', { textContent: t, className: t === tab ? 'on' : '', onclick: () => openTab(t) }))); const s = $('panel').scrollTop; Promise.resolve(TABS[tab]($('panel'))).catch(e => toast(e.message)).then(() => $('panel').scrollTop = s); }
let soon; function analysisSoon() { clearTimeout(soon); soon = setTimeout(() => { if (['Maps', 'Spectrum'].includes(tab)) panel(); }, 200); }
function eventsTab(p) {
  const kinds = [['all', 'All'], ['annotation', 'Annotations'], ['bookmark', 'Bookmarks'], ['seizure', 'Seizures'], ['analysis', 'Suggestions'], ['montage', 'Montage changes']], list = review.events.filter(e => filter === 'all' || e.kind === filter), at = active.at + active.seconds / 3;
  const near = d => { const t = cursor, e = d > 0 ? list.find(x => x.start > t + .01) : list.findLast(x => x.start < t - .01); e ? jump(e.start) : toast('No more events in this direction.'); };
  p.replaceChildren(el('div', { className: 'row' }, select(kinds, filter, v => { filter = v; panel(); }, 'Kind of event'), el('button', { textContent: '◀ Previous', onclick: () => near(-1) }), el('button', { textContent: 'Next ▶', onclick: () => near(1) }), ...(list.length && filter !== 'all' ? [el('button', { textContent: 'Delete all shown', onclick: () => { if (confirm(`Delete ${list.length} events? You can undo this.`)) change({ op: 'remove', ids: list.map(e => e.id) }); } })] : [])),
    el('table', {}, el('tbody', {}, ...list.map(e => { const dot = el('span', { className: 'dot' }); dot.style.background = color(e); const x = el('button', { textContent: '×', title: 'Delete', onclick: v => { v.stopPropagation(); change({ op: 'remove', ids: [e.id] }); } });
      return el('tr', { className: 'go', onclick: () => jump(e.start), ondblclick: () => annotation(e) }, el('td', { textContent: clock(e.start) }), el('td', {}, dot, e.text), el('td', { textContent: e.duration ? span(e.duration) : '' }), el('td', {}, x)); }))), ...(list.length ? [] : [el('p', { className: 'muted', textContent: 'No events of this kind.' })]));
}

// Maps are interpolated between electrodes by inverse distance; the values at the electrodes are exact.
const DIVERGE = [[42, 120, 214], [240, 239, 235], [227, 73, 72]], SEQ = [[232, 240, 251], [92, 152, 224], [16, 58, 112]];
const mix = (ramp, u) => { u = Math.max(0, Math.min(1, u)) * 2; const i = Math.min(1, Math.floor(u)), f = u - i; return ramp[i].map((v, k) => v + (ramp[i + 1][k] - v) * f); };
function headMap(canvas, names, values, lo, hi, ramp) {
  const n = 120, ok = names.map((k, i) => [config.positions[k], values[i], k]).filter(v => v[1] !== null), small = el('canvas', { width: n, height: n }), s = small.getContext('2d'), img = s.createImageData(n, n);
  for (let j = 0; j < n; j++) for (let i = 0; i < n; i++) { const x = (i + .5) / n * 2.2 - 1.1, y = 1.1 - (j + .5) / n * 2.2; if (x * x + y * y > 1 || !ok.length) continue; let a = 0, b = 0; for (const [q, v] of ok) { const w = 1 / ((x - q[0]) ** 2 + (y - q[1]) ** 2 + 1e-4) ** 1.5; a += w * v; b += w; } img.data.set([...mix(ramp, (a / b - lo) / (hi - lo || 1)), 255], (j * n + i) * 4); }
  s.putImageData(img, 0, 0); const W = canvas.width = canvas.height = 260 * (devicePixelRatio || 1), g = canvas.getContext('2d'), P = (x, y) => [(x + 1.1) / 2.2 * W, (1.1 - y) / 2.2 * W], R = W / 2.2; g.imageSmoothingEnabled = true; g.drawImage(small, 0, 0, W, W);
  g.strokeStyle = css('--muted'); g.lineWidth = W / 130; g.beginPath(); g.arc(W / 2, W / 2, R, 0, 7); g.moveTo(...P(-.1, .99)); g.lineTo(...P(0, 1.09)); g.lineTo(...P(.1, .99)); g.stroke(); g.fillStyle = '#111'; for (const [q] of ok) { g.beginPath(); g.arc(...P(...q), W / 110, 0, 7); g.fill(); }
  canvas.onmousemove = e => { const r = canvas.getBoundingClientRect(), x = (e.clientX - r.left) / r.width * 2.2 - 1.1, y = 1.1 - (e.clientY - r.top) / r.height * 2.2, near = ok.toSorted((a, b) => Math.hypot(a[0][0] - x, a[0][1] - y) - Math.hypot(b[0][0] - x, b[0][1] - y))[0]; canvas.title = near ? `${near[2]}: ${near[1].toFixed(1)}` : ''; };
}
const mapFigure = (label, names, values, lo, hi, ramp) => { const c = el('canvas'); headMap(c, names, values, lo, hi, ramp); return el('figure', {}, c, el('figcaption', { textContent: label })); };
const legend = (ramp, lo, hi) => { const b = el('div', { className: 'scale' }); b.style.background = `linear-gradient(90deg,${[0, .5, 1].map(u => `rgb(${mix(ramp, u).map(Math.round)})`)})`; return el('div', {}, b, el('div', { className: 'row spread muted' }, el('span', { textContent: lo }), el('span', { textContent: hi }))); };
function joined(p, name) { return el('button', { textContent: 'Into report', onclick: () => { const all = [...p.querySelectorAll('.maps canvas,canvas.plot')], cols = Math.min(6, all.length), W = Math.max(...all.map(c => c.width)), H = Math.max(...all.map(c => c.height)) + 34, out = el('canvas', { width: cols * W, height: Math.ceil(all.length / cols) * H }), g = out.getContext('2d'); g.fillStyle = css('--card'); g.fillRect(0, 0, out.width, out.height); g.fillStyle = css('--ink'); g.font = '20px Segoe UI, sans-serif'; g.textAlign = 'center';
  all.forEach((c, i) => { const x = i % cols * W, y = Math.floor(i / cols) * H; g.drawImage(c, x, y); g.fillText(c.parentElement.tagName === 'FIGURE' ? c.parentElement.querySelector('figcaption').textContent : c.dataset.title ?? '', x + W / 2, y + H - 10); }); figure(name, out, cursor); } }); }
let mapMode = 'moment', mapStep = 100, pair = ['O1', 'O2'], cohBand = 'alpha1';
const piece = () => region && region[1] - region[0] >= .5 ? { start: region[0], seconds: region[1] - region[0] } : { start: active.at, seconds: active.seconds };
let mapSerial = 0;
async function mapsTab(p) {
  const serial = ++mapSerial, modes = select([['moment', 'Voltage at the cursor'], ['series', 'Voltage over time'], ['bands', 'Frequency bands'], ['ratio', 'Slow against fast activity'], ['coherence', 'Coherence']], mapMode, v => { mapMode = v; panel(); }, 'Kind of map'), out = [], t = piece(), q = `start=${t.start}&seconds=${t.seconds}`; let tools = [], title = modes.selectedOptions[0].textContent;
  if (mapMode === 'moment' || mapMode === 'series') {
    const many = mapMode === 'series', m = await api(`${base}/maps?start=${cursor}&count=${many ? 24 : 1}&interval=${mapStep / 1000}`), top = Math.max(1, ...m.frames.flat().map(v => Math.abs(v ?? 0)));
    if (many) tools = [select([10, 20, 50, 100, 250].map(v => [v, `every ${v} ms`]), mapStep, v => { mapStep = +v; panel(); })];
    out.push(el('div', { className: many ? 'maps' : 'maps head', style: many ? '' : 'grid-template-columns:1fr' }, ...m.frames.map((f, i) => mapFigure(clock(m.times[i], true), m.electrodes, f, -top, top, DIVERGE))), legend(DIVERGE, `−${top.toFixed(0)} µV`, `+${top.toFixed(0)} µV`), el('p', { className: 'muted', textContent: 'Against the average of all electrodes. Click a trace to move the cursor.' }));
  } else if (mapMode === 'coherence') {
    const c = await api(`${base}/coherence?a=${pair[0]}&b=${pair[1]}&${q}`), names = Object.keys(c.bands.delta), plot = el('canvas', { className: 'plot' });
    tools = [0, 1].map(i => select(names, pair[i], v => { pair[i] = v; panel(); }, `Electrode ${i + 1}`)).concat(select(Object.keys(config.bands), cohBand, v => { cohBand = v; panel(); }, 'Band'));
    out.push(el('div', { className: 'maps', style: 'grid-template-columns:1fr' }, mapFigure(`${pair[0]} with all others, ${cohBand}`, names, names.map(n => c.bands[cohBand][n]), 0, 1, SEQ)), legend(SEQ, '0', '1'), el('h2', { textContent: `${pair[0]} with ${pair[1]}` }), plot, el('p', { className: 'muted', textContent: 'Measured as recorded. A shared reference and nearby electrodes raise coherence.' }));
    plot.dataset.title = `${pair[0]} with ${pair[1]}`; requestAnimationFrame(() => lines(plot, c.f, [c.coherence], 1, 'Coherence'));
  } else {
    const b = await api(`${base}/bands?${q}`), names = b.electrodes;
    if (mapMode === 'bands') { out.push(el('div', { className: 'maps' }, ...Object.entries(config.bands).map(([k, [lo, hi]]) => { const v = names.map(n => b.percent[n][k]), ok = v.filter(x => x !== null); return mapFigure(`${k} ${lo}–${hi} Hz, mean ${(ok.reduce((x, y) => x + y, 0) / ok.length).toFixed(0)} %`, names, v, 0, 100, SEQ); })), legend(SEQ, '0 %', '100 % of the power')); }
    else { const v = names.map(n => b.ratio[n] > 0 ? Math.log2(b.ratio[n]) : null); out.push(el('div', { className: 'maps', style: 'grid-template-columns:1fr' }, mapFigure('(delta + theta) / (alpha + beta)', names, v, -3, 3, DIVERGE)), legend(DIVERGE, 'fast 8:1', 'slow 8:1')); }
    out.push(el('p', { className: 'muted', textContent: `${span(t.seconds)} from ${clock(t.start)}, average reference.` }));
  }
  if (serial === mapSerial && tab === 'Maps') { p.replaceChildren(el('div', { className: 'row' }, modes, ...tools), ...out); p.firstChild.append(joined(p, title)); }
}
function lines(c, f, rows, top, label) {
  const W = c.width = c.clientWidth * (devicePixelRatio || 1), H = c.height = c.clientHeight * (devicePixelRatio || 1), g = c.getContext('2d'), d = devicePixelRatio || 1, L = 44 * d, B = 22 * d, X = v => L + v / 50 * (W - L - 8 * d), Y = v => H - B - v / top * (H - B - 16 * d); g.fillStyle = css('--card'); g.fillRect(0, 0, W, H); g.font = `${11 * d}px Segoe UI, sans-serif`; g.fillStyle = css('--muted'); g.strokeStyle = css('--line');
  for (let v = 0; v <= 50; v += 10) { g.beginPath(); g.moveTo(X(v), 10 * d); g.lineTo(X(v), H - B); g.stroke(); g.fillText(v === 50 ? '50 Hz' : v, X(v) - (v === 50 ? 26 : 4) * d, H - 6 * d); } g.fillText(top >= 10 ? top.toFixed(0) : top.toFixed(1), 4 * d, 20 * d); g.fillText('0', 4 * d, H - B); g.fillText(label, L + 6 * d, 20 * d);
  g.lineWidth = 2 * d; g.strokeStyle = css('--accent'); for (const r of rows) { g.beginPath(); let pen = false; r.forEach((v, i) => { if (v === null) { pen = false; return; } pen ? g.lineTo(X(f[i]), Y(v)) : g.moveTo(X(f[i]), Y(v)); pen = true; }); g.stroke(); }
}
let specTrace = 0;
async function spectrumTab(p) {
  const traces = active.traces.filter(t => t.a !== 'gap' && t.group !== 'ECG'), t = piece(), s = await api(base + '/spectrum', { traces, ...t }); if (tab !== 'Spectrum') return; specTrace = Math.min(specTrace, traces.length - 1); const plot = el('canvas', { className: 'plot' });
  p.replaceChildren(el('div', { className: 'row' }, select(traces.map((x, i) => [i, x.label]), specTrace, v => { specTrace = +v; panel(); }, 'Trace')), plot, el('p', { className: 'muted', textContent: `${span(t.seconds)} from ${clock(t.start)}, with the filters of the page. Select a stretch to analyse only that.` }),
    el('table', {}, el('thead', {}, el('tr', {}, el('th', { textContent: 'Trace' }), el('th', { textContent: 'Strongest frequency' }))), el('tbody', {}, ...traces.map((x, i) => el('tr', { className: 'go', onclick: () => { specTrace = i; panel(); } }, el('td', { textContent: x.label }), el('td', { textContent: s.peak[i] === null ? '–' : s.peak[i].toFixed(1) + ' Hz' }))))));
  const row = s.power[specTrace]; p.firstChild.append(joined(p, `Spectrum ${traces[specTrace].label}`)); lines(plot, s.f, [row], Math.max(.1, ...row.map(v => v ?? 0)), 'µV²/Hz');
}

// --- montage editor --------------------------------------------------------
function montageTab(p) {
  const v = active, own = v.montage in config.montages, draft = v.draft ?? structuredClone(montages()[v.montage]), sides = ['', 'AVG', 'EARS', 'LAP', ...Object.keys(config.derived), ...study.names];
  const touch = () => { v.draft = draft; v.own = {}; v.only = null; v.load(); panel(); }, NS = 'http://www.w3.org/2000/svg', svg = document.createElementNS(NS, 'svg'), make = (n, a, text) => { const e = document.createElementNS(NS, n); for (const k in a) e.setAttribute(k, a[k]); if (text) e.textContent = text; svg.append(e); return e; };
  svg.setAttribute('viewBox', '-1.2 -1.15 2.4 2.25'); svg.classList.add('head'); make('circle', { r: 1, fill: 'none', stroke: css('--muted'), 'stroke-width': .012 });
  for (const t of draft) { const a = config.positions[t.a], b = config.positions[t.b]; if (a && b) make('line', { x1: a[0], y1: -a[1], x2: b[0], y2: -b[1], stroke: css('--accent'), 'stroke-width': .016 }); }
  let from = null; for (const [n, [x, y]] of Object.entries(config.positions)) { const c = make('circle', { cx: x, cy: -y, r: .085, fill: review.electrodes[n] ? '#bfe3d2' : css('--card'), stroke: css('--muted'), 'stroke-width': .008 }); make('text', { x, y: -y + .028, 'font-size': .075, 'text-anchor': 'middle', 'pointer-events': 'none', fill: review.electrodes[n] ? '#111' : css('--ink') }, n); c.dataset.n = n; }
  svg.onpointerdown = e => { from = e.target.dataset?.n; }; svg.onpointerup = e => { const to = document.elementFromPoint(e.clientX, e.clientY)?.dataset?.n; if (from && to && to !== from) { draft.push({ a: from, b: to, label: `${from}-${to}` }); touch(); } from = null; }; svg.ondblclick = e => { const n = e.target.dataset?.n; if (n) { draft.push({ a: n, b: 'AVG', label: `${n}-Av` }); touch(); } };
  const saveAs = () => ask('Save montage', { name: ['Name', own ? v.montage : `My ${v.montage.toLowerCase()}`] }, async x => { if (!x.name) throw new Error('Type a name.'); config = await api('eeg/config', { montages: { ...config.montages, [x.name]: draft } }); v.montage = x.name; v.draft = null; v.controls(); save(); v.load(); panel(); });
  const rows = draft.map((t, i) => { const cell = (k, values) => el('td', {}, select(values, t[k] ?? '', x => { t[k] = x; if (k !== 'group') t.label = t.a === 'gap' ? '' : t.b ? `${t.a}-${t.b}` : t.a; touch(); })); const label = el('input', { value: t.label ?? '', ariaLabel: 'Label', onchange: () => { t.label = label.value; touch(); } }), paint = el('input', { type: 'color', value: t.color ?? '#1f4e8c', ariaLabel: 'Colour', onchange: () => { t.color = paint.value; touch(); } });
    return el('tr', {}, el('td', {}, label), cell('a', ['gap', ...Object.keys(config.derived), ...study.names, ...(sides.includes(t.a) || t.a === 'gap' ? [] : [t.a])].map(n => n === 'gap' ? ['gap', '(gap)'] : n)), cell('b', [...sides, ...(sides.includes(t.b ?? '') ? [] : [t.b])].map(n => n === '' ? ['', '(as recorded)'] : n)), el('td', {}, paint), el('td', { className: 'group' }, el('button', { textContent: '↑', title: 'Move up', disabled: !i, onclick: () => { draft.splice(i - 1, 0, ...draft.splice(i, 1)); touch(); } }), el('button', { textContent: '×', title: 'Remove', onclick: () => { draft.splice(i, 1); touch(); } }))); });
  const seq = Object.entries(config.sequences);
  p.replaceChildren(el('div', { className: 'row' }, el('strong', { textContent: v.montage + (v.draft ? ' (changed)' : '') }), el('button', { className: v.draft ? 'main' : '', textContent: 'Save as…', onclick: saveAs }), ...(v.draft ? [el('button', { textContent: 'Discard changes', onclick: () => { v.draft = null; v.load(); panel(); } })] : []), ...(own ? [el('button', { textContent: 'Delete montage', onclick: guard(async () => { if (!confirm(`Delete the montage "${v.montage}"?`)) return; const { [v.montage]: _, ...rest } = config.montages; config = await api('eeg/config', { montages: rest }); views.forEach(x => { if (!montages()[x.montage]) { x.montage = 'Longitudinal bipolar'; x.draft = null; x.controls(); x.load(); } }); save(); panel(); }) })] : [])),
    svg, el('p', { className: 'muted', textContent: 'Drag from one electrode to another to add a trace. Double-click an electrode to compare it with the average. Green electrodes were recorded.' }),
    el('table', {}, el('thead', {}, el('tr', {}, ...['Label', 'Electrode', 'Reference', 'Colour', ''].map(t => el('th', { textContent: t })))), el('tbody', {}, ...rows)), el('div', { className: 'row' }, el('button', { textContent: 'Add trace', onclick: () => { draft.push({ a: 'Cz', b: 'AVG', label: 'Cz-Av' }); touch(); } }), el('button', { textContent: 'Add gap', onclick: () => { draft.push({ a: 'gap', label: '' }); touch(); } }), el('button', { textContent: 'New derived input…', onclick: derived })),
    el('h2', { textContent: 'Montage sequences' }), ...seq.map(([name, items]) => el('p', {}, el('strong', { textContent: name + ' ' }), items.map(i => i.montage + (i.seconds ? ` (${i.seconds} s)` : '')).join(' → ') + ' ', el('button', { textContent: sequence?.name === name ? 'Stop' : 'Run', onclick: () => { sequence?.name === name ? sequence = null : runSequence(name, 0); panel(); } }), ' ', el('button', { textContent: 'Next', hidden: sequence?.name !== name, onclick: () => runSequence(name, sequence.i + 1) }))), el('button', { textContent: 'New sequence…', onclick: newSequence }));
}
const derived = () => ask('New derived input', { name: ['Name'], parts: ['Electrodes and factors', 'C3 0.5, C4 0.5'] }, async x => { const parts = Object.fromEntries(x.parts.split(',').map(s => s.trim().split(/\s+/)).map(([n, w]) => [n, Number(w ?? 1)])); if (!x.name || Object.entries(parts).some(([n, w]) => !n || !Number.isFinite(w))) throw new Error('Type a name, and electrodes such as: C3 0.5, C4 0.5'); config = await api('eeg/config', { derived: { ...config.derived, [x.name]: parts } }); panel(); });
const newSequence = () => ask('New sequence', { name: ['Name'], items: ['Montages; seconds are optional', 'Longitudinal bipolar 60, Average reference'] }, async x => { const items = x.items.split(',').map(s => s.trim()).map(s => { const m = s.match(/^(.*?)(?:\s+(\d+))?$/); if (!montages()[m[1]]) throw new Error(`There is no montage "${m[1]}".`); return { montage: m[1], seconds: +(m[2] ?? 0) }; }); if (!x.name) throw new Error('Type a name.'); config = await api('eeg/config', { sequences: { ...config.sequences, [x.name]: items } }); panel(); });
function runSequence(name, i) { const items = config.sequences[name], step = items[i]; if (!step) { sequence = null; panel(); return toast('End of the sequence.'); } sequence = { name, i, until: step.seconds ? Date.now() + step.seconds * 1000 : Infinity }; const v = active; Object.assign(v, { montage: step.montage, own: {}, only: null, draft: null }); v.controls(); v.load(); if (study.recording) change({ op: 'add', event: { kind: 'montage', text: step.montage, start: study.seconds } }); if (tab === 'Montage') panel(); }

// --- regions, protocol, report, info ---------------------------------------
function regionsTab(p) {
  const act = (t, op, title = '') => el('button', { textContent: t, title, onclick: () => change(op).then(panel) }), field = (l, v) => { const i = el('input', { type: 'number', min: 0, value: v }); return [i, el('label', { className: 'field' }, l, i)]; };
  const [every, e1] = field('Every (min; 0 = never)', 10), [len, e2] = field('Length (s)', 60), [before, e3] = field('Before annotations (s)', 30), [after, e4] = field('After annotations (s)', 30), [below, o1] = field('Event when SpO2 falls below (%)', 88), [hyst, o2] = field('Ends after recovery by (%)', 3), kept = el('input', { type: 'checkbox' });
  const list = [...review.kept.map(r => ['Kept', r]), ...review.deleted.map(r => ['Deleted', r])].sort((a, b) => a[1][0] - b[1][0]);
  p.replaceChildren(el('p', { className: 'muted', textContent: 'Drag across the traces or the overview, then choose Keep or Mark as deleted. Marks never remove recorded data; use Export for a copy of the kept regions.' }), el('div', { className: 'row' }, act('Mark the rest as deleted', { op: 'delete_rest' }), act('Invert kept', { op: 'invert' }), act('Clear all marks', { op: 'clear_all' })),
    el('table', {}, el('tbody', {}, ...list.map(([k, [a, b]]) => el('tr', { className: 'go', onclick: () => jump(a) }, el('td', { textContent: k }), el('td', { textContent: `${clock(a)} – ${clock(b)}` }), el('td', { textContent: span(b - a) }))))),
    el('h2', { textContent: 'Keep automatically' }), e1, e2, e3, e4, el('button', { textContent: 'Mark now', onclick: () => change({ op: 'auto_keep', every: every.value * 60, length: +len.value, before: +before.value, after: +after.value, kinds: +before.value + +after.value > 0 ? ['annotation', 'seizure'] : [] }).then(panel) }),
    el('h2', { textContent: 'Oximetry' }), o1, o2, el('label', { className: 'row' }, kept, 'Only kept regions'), el('p', {}, el('button', { textContent: 'Find low SpO2', disabled: !study.names?.includes('SpO2'), onclick: guard(async () => { setReview(await api(base + '/oximetry', { below: +below.value, hysteresis: +hyst.value, kept_only: kept.checked })); filter = 'analysis'; openTab('Events'); }) })));
}
function protocolTab(p) {
  const mark = (text, detail = '') => change({ op: 'add', event: { kind: 'annotation', category: 'Activation', text, detail, start: Math.min(study.seconds, study.recording ? study.seconds : cursor) } }), start = name => { hv = { name, t: Date.now() }; mark(`${name} start`); panel(); }, stop = () => { mark(`${hv.name} end`); hv = null; panel(); }, time = el('div', { className: 'big', id: 'hvtime', textContent: '0:00' });
  p.replaceChildren(el('h2', { textContent: 'Hyperventilation' }), time, el('p', { textContent: hv ? hv.name : 'Not running', className: 'muted' }), el('div', { className: 'row' }, ...(hv ? [el('button', { textContent: `Stop ${hv.name.toLowerCase()}`, className: 'main', onclick: stop })] : [el('button', { textContent: 'Start hyperventilation', onclick: () => start('Hyperventilation') }), el('button', { textContent: 'Start recovery', onclick: () => start('After hyperventilation') })])),
    el('p', {}, 'Effort: ', ...['Poor', 'Fair', 'Good'].map(q => el('button', { textContent: q, disabled: !hv, onclick: () => mark(`Effort: ${q.toLowerCase()}`) }))), el('h2', { textContent: 'Flash stimulation' }), el('p', { className: 'muted', textContent: 'This program does not control a flash lamp. These buttons only note the frequency.' }), el('div', { className: 'row' }, ...[1, 3, 6, 9, 12, 15, 18, 21, 24, 30].map(f => el('button', { textContent: f + ' Hz', onclick: () => mark(`Flash ${f} Hz`) })), el('button', { textContent: 'Off', onclick: () => mark('Flash off') })),
    el('p', { className: 'muted', textContent: study.recording ? 'Notes are placed at the end of the running recording.' : 'This study is not recording. Notes are placed at the cursor.' }));
}
function reportTab(p) {
  if (p.contains(document.activeElement) && document.activeElement.tagName === 'TEXTAREA') return;
  p.replaceChildren(...Object.entries(config.text_fields).map(([k, label]) => { const t = el('textarea', { rows: 5, value: review.texts[k] ?? '', onchange: () => change({ op: 'texts', texts: { [k]: t.value } }) }), phrases = select([['', 'Insert a phrase…'], ...config.phrases], '', v => { phrases.value = ''; if (v) { t.value = [t.value, v].filter(Boolean).join(' '); t.onchange(); } }); return el('div', {}, el('label', { className: 'field' }, label, t), phrases, ' ', el('button', { textContent: 'Save as phrase', onclick: guard(async () => { if (!t.value.trim()) return toast('Type a text first.'); config = await api('eeg/config', { phrases: [...config.phrases, t.value.trim()] }); toast('Saved.'); panel(); }) })); }),
    el('p', {}, el('button', { className: 'main', textContent: 'Open report', onclick: () => queue.then(() => $('report').onclick()) }), ' ', el('button', { textContent: 'Add this page', onclick: tagPage })), el('h2', { textContent: 'Figures' }), ...(review.figures.length ? review.figures.map(f => el('div', { className: 'row spread' }, `${f.name} (${clock(f.start)})`, el('button', { textContent: 'Remove', onclick: () => change({ op: 'remove_figure', id: f.id }) }))) : [el('p', { className: 'muted', textContent: 'Add pages, maps, and spectra with "Into report".' })]));
}
async function infoTab(p) {
  const log = await api(base + '/log'), row = (a, b) => el('tr', {}, el('th', { textContent: a }), el('td', { textContent: b })), z = study.impedance ?? {}, names = Object.keys(config.positions), known = names.filter(n => z[review.electrodes[n]] != null);
  p.replaceChildren(el('table', {}, el('tbody', {}, ...Object.entries(study.patient).map(([k, v]) => row(k[0].toUpperCase() + k.slice(1), v || '–')), row('Recorded', study.start.replace('T', ' ').slice(0, 19)), row('Length', span(study.seconds)), row('Sampling rate', study.rate + ' Hz'), row('Channels', study.names.length))), el('h2', { textContent: 'Impedance' }),
    ...(known.length ? [el('div', { className: 'maps', style: 'grid-template-columns:1fr' }, mapFigure('Darker is higher', known, known.map(n => z[review.electrodes[n]] / 1000), 0, 10, SEQ)), legend(SEQ, '0 kΩ', '10 kΩ or more'), el('p', { textContent: known.map(n => `${n} ${(z[review.electrodes[n]] / 1000).toFixed(1)}`).join(', ') + ' kΩ' })] : [el('p', { className: 'muted', textContent: 'No impedance check was stored. Use "Check electrodes" before you start a recording.' })]),
    el('h2', { textContent: 'Log of changes' }), el('table', {}, el('tbody', {}, ...log.toReversed().slice(0, 100).map(l => row(l.time.replace('T', ' '), `${l.op ?? ''} ${l.event?.text ?? ''}`)))));
}
const KEYS = [['Mouse wheel', 'Live: zoom in time. Otherwise: turn pages'], ['Ctrl+wheel, pinch', 'Zoom in time'], ['Page Up / Page Down', 'One page'], ['← / →', 'One second'], ['Home / End', 'Start or end'], ['↑ / ↓', 'Larger or smaller traces'], ['1–9', 'Quick annotations'], ['Any letter', 'Annotate, starting with this letter'], ['Insert', 'Annotate'], ['Space', 'Play or stop'], ['Ctrl+G', 'Go to a time'], ['Ctrl+Z', 'Undo'], ['Esc', 'Clear the selection']];
function keysTab(p) { p.replaceChildren(el('table', {}, el('tbody', {}, ...KEYS.map(([k, t]) => el('tr', {}, el('td', {}, el('kbd', { textContent: k })), el('td', { textContent: t }))))), el('h2', { textContent: 'Quick annotations' }), el('table', {}, el('tbody', {}, ...config.quick.map((q, i) => el('tr', {}, el('td', { textContent: i < 9 ? i + 1 : '' }), el('td', { textContent: q.text }), el('td', { className: 'group' }, el('button', { textContent: '↑', title: 'Move up', disabled: !i, onclick: guard(async () => { const l = [...config.quick]; l.splice(i - 1, 0, ...l.splice(i, 1)); config = await api('eeg/config', { quick: l }); panel(); }) }), el('button', { textContent: '×', title: 'Remove', onclick: guard(async () => { config = await api('eeg/config', { quick: config.quick.filter((_, j) => j !== i) }); panel(); }) }))))))); }
document.addEventListener('keydown', e => {
  if (!study || $('dialog').open || /^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName)) return;
  const k = e.key, act = { PageUp: steps[1][2], PageDown: steps[4][2], ArrowLeft: steps[2][2], ArrowRight: steps[3][2], Home: steps[0][2], End: steps[5][2], Insert: () => annotation(), Escape: () => { region = null; $('menu').hidden = true; views.forEach(v => v.draw()); } }[k];
  const size = d => { active.sens = SENS[Math.max(0, Math.min(SENS.length - 1, SENS.findLastIndex(s => s <= active.sens) + d))]; active.controls(); save(); if (!active.live) active.load(); };
  if (e.ctrlKey || e.metaKey) { if (k === 'g') { e.preventDefault(); $('clock').click(); } if (k === 'z') { e.preventDefault(); $('undo').click(); } return; }
  if (e.altKey) return;
  if (act) { e.preventDefault(); act(); } else if (k === 'ArrowUp') { e.preventDefault(); size(-1); } else if (k === 'ArrowDown') { e.preventDefault(); size(1); }
  else if (k === ' ' && e.target.tagName !== 'BUTTON') { e.preventDefault(); play(); } else if (/^[1-9]$/.test(k)) quick(k - 1); else if (/^\p{L}$/u.test(k)) { e.preventDefault(); annotation(undefined, k); }
});
document.addEventListener('pointerdown', e => { if (!$('menu').contains(e.target)) $('menu').hidden = true; });

// --- overview --------------------------------------------------------------
let over = null, overImage = null;
const loadOverview = guard(async () => { over = await api(`${base}/overview?channel=${encodeURIComponent($('overch').value)}&columns=${Math.min(1200, Math.max(60, Math.floor(study.seconds / 2)))}`); 
  const n = over.power.length, m = over.f.length, all = over.power.flat().filter(v => v !== null).sort((a, b) => a - b), lo = all[Math.floor(all.length * .05)] ?? 0, hi = all[Math.floor(all.length * .99)] ?? 1; overImage = el('canvas', { width: n, height: m }); const g = overImage.getContext('2d'), img = g.createImageData(n, m);
  over.power.forEach((col, i) => col.forEach((v, j) => { if (v !== null) img.data.set([...mix(SEQ, (v - lo) / (hi - lo || 1)), 255], ((m - 1 - j) * n + i) * 4); })); g.putImageData(img, 0, 0); drawOverview(); });
function drawOverview() {
  const c = $('overview'), W = c.clientWidth, H = c.clientHeight, d = devicePixelRatio || 1; if (!W || !study) return; c.width = W * d; c.height = H * d; const g = c.getContext('2d'); g.scale(d, d); const X = t => t / study.seconds * W, S = H - 56; g.font = '11px Segoe UI, sans-serif';
  if (overImage) { g.imageSmoothingEnabled = false; g.drawImage(overImage, 0, 0, W, S); g.fillStyle = '#111'; g.fillText('30 Hz', 4, 12); g.fillText('1 Hz', 4, S - 4); }
  for (const e of review.events) { g.fillStyle = color(e); g.fillRect(X(e.start), S + 4, Math.max(2, X(e.duration)), 12); }
  for (const [list, fill] of [[review.kept, '#1b8a5f'], [review.deleted, '#888']]) for (const [a, b] of list) { g.fillStyle = fill; g.fillRect(X(a), S + 20, Math.max(1, X(b - a)), 10); }
  g.fillStyle = css('--muted'); const step = [10, 30, 60, 300, 600, 1800, 3600, 7200].find(s => X(s) > 90) ?? 14400; for (let t = 0; t < study.seconds; t += step) { g.fillRect(X(t), S + 33, 1, 6); g.fillText(clock(t), X(t) + 3, S + 48); }
  if (region) { g.fillStyle = '#2a78d655'; g.fillRect(X(region[0]), 0, Math.max(2, X(region[1] - region[0])), S + 32); }
  views.forEach(v => { g.strokeStyle = v === active ? css('--bad') : css('--ink'); g.lineWidth = 2; g.strokeRect(X(v.at), 1, Math.max(3, X(v.seconds)), S + 31); });
}
{ const c = $('overview'), T = e => { const r = c.getBoundingClientRect(); return Math.max(0, Math.min(study.seconds, (e.clientX - r.left) / r.width * study.seconds)); }; let d = null;
  c.onpointerdown = e => { c.setPointerCapture(e.pointerId); d = { x: e.clientX, t: T(e) }; }; c.onpointermove = e => { if (d && Math.abs(e.clientX - d.x) > 5) { d.moved = true; const t = T(e); region = [Math.min(d.t, t), Math.max(d.t, t)]; drawOverview(); } };
  c.onpointerup = e => { if (!d) return; if (d.moved) { views.forEach(v => v.draw()); menu(e); } else jump(d.t); d = null; }; }

// --- start -----------------------------------------------------------------
let lastOverview = 0;
const tick = guard(async () => {
  if (hv && $('hvtime')) { const s = Math.floor((Date.now() - hv.t) / 1000); $('hvtime').textContent = `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`; }
  if (sequence && Date.now() >= sequence.until) runSequence(sequence.name, sequence.i + 1);
  if (!study.recording) return; const names = study.names; study = await api(`studies/${encodeURIComponent(id)}`); study.names = names; LEADS.update(study); const r = study.recording;
  $('live').textContent = r ? `${r.state}${r.lost ? `, ${r.lost} samples lost` : ''}` : 'Recording finished'; $('stop').hidden = $('follow').hidden = !r; if (!r) { if (following) go(study.seconds - active.seconds); panel(); }
  if (following) { for (const v of views) if (!v.smooth) { v.at = Math.max(0, study.seconds - v.seconds); v.load(); } drawOverview(); } if (Date.now() - lastOverview > 20000 && study.seconds > 5) { lastOverview = Date.now(); loadOverview(); }
});
(async () => {
  try { [study, config] = await Promise.all([api(`studies/${encodeURIComponent(id)}`), api('eeg/config')]); review = await api(base); } catch (e) { document.body.replaceChildren(el('p', { textContent: `This study could not be opened: ${e.message}. ` }), el('a', { href: '/', textContent: 'Back to the studies' })); return; }
  study.names = study.channels.map(c => c.name); $('who').textContent = study.patient.name || study.patient.id || (study.live ? 'Live session' : 'Unnamed'); document.title = `${$('who').textContent} – Brainbox EEG`;
  for (const [name, values] of [['hps', [0, .1, .3, .5, 1, 5]], ['lps', [0, 15, 30, 35, 50, 70, 100]], ['texts', config.quick.map(q => q.text)]]) document.body.append(el('datalist', { id: name }, ...values.map(value => el('option', { value }))));
  const heads = Object.keys(review.electrodes); $('overch').append(...(heads.length ? heads : study.names).map(n => el('option', { value: n, textContent: n }))); if (heads.includes('O1')) $('overch').value = 'O1'; $('overch').onchange = loadOverview;
  if (!heads.length) toast('No channel has a 10-20 name, so the standard montages stay empty. Build one in the Montage tab.');
  views = store.get('eeg-views', innerWidth > 3000 ? [{}, { montage: 'Average reference' }] : [{}]).map(v => new View(v)); active = views[0]; following = !!study.recording; $('stop').hidden = $('follow').hidden = !study.recording; followButton();
  if (new URLSearchParams(location.search).has('leads')) { tab = 'Leads'; history.replaceState(null, '', '/eeg.html?study=' + encodeURIComponent(id)); if (study.recording) setTimeout(() => LEADS.show($('panel'), study, true)); }
  layout(); panel(); if (!following) go(0, active, false); if (study.seconds > 5) loadOverview(); setInterval(tick, 1000); new ResizeObserver(() => { views.forEach(v => { v.draw(); if (v.data) v.names(); }); drawOverview(); }).observe($('views'));
})();
