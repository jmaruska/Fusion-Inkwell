const FLAGS = ['toon', 'ao', 'color', 'bold'];
const byId = id => document.getElementById(id);
const controls = key => document.querySelectorAll(key ? '[data-pref="' + key + '"]' : '[data-pref]');
let prefs = {};
let lookKeys = [];                    // every setting a saved look stores (prefs.LOOK)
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
      else if (action === 'paletteClosed') closed = true;     // go quiet until the next 'state'
      else if (action === 'docFlags') setDocFlags(d);
      else if (action === 'viewport') { prefs.viewportSize = d.size; showCustomHeight(); }
      else if (action === 'colorPicked') { prefs[d.key] = d.value; showPrefs(); }
    } catch (e) { console.error(e); }
    return 'OK';
  }
};

function setStatus(msg, kind) {
  const el = byId('status');
  el.textContent = msg || '';
  el.title = msg || '';
  el.className = 'status-line ' + (kind && kind !== 'info' ? kind : '');
}

function setProgress(frac, label) {
  byId('progress').hidden = false;
  byId('progressBar').style.width = Math.round((frac || 0) * 100) + '%';
  if (label) setStatus(label);
}

function setBusy(b) {
  if (!b) byId('progress').hidden = true;
  byId('btnFull').disabled = b;
  byId('btnCamera').disabled = b;
  byId('btnCancel').hidden = !b;
}

function applyState(s) {
  document.documentElement.classList.toggle('light', s.theme === 'light');
  prefs = s.prefs || {};
  lookKeys = s.lookKeys || [];
  fillLooks();
  showPrefs();
  byId('blenderFound').textContent = prefs.blenderFound ? 'Using ' + prefs.blenderFound : 'Blender not found';
  byId('lengthUnits').textContent = prefs.lengthUnits || 'cm';
  const doc = s.doc || {};
  byId('docName').textContent = doc.hasDesign ? doc.doc : 'No active design';
  setDocFlags(doc);
  setBusy(!!s.busy);
  renderTree(doc.tree);
}

// every control follows prefs
function showPrefs() {
  controls().forEach(el => {
    const v = prefs[el.dataset.pref];
    if (v === undefined || el === document.activeElement) return;   // never write into the field being edited
    if (el.type === 'checkbox') el.checked = !!v; else el.value = v;
    if (el.type === 'range') fillSlider(el);
  });
  document.querySelectorAll('.swatch').forEach(b => {
    const v = prefs[b.dataset.colorPref] || '#808080';
    b.firstElementChild.style.background = v;
    b.title = 'Pick a color (' + v + ')';
  });
  showRows();
  syncLook();
}

// rows that depend on another setting
function showRows() {
  const show = (cls, on) => document.querySelectorAll('.' + cls).forEach(el => { el.hidden = !on; });
  document.querySelectorAll('.seg button').forEach(b => b.classList.toggle('on', (b.dataset.value === 'true') === !!prefs.fusionShading));
  show('fusion-only', prefs.fusionShading);
  show('hl-only', prefs.highlight);
  show('stroke-only', prefs.assemblyStroke);
  show('ground-only', prefs.ground);
  show('ground-manual', prefs.ground && !prefs.groundAuto);
  show('aspect-only', prefs.aspect !== 'viewport');
  show('custom-only', prefs.resolution === 'custom');
  show('viewport-only', prefs.resolution !== 'custom');
  showCustomHeight();
}

function showCustomHeight() {
  const vs = prefs.viewportSize, [aw, ah] = prefs.aspect === 'viewport' ? (vs || []) : String(prefs.aspect).split(':').map(Number);
  byId('customHeight').textContent = (aw && ah && prefs.width) ? '× ' + Math.round(prefs.width * ah / aw) : '× viewport shape';
}

// Render or Update: whichever is the right click right now is the solid (primary) button. Update
// when there's an export and the model hasn't changed since; Render otherwise.
function setDocFlags(doc) {
  byId('stale').hidden = !doc.stale;
  const upd = !!doc.exported && !doc.stale;
  const bU = byId('btnCamera'), bR = byId('btnFull');
  bU.className = upd ? 'btn-solid' : 'btn-outline';
  bR.className = upd ? 'btn-outline' : 'btn-solid';
  bU.title = doc.exported
    ? (doc.stale ? 'The model changed: this renders the previous geometry' : 'Re-render the last export from the current view (the model is unchanged)')
    : 'No export yet: this does a full render';
  bR.title = doc.stale ? 'The model changed since the last export: export and render' : 'Export the model and render';
}

function renderTree(t) {
  const tree = byId('tree');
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

// sliders: the weave track fills to the value (--fill)
function fillSlider(el) {
  const min = parseFloat(el.min), max = parseFloat(el.max), v = parseFloat(el.value);
  el.style.setProperty('--fill', (Math.max(0, Math.min(1, (v - min) / (max - min || 1))) * 100) + '%');
}

// a slider and its number field share one pref: keep the other one in step
function syncTwins(el) {
  controls(el.dataset.pref).forEach(o => {
    if (o === el) return;
    o.value = el.value;
    if (o.type === 'range') fillSlider(o);
  });
}

// one setting changed in the page: remember it, save it, and update what depends on it
function setPref(key, value, delay) {
  prefs[key] = value;
  // a dragged slider fires many events: save the last value after a short pause
  clearTimeout(sendTimers[key]);
  sendTimers[key] = setTimeout(() => send('setPref', { key, value }), delay || 0);
  showRows();
  syncLook();
}
const sendTimers = {};

// color source: Flat | Fusion
document.querySelectorAll('.seg button').forEach(b => b.addEventListener('click', () => setPref('fusionShading', b.dataset.value === 'true')));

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

controls().forEach(el => {
  const number = el.type === 'number' || el.type === 'range';
  el.addEventListener(number || el.type === 'text' ? 'input' : 'change', () => {      // save while typing / dragging
    if (el.type === 'number' && !el.checkValidity()) return;          // red underline, nothing saved
    let v = el.type === 'checkbox' ? el.checked : el.value;
    if (number || el.dataset.pref === 'scale') { v = parseFloat(v); if (isNaN(v)) return; }
    if (el.type === 'range') fillSlider(el);
    if (number) syncTwins(el);
    setPref(el.dataset.pref, v, el.type === 'range' ? 120 : 0);
  });
});

byId('btnFull').onclick = () => send('render', { mode: 'full' });
byId('btnCamera').onclick = () => send('render', { mode: 'camera' });
byId('btnCancel').onclick = () => send('cancel');
byId('btnFolder').onclick = () => send('openFolder');
byId('btnClose').onclick = () => send('close');
byId('btnClearCache').onclick = () => send('clearCache');

// ------------------------------------------------------------------ looks
// Built-in looks set the shadow blend and shadow color only, so they suit any drawing and either
// color source. A saved look has everything in lookKeys, like the look stored in a PSD.
const BUILTIN_LOOKS = {
  'Clean':        { blendMultiply: 100, blendLinearBurn: 0,  blendColorBurn: 0,  shadowTint: '#808080', shadowLocal: 0,   shadowHueShift: 30 },
  'Soft':         { blendMultiply: 60,  blendLinearBurn: 0,  blendColorBurn: 0,  shadowTint: '#808080', shadowLocal: 0,   shadowHueShift: 30 },
  'Painted':      { blendMultiply: 20,  blendLinearBurn: 50, blendColorBurn: 10, shadowTint: '#808080', shadowLocal: 0,   shadowHueShift: 30 },
  'Painted warm': { blendMultiply: 20,  blendLinearBurn: 50, blendColorBurn: 10, shadowTint: '#8a7462', shadowLocal: 0,   shadowHueShift: 30 },
  'Local color':  { blendMultiply: 20,  blendLinearBurn: 50, blendColorBurn: 10, shadowTint: '#808080', shadowLocal: 100, shadowHueShift: 30 },
  'Rich':         { blendMultiply: 30,  blendLinearBurn: 20, blendColorBurn: 50, shadowTint: '#808080', shadowLocal: 60,  shadowHueShift: 40 },
};
const lookSel = byId('lookPreset'), lookName = byId('lookName'), lookSave = byId('btnLookSave');

const userLooks = () => prefs.colorPresets || {};

function sameLook(a) {
  return Object.entries(a).every(([k, x]) => typeof x === 'number' ? Math.abs(x - parseFloat(prefs[k])) < 1e-6
                                                                  : String(x).toLowerCase() === String(prefs[k]).toLowerCase());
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
}

function esc(s) { return String(s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])); }

// the select shows the look the current values match (saved looks first), else Custom
function syncLook() {
  // several can match: a full look wins over one that only sets the shadows, the newest among equals
  let v = '', size = 0;
  const consider = (looks, prefix) => Object.entries(looks).forEach(([n, a]) => {
    const keys = Object.keys(a).length;
    if (keys >= size && sameLook(a)) { v = prefix + n; size = keys; }
  });
  consider(BUILTIN_LOOKS, 'b:');
  consider(userLooks(), 'u:');
  lookSel.value = v;
  byId('lookDeleteRow').hidden = !v.startsWith('u:');
}

lookSel.addEventListener('change', () => {
  const v = lookSel.value;
  const a = v.startsWith('b:') ? BUILTIN_LOOKS[v.slice(2)] : userLooks()[v.slice(2)];
  if (!a) return;
  Object.assign(prefs, a);
  showPrefs();
  send('setPrefs', { values: a });
});
lookName.addEventListener('input', () => { lookSave.disabled = !lookName.value.trim(); });

function saveLooks(all, message) {
  prefs.colorPresets = all;
  send('setPref', { key: 'colorPresets', value: all });
  fillLooks();
  syncLook();
  setStatus(message);
}
lookSave.onclick = () => {
  const n = lookName.value.trim();
  if (!n) return;
  lookName.value = ''; lookSave.disabled = true;
  saveLooks({ ...userLooks(), [n]: Object.fromEntries(lookKeys.map(k => [k, prefs[k]])) }, 'Saved look "' + n + '"');
};
byId('btnLookDelete').onclick = () => {
  const n = lookSel.value.slice(2), { [n]: gone, ...rest } = userLooks();
  saveLooks(rest, 'Deleted look "' + n + '"');
};
byId('btnPullLook').onclick = () => send('pullLook');
byId('btnPullFile').onclick = () => send('pullLook', { pick: true });

// ------------------------------------------------------------------ color swatches
// The system picker (macOS NSColorPanel / Windows ChooseColor) opens on the Fusion side; the result
// comes back as 'colorPicked'.
document.querySelectorAll('.swatch').forEach(b => b.addEventListener('click', () => send('pickColor', { key: b.dataset.colorPref })));

// ------------------------------------------------------------------ the cursor
// Fusion hears when the cursor enters or leaves the palette (ui.py _on_hover): it guards the viewport
// against clicks that fall through, and re-checks whether the model changed since the export, so the
// primary button is right when you click.
document.documentElement.addEventListener('mouseenter', () => send('hover', { on: true }));
document.documentElement.addEventListener('mouseleave', () => send('hover', { on: false }));
window.addEventListener('blur', () => send('hover', { on: false }));

(function waitForBridge() {
  if (window.adsk && window.adsk.fusionSendData) send('ready', {});
  else setTimeout(waitForBridge, 50);
})();
