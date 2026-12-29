'use strict';
// End of a live session that was started without patient details. Uses the helpers of the page it is part of.
function finishLive(s, resume) {
  const name = el('input', { autocomplete: 'off' }), number = el('input', { autocomplete: 'off' }), d = $('dialog'), url = 'studies/' + encodeURIComponent(s.id);
  const end = action => guard(async () => { d.close(); await api('stop', {}); await api(`${url}/${action}`, { patient: { name: name.value.trim(), id: number.value.trim() } }); action === 'keep' && !s.recording ? location.reload() : location.href = action === 'keep' ? location.pathname + '?study=' + encodeURIComponent(s.id) : '/'; });
  d.replaceChildren(el('h2', { textContent: 'Keep this live session?' }), el('label', {}, 'Name (optional)', name), el('label', {}, 'ID (optional)', number),
    el('div', { className: 'row' }, el('button', { type: 'button', className: 'main', textContent: 'Keep', onclick: end('keep') }), el('button', { type: 'button', textContent: 'Discard', title: 'Deletes the signals of this session', onclick: end('discard') }), el('button', { type: 'button', textContent: resume, onclick: () => d.close() })));
  d.showModal();
}
