const FLAGS = ['toon', 'ao', 'color', 'bold'];
let prefs = {};
let collapsed = new Set();
let closed = false;
try { collapsed = new Set(JSON.parse(localStorage.getItem('npr_collapsed') || '[]')); } catch (e) {}

function send(action, data) {
  if (closed) return;
  if (window.adsk && window.adsk.fusionSendData) window.adsk.fusionSendData(action, JSON.stringify(data || {}));
}

window.fusionJavaScriptHandler = {
  handle(action, data) {
    try {
      const d = data ? JSON.parse(data) : {};
      if (action === 'state') { closed = false; applyState(d); }
      else if (action === 'tree') renderTree(d.tree);
      else if (action === 'status') setStatus(d.msg, d.kind);
      else if (action === 'busy') setBusy(d.busy);
      else if (action === 'progress') setProgress(d.frac, d.label);
      else if (action === 'paletteClosed') closed = true;
      else if (action === 'docFlags') setDocFlags(d);
      else if (action === 'viewport') { prefs.viewportSize = d.size; showCustomHeight(); }
      else if (action === 'colorPicked') { prefs[d.key] = d.value; paintSwatches(); if (typeof syncLook === 'function') syncLook(); }     // go quiet until the next 'state'
    } catch (e) { console.error(e); }
    return 'OK';
  }
};

function setStatus(msg, kind) {
  const el = document.getElementById('status');
  el.textContent = msg || '';
  el.title = msg || '';
  el.className = 'status-line ' + (kind && kind !== 'info' ? kind : '');
}

function setProgress(frac, label) {
  document.getElementById('progress').hidden = false;
  document.getElementById('progressBar').style.width = Math.round((frac || 0) * 100) + '%';
  if (label) setStatus(label);
}

function setBusy(b) {
  if (!b) document.getElementById('progress').hidden = true;
  document.getElementById('btnFull').disabled = b;
  document.getElementById('btnCamera').disabled = b;
  document.getElementById('btnCancel').hidden = !b;
}

function applyState(s) {
  document.documentElement.classList.toggle('light', s.theme === 'light');
  const p = s.prefs || {};
  prefs = p;
  document.querySelectorAll('[data-pref]').forEach(el => {
    const v = p[el.dataset.pref];
    if (v === undefined || el === document.activeElement) return;   // never write into the field being edited
    if (el.type === 'checkbox') el.checked = !!v; else el.value = v;
    if (el.type === 'range') fillSlider(el);
  });
  setSeg(!!p.fusionShading);
  paintSwatches();
  toggleStroke();
  toggleHighlight();
  if (typeof fillLooks === 'function') fillLooks();
  document.getElementById('blenderFound').textContent = p.blenderFound ? 'Using ' + p.blenderFound : 'Blender not found';
  toggleSize();
  showCustomHeight();
  document.getElementById('lengthUnits').textContent = p.lengthUnits || 'cm';
  toggleGround();
  toggleFusion();
  const doc = s.doc || {};
  document.getElementById('docName').textContent = doc.hasDesign ? doc.doc : 'No active design';
  setDocFlags(doc);
  setBusy(!!s.busy);
  renderTree(doc.tree);
}

// Render or Update: whichever is the right click right now is the solid (primary) button. Update
// when there's an export and the model hasn't changed since; Render otherwise.
function setDocFlags(doc) {
  document.getElementById('stale').hidden = !doc.stale;
  const upd = !!doc.exported && !doc.stale;
  const bU = document.getElementById('btnCamera'), bR = document.getElementById('btnFull');
  bU.className = upd ? 'btn-solid' : 'btn-outline';
  bR.className = upd ? 'btn-outline' : 'btn-solid';
  bU.title = doc.exported
    ? (doc.stale ? 'The model changed: this renders the previous geometry' : 'Re-render the last export from the current view (the model is unchanged)')
    : 'No export yet: this does a full render';
  bR.title = doc.stale ? 'The model changed since the last export: export and render' : 'Export the model and render';
}

function renderTree(t) {
  const tree = document.getElementById('tree');
  const scroll = tree.scrollTop;
  tree.innerHTML = '';
  if (t) tree.appendChild(renderNode(t, 0));
  tree.scrollTop = scroll;
}

function renderNode(n, depth) {
  const node = document.createElement('div');
  if (!n.visible) node.className = 'hidden-occ';
  const row = document.createElement('div'); row.className = 'row';
  const name = document.createElement('div'); name.className = 'name';
  name.style.paddingLeft = (depth * 12) + 'px';
  const kids = document.createElement('div');
  const hasKids = n.children && n.children.length;
  const tw = document.createElement('span'); tw.className = 'twisty';
  tw.textContent = hasKids ? (collapsed.has(n.key) ? '▶' : '▼') : '';
  tw.onclick = () => {
    if (!hasKids) return;
    collapsed.has(n.key) ? collapsed.delete(n.key) : collapsed.add(n.key);
    try { localStorage.setItem('npr_collapsed', JSON.stringify([...collapsed])); } catch (e) {}
    kids.hidden = collapsed.has(n.key);
    tw.textContent = kids.hidden ? '▶' : '▼';
  };
  const label = document.createElement('span'); label.className = 'label';
  label.textContent = n.name; label.title = n.key;
  name.append(tw, label);
  if (n.bodies) { const c = document.createElement('span'); c.className = 'count'; c.textContent = n.bodies; c.title = n.bodies + ' bodies'; name.append(c); }
  row.appendChild(name);
  FLAGS.forEach(f => {
    const cb = document.createElement('input'); cb.type = 'checkbox';
    const v = n.flags[f];
    cb.checked = v === true; cb.indeterminate = v === 'mixed';
    cb.title = f + (f === 'bold' && hasKids ? ': outline this group as one shape' : '');
    cb.onchange = () => send('setFlag', { key: n.key, flag: f, value: cb.checked });
    row.appendChild(cb);
  });
  node.appendChild(row);
  kids.hidden = collapsed.has(n.key);
  (n.children || []).forEach(c => kids.appendChild(renderNode(c, depth + 1)));
  node.appendChild(kids);
  return node;
}

function toggleFusion() {
  const on = !!prefs.fusionShading;
  document.querySelectorAll('.fusion-only').forEach(e => e.style.display = on ? '' : 'none');
}

function toggleGround() {
  const on = document.querySelector('[data-pref=ground]').checked;
  const auto = document.querySelector('[data-pref=groundAuto]').checked;
  document.querySelectorAll('.ground-only').forEach(e => e.style.display = on ? '' : 'none');
  document.querySelectorAll('.ground-manual').forEach(e => e.style.display = (on && !auto) ? '' : 'none');
}

function showCustomHeight() {
  const el = document.getElementById('customHeight');
  const vs = prefs.viewportSize, w = parseFloat(document.querySelector('[data-pref=width]').value);
  const asp = document.querySelector('[data-pref=aspect]').value;
  const ar = asp === 'viewport' ? (vs && vs[0] ? vs[0] / vs[1] : 0) : asp.split(':').reduce((x, y) => parseFloat(x) / parseFloat(y));
  el.textContent = (ar && w) ? '× ' + Math.round(w / ar) : '× viewport shape';
  document.querySelectorAll('.aspect-only').forEach(e => { e.hidden = asp === 'viewport'; });
}

function toggleSize() {
  const custom = document.querySelector('[data-pref=resolution]').value === 'custom';
  document.querySelectorAll('.custom-only').forEach(e => e.style.display = custom ? '' : 'none');
  document.querySelectorAll('.viewport-only').forEach(e => e.style.display = custom ? 'none' : '');
}

function toggleHighlight() {
  const on = !!document.querySelector('[data-pref=highlight]').checked;
  document.querySelectorAll('.hl-only').forEach(el => { el.hidden = !on; });
}

function toggleStroke() {
  const on = document.querySelector('[data-pref=assemblyStroke]').checked;
  document.querySelectorAll('.stroke-only').forEach(e => e.style.display = on ? '' : 'none');
}

// sliders: the weave track fills to the value (--fill)
function fillSlider(el) {
  const min = parseFloat(el.min), max = parseFloat(el.max), v = parseFloat(el.value);
  el.style.setProperty('--fill', (Math.max(0, Math.min(1, (v - min) / (max - min || 1))) * 100) + '%');
}

// a slider and its number field share one pref: keep the other one in step
function syncTwins(el) {
  document.querySelectorAll('[data-pref="' + el.dataset.pref + '"]').forEach(o => {
    if (o === el) return;
    o.value = el.value;
    if (o.type === 'range') fillSlider(o);
  });
}

// Colour source: Flat | Fusion (the fusionShading pref)
function setSeg(on) {
  document.querySelectorAll('.seg[data-pref-bool] button').forEach(b => b.classList.toggle('on', (b.dataset.value === 'true') === on));
}
document.querySelectorAll('.seg[data-pref-bool] button').forEach(b => b.addEventListener('click', () => {
  const key = b.closest('.seg').dataset.prefBool, v = b.dataset.value === 'true';
  prefs[key] = v; setSeg(v); toggleFusion();
  send('setPref', { key, value: v });
}));

// tabs (the last one is remembered); the tree's column headers open their tab
function showTab(name) {
  document.querySelectorAll('.tab').forEach(t => { const on = t.dataset.tab === name; t.classList.toggle('on', on); t.setAttribute('aria-selected', on); });
  document.querySelectorAll('.pane').forEach(p => p.classList.toggle('on', p.dataset.pane === name));
  document.querySelector('main').scrollTop = 0;
  try { localStorage.setItem('npr_tab', name); } catch (e) {}
}
document.querySelectorAll('.tab').forEach(t => t.addEventListener('click', () => showTab(t.dataset.tab)));
document.querySelectorAll('.col-tab').forEach(t => t.addEventListener('click', () => showTab(t.dataset.goto)));
let firstTab = 'parts';
try { firstTab = localStorage.getItem('npr_tab') || 'parts'; } catch (e) {}
showTab(document.querySelector('.tab[data-tab="' + firstTab + '"]') ? firstTab : 'parts');

const sendTimers = {};
document.querySelectorAll('[data-pref]').forEach(el => {
  const ev = (el.type === 'number' || el.type === 'text' || el.type === 'range') ? 'input' : 'change';   // save while typing / dragging
  el.addEventListener(ev, () => {
    let v = el.type === 'checkbox' ? el.checked : el.value;
    if (el.type === 'number' && !el.checkValidity()) return;          // red underline, nothing saved
    if (el.type === 'number' || el.type === 'range' || el.dataset.pref === 'scale') { v = parseFloat(v); if (isNaN(v)) return; }
    if (el.type === 'range') fillSlider(el);
    if (el.type === 'range' || el.type === 'number') syncTwins(el);
    prefs[el.dataset.pref] = v;
    // a dragged slider fires many events: save the last value after a short pause
    clearTimeout(sendTimers[el.dataset.pref]);
    sendTimers[el.dataset.pref] = setTimeout(() => send('setPref', { key: el.dataset.pref, value: v }), el.type === 'range' ? 120 : 0);
    if (el.dataset.pref === 'resolution') toggleSize();
    if (el.dataset.pref === 'width' || el.dataset.pref === 'aspect') showCustomHeight();
    if (el.dataset.pref === 'ground' || el.dataset.pref === 'groundAuto') toggleGround();
    if (el.dataset.pref === 'assemblyStroke') toggleStroke();
    if (el.dataset.pref === 'highlight') toggleHighlight();
  });
});
document.getElementById('btnFull').onclick = () => send('render', { mode: 'full' });
document.getElementById('btnCamera').onclick = () => send('render', { mode: 'camera' });
document.getElementById('btnCancel').onclick = () => send('cancel');
document.getElementById('btnFolder').onclick = () => send('openFolder');
document.getElementById('btnClose').onclick = () => send('close');
document.getElementById('btnClearCache').onclick = () => send('clearCache');

(function waitForBridge() {
  if (window.adsk && window.adsk.fusionSendData) send('ready', {});
  else setTimeout(waitForBridge, 50);
})();


// ------------------------------------------------------------------ Color look presets
// A look is the shadow blend and shadow color: not the colour source (Flat/Fusion) or the glow,
// so a look works with either source.
const LOOK_KEYS = ['blendMultiply', 'blendLinearBurn', 'blendColorBurn', 'shadowTint', 'shadowLocal', 'shadowHueShift'];
const BUILTIN_LOOKS = {
  'Clean':        { blendMultiply: 100, blendLinearBurn: 0,  blendColorBurn: 0,  shadowTint: '#808080', shadowLocal: 0,   shadowHueShift: 30 },
  'Soft':         { blendMultiply: 60,  blendLinearBurn: 0,  blendColorBurn: 0,  shadowTint: '#808080', shadowLocal: 0,   shadowHueShift: 30 },
  'Painted':      { blendMultiply: 20,  blendLinearBurn: 50, blendColorBurn: 10, shadowTint: '#808080', shadowLocal: 0,   shadowHueShift: 30 },
  'Painted warm': { blendMultiply: 20,  blendLinearBurn: 50, blendColorBurn: 10, shadowTint: '#8a7462', shadowLocal: 0,   shadowHueShift: 30 },
  'Local color':  { blendMultiply: 20,  blendLinearBurn: 50, blendColorBurn: 10, shadowTint: '#808080', shadowLocal: 100, shadowHueShift: 30 },
  'Rich':         { blendMultiply: 30,  blendLinearBurn: 20, blendColorBurn: 50, shadowTint: '#808080', shadowLocal: 60,  shadowHueShift: 40 },
};
const lookSel = document.getElementById('lookPreset');
const lookName = document.getElementById('lookName');

function userLooks() { return (prefs && prefs.colorPresets) || {}; }

function sameLook(a) {
  return LOOK_KEYS.every(k => {
    const x = a[k], y = prefs[k];
    return typeof x === 'number' ? Math.abs(x - parseFloat(y)) < 1e-6 : String(x).toLowerCase() === String(y).toLowerCase();
  });
}

function fillLooks() {
  const user = userLooks();
  let html = '<option value="" disabled>Custom</option><optgroup label="Built-in">';
  for (const n of Object.keys(BUILTIN_LOOKS)) html += '<option value="b:' + esc(n) + '">' + esc(n) + '</option>';
  html += '</optgroup>';
  const names = Object.keys(user).sort();
  if (names.length) {
    html += '<optgroup label="Saved">';
    for (const n of names) html += '<option value="u:' + esc(n) + '">' + esc(n) + '</option>';
    html += '</optgroup>';
  }
  lookSel.innerHTML = html;
  syncLook();
}

function esc(s) { return String(s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])); }

// the select shows the look the current values match (saved looks first), else Custom
function syncLook() {
  let v = '';
  for (const [n, a] of Object.entries(userLooks())) if (sameLook(a)) { v = 'u:' + n; break; }
  if (!v) for (const [n, a] of Object.entries(BUILTIN_LOOKS)) if (sameLook(a)) { v = 'b:' + n; break; }
  lookSel.value = v;
  const row = document.getElementById('lookDeleteRow');
  row.hidden = !v.startsWith('u:');
  if (!row.hidden) document.getElementById('lookDeleteNote').textContent = 'Your saved look';
}

function applyLook(a) {
  for (const k of LOOK_KEYS) {
    if (a[k] === undefined) continue;
    prefs[k] = a[k];
    document.querySelectorAll('[data-pref="' + k + '"]').forEach(el => { el.value = a[k]; if (el.type === 'range') fillSlider(el); });
    send('setPref', { key: k, value: a[k] });
  }
  paintSwatches();
  syncLook();
}

lookSel.addEventListener('change', () => {
  const v = lookSel.value;
  const a = v.startsWith('b:') ? BUILTIN_LOOKS[v.slice(2)] : userLooks()[v.slice(2)];
  if (a) applyLook(a);
});
lookName.addEventListener('input', () => { document.getElementById('btnLookSave').disabled = !lookName.value.trim(); });
document.getElementById('btnLookSave').onclick = () => {
  const n = lookName.value.trim();
  if (!n) return;
  const a = {};
  for (const k of LOOK_KEYS) a[k] = prefs[k];
  const all = Object.assign({}, userLooks(), { [n]: a });
  prefs.colorPresets = all;
  send('setPref', { key: 'colorPresets', value: all });
  lookName.value = ''; document.getElementById('btnLookSave').disabled = true;
  fillLooks();
  setStatus('Saved look "' + n + '"');
};
document.getElementById('btnLookDelete').onclick = () => {
  const v = lookSel.value;
  if (!v.startsWith('u:')) return;
  const all = Object.assign({}, userLooks());
  delete all[v.slice(2)];
  prefs.colorPresets = all;
  send('setPref', { key: 'colorPresets', value: all });
  fillLooks();
  setStatus('Deleted look "' + v.slice(2) + '"');
};
// any edit to a look value re-checks the select
LOOK_KEYS.forEach(k => document.querySelectorAll('[data-pref="' + k + '"]').forEach(el =>
  el.addEventListener(el.type === 'color' ? 'change' : 'input', () => setTimeout(syncLook, 0))));


// ------------------------------------------------------------------ colour swatches
// The system picker (macOS NSColorPanel / Windows ChooseColor) opens on the Fusion side;
// the result comes back as 'colorPicked'.
function paintSwatches() {
  document.querySelectorAll('.swatch').forEach(b => {
    const v = prefs[b.dataset.colorPref] || '#808080';
    b.firstElementChild.style.background = v;
    b.title = 'Pick a colour (' + v + ')';
  });
}
document.querySelectorAll('.swatch').forEach(b => b.addEventListener('click', () => send('pickColor', { key: b.dataset.colorPref })));


// The cursor entering the palette: Fusion notes the viewport selection, so a click that falls
// through a button onto the model (and selects it) can be undone before the capture.
document.documentElement.addEventListener('mouseenter', () => send('selSnapshot'));

// Selection guard: while the cursor is over the palette, Fusion's selection filters are off, so a
// click that falls through to the viewport can't select or highlight the part behind it. Back on
// when the cursor leaves (and after any capture in flight).
document.documentElement.addEventListener('mouseenter', () => send('selGuard', { on: true }));
document.documentElement.addEventListener('mouseleave', () => send('selGuard', { on: false }));
window.addEventListener('blur', () => send('selGuard', { on: false }));

document.getElementById('btnPullLook').onclick = () => send('pullLook');
document.getElementById('btnPullFile').onclick = () => send('pullLook', { pick: true });

// cursor coming to the palette: re-check whether the model changed since the export, so the
// primary button is right when you click (geometry edits don't change the tree the poll watches)
document.documentElement.addEventListener('mouseenter', () => send('docFlags'));
