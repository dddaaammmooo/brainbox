'use strict';
// Diagram of the electrodes with the state of their contact, for the panels of both pages.
const LEADS = (() => {
  const at = {}, spots = { Fp1: [-.25, .76], Fp2: [.25, .76], F7: [-.65, .47], F3: [-.36, .41], Fz: [0, .4], F4: [.36, .41], F8: [.65, .47], T7: [-.8, 0], C3: [-.4, 0], Cz: [0, 0], C4: [.4, 0], T8: [.8, 0], P7: [-.65, -.47], P3: [-.36, -.41], Pz: [0, -.4], P4: [.36, -.41], P8: [.65, -.47], O1: [-.25, -.76], O2: [.25, -.76], M1: [-1.06, -.16], M2: [1.06, -.16] };
  for (const [n, [x, y]] of Object.entries(spots)) at[n] = [195 + x * 155, 215 - y * 155];
  // The body is seen from the front, so the left side of the person is on the right.
  Object.assign(at, { E1: [553, 98], E2: [497, 98], EMG1: [525, 148], EMG2: [566, 184], EMG3: [484, 184], ECG: [548, 268], 'Leg/L': [556, 545], 'Leg/R': [494, 545], SpO2: [420, 405] });
  const kinds = { good: ['✓', 'Good, below 10 kΩ'], poor: ['!', 'Poor contact, 10–200 kΩ'], open: ['✗', 'Not connected'], none: ['', 'Not checked'] };
  const kind = v => v == null ? 'none' : v < 10000 ? 'good' : v < 200000 ? 'poor' : 'open';
  let root, state = { on: false, ohms: {} }, wanted = false, timer, study;
  const svg = (tag, props, ...kids) => { const e = document.createElementNS('http://www.w3.org/2000/svg', tag); for (const [k, v] of Object.entries(props)) e.setAttribute(k, v); e.append(...kids); return e; };
  function draw() {
    if (!root) return;
    const live = !!study.recording, z = Object.keys(state.ohms).length ? state.ohms : study.impedance ?? {}, names = Object.keys(at).filter(n => study.channels.some(c => c.name === n)), known = names.filter(n => z[n] != null);
    const count = k => known.filter(n => kind(z[n]) === k).length, lines = 'M525 178V200 M525 200C470 205 462 220 460 250L425 395 M525 200C580 205 588 220 590 250L625 395 M480 240L488 400L484 620 M570 240L562 400L566 620 M525 420L516 620 M525 420L534 620';
    const nodes = names.map(n => {
      const oxi = n === 'SpO2', k = oxi ? (state.on && state.spo2 != null ? (state.spo2 ? 'good' : 'open') : 'none') : kind(z[n]), value = oxi ? { good: 'reading', open: 'no reading', none: '' }[k] : z[n] == null ? '' : k === 'open' ? 'open' : `${(z[n] / 1000).toFixed(z[n] < 9950 ? 1 : 0)} kΩ`, [x, y] = at[n];
      return svg('g', { class: 'lead ' + k, 'data-lead': n }, svg('title', {}, `${n}: ${oxi ? value || 'Not checked' : kinds[k][1]}`), svg('circle', { cx: x, cy: y, r: 16 }), svg('text', { x, y: y + 4, class: 'name' }, n), svg('text', { x: x + 21, y: y - 9, class: 'mark' }, kinds[k][0]), svg('text', { x, y: y + 27, class: 'value' }, value));
    });
    const picture = svg('svg', { viewBox: '0 0 660 640', role: 'img', 'aria-label': `${count('good')} leads good, ${count('poor')} poor, ${count('open')} not connected` },
      svg('g', { class: 'outline' }, svg('circle', { cx: 195, cy: 215, r: 150 }), svg('path', { d: 'M178 66L195 44L212 66 M46 195C28 200 28 250 50 255 M344 195C362 200 362 250 340 255' }), svg('ellipse', { cx: 525, cy: 105, rx: 62, ry: 75 }), svg('path', { d: lines })),
      ...[[195, 28, 'From above'], [14, 120, 'L'], [376, 120, 'R'], [525, 18, 'From the front'], [440, 110, 'R'], [610, 110, 'L']].map(([x, y, t]) => svg('text', { x, y, class: 'side' }, t)), ...nodes);
    const sum = state.on && !known.length ? 'Measuring…' : !known.length ? '' : `${count('good')} good · ${count('poor')} poor · ${count('open')} not connected`;
    const heads = known.filter(n => spots[n]), hint = heads.length > 5 && heads.every(n => kind(z[n]) === 'open') ? 'Every head lead reads as not connected. If some are attached, check the reference and ground electrodes first: without them no lead can be measured.' : '';
    root.replaceChildren(el('div', { className: 'row' }, el('button', { id: 'leadcheck', className: wanted ? 'stop' : 'main', textContent: wanted ? 'Stop checking' : 'Check leads', disabled: !live, onclick: () => set(!wanted) }), el('button', { textContent: document.fullscreenElement === root ? 'Leave full screen' : 'Full screen', onclick: () => document.fullscreenElement ? document.exitFullscreen() : root.requestFullscreen() }), el('strong', { textContent: sum, role: 'status' })),
      el('p', { className: 'muted', textContent: !live ? 'Shows the last check of this study. Leads can be checked during a live session or a recording.' : wanted ? 'A test tone is on. The traces of these leads pause until you stop checking.' : known.length ? 'Last check. Press Check leads to measure again.' : 'Sends a small test tone through the leads. Their traces pause meanwhile.' }),
      ...(hint ? [el('p', { className: 'leadhint', textContent: hint })] : []), picture,
      el('div', { className: 'leadkey' }, ...['good', 'poor', 'open'].map(k => el('span', { className: 'lead ' + k }, el('i', { textContent: kinds[k][0] }), kinds[k][1]))),
      el('p', { className: 'muted', textContent: 'Reference, ground, belts, and pressure cannot be measured. Values are approximate.' }));
  }
  // The amplifier stops the tone by itself when these requests end, for example because the page was closed.
  async function poll() {
    clearTimeout(timer); if (!wanted) return;
    if (!root.isConnected || !study.recording) { set(false); return; }
    try { const s = await api(`studies/${encodeURIComponent(study.id)}/leads`, { on: true }); if (wanted) { state = s; draw(); } } catch (e) { wanted = false; toast(e.message); draw(); return; }
    timer = setTimeout(poll, 700);
  }
  async function set(on) { wanted = on; if (on) { state = { on, ohms: {} }; draw(); poll(); } else { clearTimeout(timer); draw(); try { await api(`studies/${encodeURIComponent(study.id)}/leads`, { on: false }); } catch { /* the recording has ended */ } state.on = false; draw(); } }
  document.addEventListener('fullscreenchange', draw);
  return { show(p, s, start) { if (study?.id !== s.id) state = { on: false, ohms: {} }; study = s; root ??= el('div', { id: 'leads' }); p.replaceChildren(root); draw(); if (start && !wanted) set(true); }, update(s) { study = s; if (root?.isConnected && !wanted) draw(); } };
})();
