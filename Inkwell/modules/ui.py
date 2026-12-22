"""Inkwell palette, its command button and the render job plumbing.
start() / stop() are called from the entry point. Patterns follow the fusion-addin skill:
cleanup-first run, every notify logged, one guarded sender, footer Close, fixed width,
remembered position, blank-on-show nudge, theme follows Fusion."""
import adsk.core, adsk.fusion, os, json, time, subprocess, sys, re, shutil, threading

from . import model, exporter, prefs, job, log, frame, selguard, psdread

app = adsk.core.Application.get()
ui = app.userInterface

CMD_ID = 'jm_InkwellCommand'
PALETTE_ID = 'jm_InkwellPalette'
EVENT_ID = 'jm_InkwellJobDone'
POLL_ID = 'jm_InkwellPoll'
PROGRESS_ID = 'jm_InkwellProgress'
PINS_ID = 'jm_InkwellRestorePin'
COLOR_ID = 'jm_InkwellColorPicked'
POLL_SECS = 1.5                          # tree visibility poll (only works while the palette is open)
PANEL_ID = 'SolidScriptsAddinsPanel'
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # the add-in folder
HTML = os.path.join(HERE, 'assets', 'palette', 'index.html').replace('\\', '/')
RESOURCES = os.path.join(HERE, 'assets', 'icons')
SCRIPT = os.path.join(HERE, 'blender', 'render.py')
W = 320                                  # fixed palette width

_handlers = []                           # (event, handler) pairs, removed in stop()
_poll_stop = None                        # threading.Event of the poll thread
_tree_sig = None                         # last tree signature sent to the palette


def _add(event, handler):
    event.add(handler)
    _handlers.append((event, handler))


# ------------------------------------------------------------------ palette helpers
def palette():
    return ui.palettes.itemById(PALETTE_ID)


def send(action, payload):
    pal = palette()
    if pal and pal.isVisible:
        pal.sendInfoToHTML(action, json.dumps(payload))


def status(msg, kind='info'):
    send('status', {'msg': msg, 'kind': kind})


def ui_theme():
    T = adsk.core.UserInterfaceThemes
    t = app.preferences.generalPreferences.activeUserInterfaceTheme
    return 'light' if t in (T.LightGrayUserInterfaceTheme, T.ClassicUserInterfaceTheme) else 'dark'


def doc_state():
    des = model.active_design()
    if not des:
        return {'hasDesign': False}
    cdir = prefs.cache_dir(app.activeDocument)
    sig_path = os.path.join(cdir, 'signature.txt')
    last = open(sig_path).read() if os.path.exists(sig_path) else None
    return {'hasDesign': True, 'doc': app.activeDocument.name, 'tree': model.tree(des),
            'exported': last is not None and os.path.exists(os.path.join(cdir, 'scene.blend')),
            'stale': last is not None and last != model.signature(des)}


def _send_doc_flags():
    """Just the export / changed state (cheap: no tree), for the Render / Update emphasis."""
    try:
        des = model.active_design()
        if not des:
            return
        cdir = prefs.cache_dir(app.activeDocument)
        sig_path = os.path.join(cdir, 'signature.txt')
        last = open(sig_path).read() if os.path.exists(sig_path) else None
        send('docFlags', {'exported': last is not None and os.path.exists(os.path.join(cdir, 'scene.blend')),
                          'stale': last is not None and last != model.signature(des)})
    except Exception:
        log.debug('doc flags skipped')


def push_all():
    global _tree_sig
    des = model.active_design()
    _tree_sig = model.tree_signature(des) if des else None
    p = prefs.load()
    p['blenderFound'] = job.find_blender(p.get('blenderPath', ''))
    try:
        vp = app.activeViewport
        p['viewportSize'] = [vp.width, vp.height]          # the palette shows the height a custom width gets
    except Exception:
        p['viewportSize'] = None
    try:
        p['lengthUnits'] = des.unitsManager.defaultLengthUnits if des else ''
    except Exception:
        p['lengthUnits'] = ''
    send('state', {'prefs': p, 'doc': doc_state(), 'busy': job.Job.running is not None, 'theme': ui_theme()})


def _limit_width(pal, extra=0):
    pal.setMinimumSize(1, 1)                                  # 0 is refused
    pal.setMaximumSize(W + extra, 10000)
    pal.setMinimumSize(W + extra if extra == 0 else 1, 240)


def _nudge(pal):
    """A floating palette shown after creation keeps a blank page until resized."""
    try:
        w, h = pal.width, pal.height
        _limit_width(pal, extra=1)
        pal.setSize(w + 1, h)
        pal.setSize(w, h)
        _limit_width(pal)
    except Exception:
        log.error('palette nudge failed')


def _save_position(pal):
    try:
        if pal and pal.dockingState == adsk.core.PaletteDockingStates.PaletteDockStateFloating:
            p = prefs.load()
            p['paletteLeft'], p['paletteTop'] = int(pal.left), int(pal.top)
            prefs.save(p)
    except Exception:
        log.error('saving palette position failed')


def show_palette():
    pal = palette()
    if not pal:
        # add(id, name, html, isVisible, showCloseButton, isResizable, width, height)
        pal = ui.palettes.add(PALETTE_ID, 'Inkwell', HTML, False, False, True, W, 640)
        try:
            pal.dockingState = adsk.core.PaletteDockingStates.PaletteDockStateFloating
        except Exception:
            log.error('setting docking state failed')
        _limit_width(pal)
        _add(pal.incomingFromHTML, _Incoming())
        _add(pal.closed, _Closed())
        p = prefs.load()
        if p['paletteLeft'] >= 0 and p['paletteTop'] >= 0:
            try:
                pal.setPosition(p['paletteLeft'], p['paletteTop'])
            except Exception:
                log.error('restoring palette position failed')
    pal.isVisible = True
    _nudge(pal)
    push_all()
    snapshot_selection()
    frame.draw(prefs.load())


def _on_closed(pal):
    close_picker()
    selguard.release()
    frame.clear()
    _save_position(pal)
    try:
        pal.sendInfoToHTML('paletteClosed', '{}')
    except Exception:
        pass
    log.debug('palette closed')


# ------------------------------------------------------------------ rendering
def render_size(p):
    """The render is a centred crop of the viewport with the chosen aspect (Output > Aspect; the
    viewport shows it with dimmed bars), never anything beyond the screen edges. Size sets the
    pixels: the cropped viewport x scale, or a custom width."""
    vp = app.activeViewport
    _, cw, ch = frame.crop(p)
    if p.get('resolution') == 'custom':
        w = int(p['width'])
        return w, max(16, int(round(w * (vp.height * ch) / float(vp.width * cw))))
    s = float(p.get('scale', 1))
    return int(round(vp.width * cw * s)), int(round(vp.height * ch * s))


AO_CMD = 'ViewAmbientOcclusionCommand'
CAPTURE_ID = 'jm_InkwellCapture'
_cap = {}                                  # the capture in flight: path, size, style, callback, phase


def capture_fusion(path, w, h, edges, on_done):
    """The viewport as Fusion shades it, for the 'Fusion shading' composite, then on_done(path or None).

    Plain Shaded (or with Fusion's visible edges when `edges`), transparent background, Fusion's
    screen-space AO off. The AO toggle can't be read, so it is ASSUMED ON (the user's setup): toggled
    for the capture and toggled back after. CommandDefinition.execute() only queues the command until
    this handler returns, so the capture waits for it: commandTerminated of the toggle, or a 1 s
    timer if that never comes. Everything else (style, size) is restored in _capture_finish()."""
    vp = app.activeViewport
    V = adsk.core.VisualStyles
    _cap.clear()
    _cap.update(path=path, w=w, h=h, style=vp.visualStyle, on_done=on_done, phase='waiting', t=time.time())
    selguard.set_capturing(True)
    vp.visualStyle = V.ShadedWithVisibleEdgesOnlyVisualStyle if edges else V.ShadedVisualStyle
    ao = ui.commandDefinitions.itemById(AO_CMD)
    if ao:
        ao.execute()                                         # runs after this handler returns
        _cap['ao'] = True
        threading.Timer(1.0, lambda: app.fireCustomEvent(CAPTURE_ID, '')).start()
    else:
        _capture_now()


def _capture_now():
    if _cap.get('phase') != 'waiting':
        return
    _cap['phase'] = 'capturing'
    vp = app.activeViewport
    ok = False
    try:
        adsk.doEvents(); vp.refresh(); adsk.doEvents()
        # the click that started this can land in the viewport AFTER our handler ran (it selects on
        # the way up), so stray selections are dropped here, right before the capture, too
        drop_stray_selections(at='capture')
        frame.set_visible(False)                             # the frame's bars aren't part of the image
        adsk.doEvents(); vp.refresh(); adsk.doEvents()
        o = adsk.core.SaveImageFileOptions.create(_cap['path'])
        o.width, o.height = _cap['w'], _cap['h']
        o.isBackgroundTransparent = True; o.isAntiAliased = True
        ok = vp.saveAsImageFileWithOptions(o)
        if not ok:
            log.warn('viewport capture failed: rendering without Fusion shading')
    except Exception:
        log.error('viewport capture failed')
    finally:
        _capture_finish(ok)


def _capture_finish(ok):
    vp = app.activeViewport
    frame.set_visible(True)
    try:
        if _cap.get('ao'):
            ui.commandDefinitions.itemById(AO_CMD).execute()  # back on (runs after this handler)
        vp.visualStyle = _cap['style']
    except Exception:
        log.error('restoring the view after the capture failed')
    selguard.set_capturing(False)
    cb, path = _cap.get('on_done'), _cap.get('path')
    _cap.clear()
    if cb:
        cb(path if ok else None)


class _CaptureCommandDone(adsk.core.ApplicationCommandEventHandler):
    def notify(self, args):
        try:
            if args.commandId == AO_CMD and _cap.get('phase') == 'waiting':
                # let the toggle's redraw happen, then capture from a fresh event
                app.fireCustomEvent(CAPTURE_ID, '')
        except Exception:
            log.error('capture command handler failed')


class _CaptureEvent(adsk.core.CustomEventHandler):
    def notify(self, args):
        try:
            _capture_now()
        except Exception:
            log.error('capture step failed')


# ------------------------------------------------------------------ stray selections
# A click on the palette's buttons can fall through to the viewport and select whatever is behind
# them, and Fusion shading then bakes the selection highlight into the render. The page reports
# when the cursor enters it; whatever got selected after that is a stray click and is dropped
# before the capture. Selections made in the viewport beforehand stay.
_sel_snapshot = None


def _sel_key(e):
    try:
        return e.entityToken
    except Exception:
        return None


def snapshot_selection():
    global _sel_snapshot
    try:
        sels = ui.activeSelections
        _sel_snapshot = {_sel_key(sels.item(i).entity) for i in range(sels.count)}
        log.debug('selection snapshot: %d' % len(_sel_snapshot))
    except Exception:
        _sel_snapshot = None


def drop_stray_selections(at='start'):
    try:
        sels = ui.activeSelections
        n = sels.count
        if _sel_snapshot is None:
            log.debug('selections at %s: %d (no snapshot)' % (at, n))
            return
        stray = [sels.item(i).entity for i in range(n)
                 if _sel_key(sels.item(i).entity) not in _sel_snapshot]
        for e in stray:
            sels.removeByEntity(e)
        if stray:
            log.info('dropped %d stray selection(s) at %s' % (len(stray), at))
    except Exception:
        log.debug('stray selection check skipped')


def start_render(mode):
    des = model.active_design()
    if not des:
        status('Open a design first.', 'error'); return
    drop_stray_selections()
    if job.Job.running:
        status('A render is already running.', 'warning'); return
    p = prefs.load()
    blender = job.find_blender(p.get('blenderPath', ''))
    if not blender:
        status('Blender not found. Set its path under Settings.', 'error'); return
    doc = app.activeDocument
    cdir = prefs.cache_dir(doc)
    blend = os.path.join(cdir, 'scene.blend')
    if mode == 'camera' and not os.path.exists(blend):
        mode = 'full'
    t0 = time.time()
    export_msg = ''
    send('busy', {'busy': True})
    if mode == 'full':
        last = [0.0]

        def export_progress(frac, label):
            # the export runs on the main thread: send, then let the palette repaint (throttled)
            now = time.time()
            if now - last[0] > 0.15:
                last[0] = now
                send('progress', {'frac': frac, 'label': 'Export: ' + label})
                adsk.doEvents()
        send('progress', {'frac': 0, 'label': 'Export: starting'})
        adsk.doEvents()
        try:
            info = exporter.export_scene(des, cdir, export_progress)
        except Exception:
            send('busy', {'busy': False})                    # re-enable the buttons, then report
            raise
        with open(os.path.join(cdir, 'signature.txt'), 'w') as f:
            f.write(model.signature(des))
        export_msg = '%d bodies, %.1fs export. ' % (info['bodies'], time.time() - t0)
        log.info('export: %s' % info)
    exporter.write_camera(os.path.join(cdir, 'camera.json'))
    w, h = render_size(p)
    fusion_img = None
    if p.get('fusionShading'):
        # the capture is the viewport's shape already (render_size), so Fusion doesn't reframe it
        status('Capturing Fusion shading...')
        send('progress', {'frac': 0, 'label': 'Capturing Fusion shading'})
        # the whole viewport at the render's pixel density; Blender crops it to the frame
        _, cw, ch = frame.crop(p)
        capture_fusion(os.path.join(cdir, 'fusion_shading.png'), int(round(w / cw)), int(round(h / ch)),
                       bool(p.get('fusionEdges')),
                       lambda img: _launch(des, doc, p, mode, cdir, blend, blender, w, h, img, export_msg))
        return
    _launch(des, doc, p, mode, cdir, blend, blender, w, h, None, export_msg)


def _launch(des, doc, p, mode, cdir, blend, blender, w, h, fusion_img, export_msg):
    """Second half of a render: the job file and Blender. Runs right away, or after the viewport
    capture for Fusion shading (which waits for Fusion's AO toggle)."""
    if p.get('fusionShading') and not fusion_img:
        status('Fusion shading capture failed: rendering without it.', 'warning')
    outdir = os.path.expanduser(p['outputDir'])
    os.makedirs(outdir, exist_ok=True)
    safe = re.sub(r'[^A-Za-z0-9 _.-]', '_', doc.name).strip()
    out = os.path.join(outdir, '%s %s.png' % (safe, time.strftime('%Y-%m-%d %H%M%S')))
    jobdata = {'mode': mode, 'bin': os.path.join(cdir, 'scene.bin'), 'scene': os.path.join(cdir, 'scene.json'),
               'camera': os.path.join(cdir, 'camera.json'), 'blend': blend, 'out': out,
               'width': w, 'height': h, 'cropH': frame.crop(p)[2], 'viewAspect': app.activeViewport.height / float(app.activeViewport.width), 'samples': 256 if p.get('quality') == 'final' else 48, 'denoise': bool(p.get('denoise', True)), 'smoothMeshes': bool(p.get('smoothMeshes', True)), 'glowPx': p['glowPx'], 'glowStrength': p['glowStrength'] / 100.0, 'fusionImage': fusion_img, 'psd': p.get('outputFormat') == 'psd', 'look': {k: p[k] for k in prefs.LOOK}, 'openWhenDone': bool(p.get('openWhenDone')), 'flatMix': p['flatMix'] / 100.0,
               'blendMix': {'multiply': p['blendMultiply'] / 100.0, 'linearBurn': p['blendLinearBurn'] / 100.0,
                         'colorBurn': p['blendColorBurn'] / 100.0}, 'shadowTint': p['shadowTint'], 'shadowLocal': p['shadowLocal'] / 100.0, 'shadowHueShift': p['shadowHueShift'],
               'detailPx': p['detailPx'], 'lineColor': p['lineColor'], 'lineOpacity': p['lineOpacity'] / 100.0, 'intersections': p['intersections'], 'silhouetteWeight': p['silhouetteWeight'],
               'highlight': p['highlight'], 'highlightSize': p['highlightSize'], 'highlightSoft': p['highlightSoft'] / 100.0,
               'highlightOpacity': p['highlightOpacity'] / 100.0, 'highlightColor': p['highlightColor'], 'boldPx': p['boldPx'], 'assemblyStroke': p['assemblyStroke'],
               'assemblyPx': p['assemblyPx'], 'boldColor': p['boldColor'], 'assemblyColor': p['assemblyColor'], 'boldOpacity': p['boldOpacity'] / 100.0, 'assemblyOpacity': p['assemblyOpacity'] / 100.0, 'background': p['background'], 'creaseDeg': p['creaseDeg'],
               'ground': p['ground'], 'groundHeight': None if p['groundAuto'] else
               des.unitsManager.convert(p['groundHeight'], des.unitsManager.defaultLengthUnits, 'cm'), 'bounces': 1 if p['bounce'] else 0, 'aoStrength': p['aoStrength'] / 100.0,
               'exposure': p['exposure'], 'key': p['key'] / 100.0, 'groundBlocks': not p['groundBounce'],
               **model.render_flags(des)}
    jp = os.path.join(cdir, 'job.json')
    with open(jp, 'w') as f:
        json.dump(jobdata, f, indent=1)
    send('progress', {'frac': 0, 'label': 'Starting Blender'})
    job.Job(app, EVENT_ID, blender, SCRIPT, jp, blend=blend if mode == 'camera' else None,
            progress_id=PROGRESS_ID).start()
    log.info('render started: %s %dx%d' % (mode, w, h))
    status(export_msg + 'Rendering %d x %d...' % (w, h))
    send('busy', {'busy': True})


# ------------------------------------------------------------------ Photoshop
# The PSD is written by Blender (blender/psdwriter.py). Photoshop is only scripted for Pull look,
# over Apple Events (`do javascript`); the first time, macOS asks to let Fusion control Photoshop.
PS_ID = 'com.adobe.Photoshop'
PS_DONE_ID = 'jm_InkwellPhotoshop'


def _photoshop(code, timeout=60):
    """Run JavaScript in Photoshop (macOS); returns (ok, result or error)."""
    src = 'tell application id "%s" to do javascript "%s"' % (PS_ID, code.replace('\\', '\\\\').replace('"', '\\"'))
    r = subprocess.run(['osascript', '-e', src], capture_output=True, text=True, timeout=timeout)
    return r.returncode == 0, (r.stdout if r.returncode == 0 else r.stderr).strip()


# Pull look: the look of an Inkwell PSD back into the settings. From the front Photoshop document
# (unsaved changes included), or from a PSD file when there isn't one or the user picks a file.
# Every layer's opacity, visibility and Solid Color fill, as psdread.read() returns them.
# One line when sent: no // comments in here.
PULL_JSX = r"""(function () {
  if (app.documents.length == 0) return 'null';
  var S = stringIDToTypeID, d = app.activeDocument, path = '', ins = '', out = [];
  function q(t) { return '"' + String(t).replace(/\\/g, '\\\\').replace(/"/g, '\\"').replace(/[\r\n\t]/g, ' ') + '"'; }
  function fill(l) {
    try {
      if (l.kind != LayerKind.SOLIDFILL) return 'null';
      var ref = new ActionReference(); ref.putIdentifier(charIDToTypeID('Lyr '), l.id);
      var c = executeActionGet(ref).getList(S('adjustment')).getObjectValue(0).getObjectValue(S('color'));
      var sc = new SolidColor();
      if (c.hasKey(S('red'))) { sc.rgb.red = c.getDouble(S('red')); sc.rgb.green = c.getDouble(S('grain')); sc.rgb.blue = c.getDouble(S('blue')); }
      else if (c.hasKey(S('hue'))) { sc.hsb.hue = c.getUnitDoubleValue(S('hue')); sc.hsb.saturation = c.getDouble(S('saturation')); sc.hsb.brightness = c.getDouble(S('brightness')); }
      else return 'null';
      return q('#' + String(sc.rgb.hexValue).toLowerCase());
    } catch (e) { return 'null'; }
  }
  function walk(p) {
    for (var i = 0; i < p.layers.length; i++) {
      var l = p.layers[i];
      if (l.typename == 'LayerSet') walk(l);
      else out.push(q(l.name) + ':{"opacity":' + l.opacity + ',"visible":' + (l.visible ? 'true' : 'false') + ',"color":' + fill(l) + '}');
    }
  }
  try { path = d.fullName.fsName; } catch (e) { path = d.name; }
  try { ins = d.info.instructions; } catch (e) {}
  walk(d);
  return '{"path":' + q(path) + ',"instructions":' + q(ins) + ',"layers":{' + out.join(',') + '}}';
})();"""

# layer -> (opacity setting, colour setting, the switch that hiding the layer turns off)
PULL_LAYERS = {'Flat color': ('flatMix', None, None),
               'Shadow - Multiply': ('blendMultiply', None, None),
               'Shadow - Linear Burn': ('blendLinearBurn', None, None),
               'Shadow - Color Burn': ('blendColorBurn', None, None),
               'Highlight': ('highlightOpacity', 'highlightColor', 'highlight'),
               'Toon lines': ('lineOpacity', 'lineColor', None),
               'Bold outlines': ('boldOpacity', 'boldColor', None),
               'Assembly stroke': ('assemblyOpacity', 'assemblyColor', 'assemblyStroke')}
# opacities that older PSDs carry in the layer pixels
PULL_BAKED = ('highlightOpacity', 'lineOpacity', 'boldOpacity', 'assemblyOpacity')


def _look_from(r):
    """Settings from a read PSD ({layers, instructions}), or None when it isn't an Inkwell one."""
    layers = (r or {}).get('layers') or {}
    stored = {}
    m = re.match(r'(?:Inkwell|NPRender) (\{.*\})\s*$', (r or {}).get('instructions') or '', re.S)
    if m:
        try:
            stored = json.loads(m.group(1))
        except ValueError:
            log.warn('the settings stored in the PSD could not be read: layers only')
    if not m and not any(k.startswith('Shadow - ') for k in layers):
        return None
    look = stored.get('look') if isinstance(stored.get('look'), dict) else None
    out = {k: v for k, v in (look or {}).items() if k in prefs.LOOK}
    for name, (okey, ckey, switch) in PULL_LAYERS.items():
        L = layers.get(name)
        if not L:
            continue
        op = float(L['opacity']) if L['visible'] else 0.0
        if switch and not L['visible']:
            out[switch] = False                       # hidden = off; its opacity stays for next time
        elif look is None:
            out[okey] = float(round(op * (float(stored.get(okey, 1.0)) if okey in PULL_BAKED else 1.0)))
        elif abs(op - min(100.0, float(look.get(okey, 100.0)))) > 0.3:
            out[okey] = float(round(op))              # only if it was moved: PSDs store 256 steps
        if ckey and L.get('color'):
            out[ckey] = L['color']
    glow = layers.get('Emissive glow')
    if glow and look:
        if not glow['visible']:
            out['glowPx'] = 0.0
        elif glow['opacity'] < 99.7:                  # the glow layer is drawn at its strength
            out['glowStrength'] = float(round(float(look.get('glowStrength', 60.0)) * glow['opacity'] / 100.0))
    return out or None


def _apply_look(look, source):
    for k, v in look.items():
        prefs.set_value(k, v)
    push_all()
    log.info('pulled %d settings from %s' % (len(look), source))
    status('Pulled the look from %s' % os.path.basename(source or 'Photoshop'), 'success')


def pull_look(pick=False):
    """pick: go straight to the file dialog. The dialog opens from the custom event, not from the
    palette's own message handler."""
    def fire(**d):
        app.fireCustomEvent(PS_DONE_ID + 'Pull', json.dumps(d))

    def work():
        try:
            r = subprocess.run(['osascript', '-e', 'application id "%s" is running' % PS_ID],
                               capture_output=True, text=True, timeout=20)      # doesn't launch it
            if r.stdout.strip() != 'true':
                return fire(pick='Photoshop is not running')
            ok, msg = _photoshop(code=PULL_JSX.replace('\n', ' '), timeout=60)
            if not ok:
                return fire(pick='Photoshop could not be read (%s)' % msg[-120:])
            d = json.loads(msg)
            if d is None:
                return fire(pick='No document is open in Photoshop')
            fire(doc=d)
        except Exception as e:
            fire(pick='Photoshop could not be read (%r)' % e)

    if pick or sys.platform != 'darwin':
        fire(pick='')
    else:
        status('Reading the look from Photoshop...')
        threading.Thread(target=work, daemon=True, name='InkwellPull').start()


def _pick_psd(why):
    status((why + ': pick a PSD.') if why else 'Pick an Inkwell PSD.')
    dlg = ui.createFileDialog()
    dlg.title = 'Pull look from an Inkwell PSD'
    dlg.filter = 'Photoshop (*.psd)'
    dlg.isMultiSelectEnabled = False
    d = os.path.expanduser(prefs.load()['outputDir'])
    if os.path.isdir(d):
        dlg.initialDirectory = d
    if dlg.showOpen() != adsk.core.DialogResults.DialogOK:
        status('')
        return
    path = dlg.filename
    try:
        look = _look_from(psdread.read(path))
    except Exception:
        log.error('reading %s failed' % path)
        status('Could not read %s: see the Text Commands window.' % os.path.basename(path), 'error')
        return
    if look:
        _apply_look(look, path)
    else:
        status('%s has no Inkwell layers.' % os.path.basename(path), 'warning')


class _PullDone(adsk.core.CustomEventHandler):
    def notify(self, args):
        try:
            d = json.loads(args.additionalInfo)
            if 'doc' in d:
                look = _look_from(d['doc'])
                if look:
                    _apply_look(look, d['doc'].get('path'))
                    return
                d = {'pick': 'The front Photoshop document is not an Inkwell PSD'}
            _pick_psd(d.get('pick') or '')
        except Exception:
            log.error('pull look failed')
            status('Pull look failed: see the Text Commands window.', 'error')


def open_path(path):
    if sys.platform == 'darwin':
        subprocess.Popen(['open', path])
    elif sys.platform == 'win32':
        os.startfile(path)


# ------------------------------------------------------------------ palette actions
def _on_ready(d):
    pal = palette()
    if pal:
        _nudge(pal)
    push_all()


def _on_set_flag(d):
    model.set_flag(model.active_design(), d['key'], d['flag'], d['value'])
    push_all()


def _on_set_pref(d):
    prefs.set_value(d['key'], d['value'])
    if d['key'] in ('aspect', 'showFrame'):
        frame.draw(prefs.load())
    if d['key'] == 'blenderPath':
        push_all()


# ------------------------------------------------------------------ native colour picker
# The palette's <input type=color> opens Chromium's own picker, not the system one. On macOS,
# AppleScript's `choose color` opens the real NSColorPanel (eyedropper, crayons, saved swatches),
# modal in its own process: run it on a thread and come back through a custom event.
def _hex_to_rgb16(h):
    try:
        return [int(h[i:i + 2], 16) * 257 for i in (1, 3, 5)]
    except Exception:
        return [0, 0, 0]


def _fusion_app_path():
    """The running Fusion .app bundle (sys.executable lives inside it), to hand focus back."""
    p = sys.executable
    i = p.find('.app/')
    return p[:i + 4] if i > 0 else None


def _pick_mac(key, current):
    r, g, b = _hex_to_rgb16(current)
    value = None
    try:
        res = subprocess.run(['osascript', '-e', 'activate',
                              '-e', 'choose color default color {%d, %d, %d}' % (r, g, b)],
                             capture_output=True, text=True, timeout=600)
        if res.returncode == 0:
            c = [int(x) for x in res.stdout.strip().split(',')]
            value = '#%02x%02x%02x' % tuple(min(255, round(x / 257)) for x in c[:3])
        elif '-128' not in res.stderr:                    # -128 = the user pressed Cancel
            log.warn('choose color failed: %s' % res.stderr.strip())
    except Exception:
        log.error('choose color failed')
    fusion = _fusion_app_path()
    if fusion:
        subprocess.run(['open', '-a', fusion], capture_output=True)   # focus back to Fusion
    app.fireCustomEvent(COLOR_ID, json.dumps({'key': key, 'value': value}))


def _pick_windows(current):
    import ctypes
    from ctypes import wintypes

    class CHOOSECOLOR(ctypes.Structure):
        _fields_ = [('lStructSize', wintypes.DWORD), ('hwndOwner', wintypes.HWND),
                    ('hInstance', wintypes.HWND), ('rgbResult', wintypes.DWORD),
                    ('lpCustColors', ctypes.POINTER(wintypes.DWORD)), ('Flags', wintypes.DWORD),
                    ('lCustData', wintypes.LPARAM), ('lpfnHook', ctypes.c_void_p),
                    ('lpTemplateName', wintypes.LPCWSTR)]
    r, g, b = (int(current[i:i + 2], 16) for i in (1, 3, 5))
    cust = (wintypes.DWORD * 16)()
    cc = CHOOSECOLOR(ctypes.sizeof(CHOOSECOLOR), None, None, r | (g << 8) | (b << 16), cust, 0x3, 0, None, None)
    if not ctypes.windll.comdlg32.ChooseColorW(ctypes.byref(cc)):
        return None
    v = cc.rgbResult
    return '#%02x%02x%02x' % (v & 255, (v >> 8) & 255, (v >> 16) & 255)


# The fast path on macOS: a tiny Swift helper (tools/colorpicker.swift) that opens the colour
# panel itself. osascript's `choose color` needs `activate` to come to the front, and that alone
# takes ~2 s; the helper opens in a fraction of a second and streams the colour live while you
# drag, so the swatch (and a later Update) follow the panel. Built once with swiftc into
# prefs.base_dir()/bin, on a thread at start-up; until it exists, osascript is the fallback.
PICKER_SRC = os.path.join(HERE, 'native', 'colorpicker.swift')
PICK_TITLES = {'lineColor': 'Toon line color', 'boldColor': 'Bold outline color',
               'assemblyColor': 'Assembly stroke color', 'shadowTint': 'Shadow tint'}
_picker_proc = None


def _picker_bin():
    return os.path.join(prefs.base_dir(), 'bin', 'npr_colorpicker')


def _picker_ready():
    b = _picker_bin()
    return os.path.exists(b) and os.path.getmtime(b) >= os.path.getmtime(PICKER_SRC)


def build_picker():
    """Compile the helper if it's missing or older than its source (runs on a thread)."""
    if sys.platform != 'darwin' or _picker_ready():
        return
    b = _picker_bin()
    os.makedirs(os.path.dirname(b), exist_ok=True)
    try:
        r = subprocess.run(['xcrun', 'swiftc', '-O', PICKER_SRC, '-o', b + '.tmp'],
                           capture_output=True, text=True, timeout=300)
        if r.returncode == 0:
            os.replace(b + '.tmp', b)
            log.info('colour picker built')
        else:
            log.warn('colour picker build failed (using osascript): %s' % r.stderr.strip()[-300:])
    except Exception:
        log.warn('colour picker build skipped: no Command Line Tools? (using osascript)')


def close_picker():
    global _picker_proc
    p, _picker_proc = _picker_proc, None
    if p and p.poll() is None:
        try:
            p.kill()
        except Exception:
            pass


def _pick_live(key, current):
    """Run the helper; forward its colours (at most ~20 a second) through the custom event."""
    global _picker_proc
    close_picker()                                         # one panel at a time: last click wins
    p = subprocess.Popen([_picker_bin(), current, PICK_TITLES.get(key, 'Color')], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1)
    _picker_proc = p
    last_fire, pending = 0.0, None
    for line in p.stdout:
        v = line.strip()
        if not re.fullmatch(r'#[0-9a-f]{6}', v):
            continue
        pending = v
        if time.time() - last_fire > 0.05:
            app.fireCustomEvent(COLOR_ID, json.dumps({'key': key, 'value': v}))
            last_fire, pending = time.time(), None
    if pending:
        app.fireCustomEvent(COLOR_ID, json.dumps({'key': key, 'value': pending}))
    if p.wait() > 0 and last_fire == 0:                    # crashed at launch (not killed): old way
        log.warn('colour picker helper failed (%d); using osascript' % p.returncode)
        _pick_mac(key, current)


def _on_pick_color(d):
    key = d.get('key')
    if key not in prefs.DEFAULTS:
        return
    current = prefs.load().get(key, '#808080')
    if sys.platform == 'darwin':
        target = _pick_live if _picker_ready() else _pick_mac
        threading.Thread(target=target, args=(key, current), daemon=True, name='InkwellColor').start()
    elif sys.platform == 'win32':
        value = _pick_windows(current)                    # modal on the main thread, like Fusion's own
        if value:
            prefs.set_value(key, value)
            send('colorPicked', {'key': key, 'value': value})


class _ColorPicked(adsk.core.CustomEventHandler):
    def notify(self, args):
        try:
            d = json.loads(args.additionalInfo)
            if d.get('value'):
                prefs.set_value(d['key'], d['value'])
                send('colorPicked', d)
        except Exception:
            log.error('colour pick failed')


def _on_cancel(d):
    if job.Job.running:
        job.Job.running.cancel()
        status('Cancelling...', 'warning')


def _on_close(d):
    pal = palette()
    if pal:
        _on_closed(pal)        # same cleanup as Fusion's close box
        pal.isVisible = False


def _on_clear_cache(d):
    doc = app.activeDocument
    if not doc:
        return
    cdir = prefs.cache_dir(doc)
    for name in ('meshcache', 'scene.blend', 'signature.txt'):
        p = os.path.join(cdir, name)
        if os.path.isdir(p):
            shutil.rmtree(p, ignore_errors=True)
        elif os.path.exists(p):
            os.remove(p)
    log.info('mesh cache cleared for %s' % doc.name)
    status('Mesh cache cleared: the next Render re-meshes every body.', 'success')
    push_all()


ACTIONS = {
    'ready': _on_ready,
    'refresh': lambda d: push_all(),
    'setFlag': _on_set_flag,
    'setPref': _on_set_pref,
    'pullLook': lambda d: pull_look(bool(d.get('pick'))),
    'docFlags': lambda d: _send_doc_flags(),
    'selSnapshot': lambda d: snapshot_selection(),
    'selGuard': lambda d: selguard.set_hover(d.get('on')),
    'pickColor': _on_pick_color,
    'render': lambda d: start_render(d.get('mode', 'full')),
    'cancel': _on_cancel,
    'openFolder': lambda d: open_path(os.path.expanduser(prefs.load()['outputDir'])),
    'close': _on_close,
    'clearCache': _on_clear_cache,
}


# ------------------------------------------------------------------ handlers (every notify logs and tells the user)
class _Incoming(adsk.core.HTMLEventHandler):
    def notify(self, args):
        action = '?'
        try:
            a = adsk.core.HTMLEventArgs.cast(args)
            action = a.action
            if action == 'response':
                return
            data = json.loads(a.data) if a.data else {}
            fn = ACTIONS.get(action)
            if fn is None:
                log.warn('unknown palette action %r' % action)
                return
            fn(data)
            a.returnData = 'OK'
        except Exception:
            log.error('palette action %r failed' % action)
            status('%s failed. See the Text Commands window for details.' % action, 'error')


class _Closed(adsk.core.UserInterfaceGeneralEventHandler):
    def notify(self, args):
        try:
            _on_closed(palette())
        except Exception:
            log.error('palette closed handler failed')


class _DocActivated(adsk.core.DocumentEventHandler):
    def notify(self, args):
        try:
            pal = palette()
            if pal and pal.isVisible:        # closed palette: stay silent
                push_all()
                frame.draw(prefs.load())
        except Exception:
            log.error('document activated handler failed')


class _JobDone(adsk.core.CustomEventHandler):
    def notify(self, args):
        try:
            res = json.loads(args.additionalInfo)
            send('busy', {'busy': False})
            if res.get('ok'):
                out = res['info']['out']
                how = 'Recomposited' if res['info'].get('recomposite') else 'Done'
                log.info('render done in %.1fs: %s' % (res['secs'], out))
                p = prefs.load()
                if p.get('outputFormat') == 'psd':
                    psd = os.path.splitext(out)[0] + '.psd'
                    status('%s in %.1fs: %s + PSD' % (how, res['secs'], os.path.basename(out)), 'success')
                    if p.get('openWhenDone') and os.path.exists(psd):
                        open_path(psd)
                else:
                    status('%s in %.1fs: %s' % (how, res['secs'], os.path.basename(out)), 'success')
                    if p.get('openWhenDone'):
                        open_path(out)
            else:
                log.warn('render failed: %s' % (res.get('log') or '')[-2000:])
                status('Render failed. ' + (res.get('log') or '')[-400:], 'error')
            pal = palette()
            if pal and pal.isVisible:
                push_all()
        except Exception:
            log.error('job done handler failed')
            ui.messageBox('Inkwell: the render finished but its result could not be read.\n'
                          'See the Text Commands window for details.')


class _Progress(adsk.core.CustomEventHandler):
    def notify(self, args):
        try:
            send('progress', json.loads(args.additionalInfo))
        except Exception:
            log.debug('progress update skipped')


_vp_size = None


class _Poll(adsk.core.CustomEventHandler):
    """Fusion has no visibility-changed event: compare a cheap tree signature and resend the tree
    when the light bulbs, names or structure changed."""
    def notify(self, args):
        global _tree_sig
        try:
            pal = palette()
            if not (pal and pal.isVisible):
                return
            global _vp_size
            vp = app.activeViewport
            if vp and [vp.width, vp.height] != _vp_size:       # window or panels resized: new shape
                _vp_size = [vp.width, vp.height]
                send('viewport', {'size': _vp_size})
                frame.draw(prefs.load())
            des = model.active_design()
            if not des:
                return
            sig = model.tree_signature(des)
            if sig != _tree_sig:
                _tree_sig = sig
                send('tree', {'tree': model.tree(des)})
                _send_doc_flags()
        except Exception:
            log.debug('tree poll skipped')               # e.g. mid-recompute; next tick retries


def _poll_loop(stop_ev):
    while not stop_ev.wait(POLL_SECS):
        try:
            app.fireCustomEvent(POLL_ID, '')
        except Exception:
            pass


class _ShowExecute(adsk.core.CommandEventHandler):
    def notify(self, args):
        try:
            show_palette()
        except Exception:
            log.error('opening the palette failed')
            ui.messageBox('Inkwell could not open its palette. See the Text Commands window for details.')


class _ShowCreated(adsk.core.CommandCreatedEventHandler):
    def notify(self, args):
        try:
            cmd = args.command
            cmd.isRepeatable = False
            _add(cmd.execute, _ShowExecute())
        except Exception:
            log.error('command created handler failed')


# ------------------------------------------------------------------ toolbar pin
# Our button is deleted and recreated on every start, and Fusion forgets a pin on a control that was
# deleted: the user's "Pin to toolbar" vanished after each Stop/Run. Remember it ourselves.
def _pin_path():
    return os.path.join(prefs.base_dir(), 'toolbar.json')


def _control():
    panel = ui.allToolbarPanels.itemById(PANEL_ID)
    return adsk.core.CommandControl.cast(panel.controls.itemById(CMD_ID)) if panel else None


def save_pin():
    ctl = _control()
    if ctl:
        with open(_pin_path(), 'w') as f:
            json.dump({'pinned': bool(ctl.isPromoted)}, f)


def restore_pin():
    """Re-apply the remembered pin; nothing remembered yet: leave Fusion's state alone."""
    try:
        with open(_pin_path()) as f:
            want = bool(json.load(f)['pinned'])
    except (OSError, ValueError, KeyError):
        return
    ctl = _control()
    if ctl and ctl.isPromoted != want:
        ctl.isPromoted = want


class _RestorePin(adsk.core.CustomEventHandler):
    def notify(self, args):
        try:
            restore_pin()
        except Exception:
            log.error('restoring the toolbar pin failed')


# ------------------------------------------------------------------ lifecycle
def _cleanup():
    """Remove anything a crashed or reloaded run left behind."""
    pal = palette()
    if pal:
        pal.deleteMe()
    panel = ui.allToolbarPanels.itemById(PANEL_ID)
    ctl = panel.controls.itemById(CMD_ID) if panel else None
    if ctl:
        ctl.deleteMe()
    d = ui.commandDefinitions.itemById(CMD_ID)
    if d:
        d.deleteMe()
    for eid in (EVENT_ID, POLL_ID, PROGRESS_ID, PINS_ID, CAPTURE_ID, COLOR_ID, PS_DONE_ID + 'Pull'):
        try:
            app.unregisterCustomEvent(eid)
        except Exception:
            pass


def start():
    _cleanup()
    cmd = ui.commandDefinitions.addButtonDefinition(
        CMD_ID, 'Inkwell', 'Arctic-style AO, toon lines and flat renders via Blender', RESOURCES)
    _add(cmd.commandCreated, _ShowCreated())
    panel = ui.allToolbarPanels.itemById(PANEL_ID)
    if panel:
        panel.controls.addCommand(cmd)
    # the user's pin: now, and again once Fusion has finished its own start-up toolbar restore
    # (a custom event fires after start() returns)
    try:
        restore_pin()
        _add(app.registerCustomEvent(PINS_ID), _RestorePin())
        app.fireCustomEvent(PINS_ID, '')
    except Exception:
        log.error('toolbar pin restore failed')
    ev = app.registerCustomEvent(EVENT_ID)
    _add(ev, _JobDone())
    _add(app.documentActivated, _DocActivated())
    _add(app.registerCustomEvent(PROGRESS_ID), _Progress())
    _add(app.registerCustomEvent(CAPTURE_ID), _CaptureEvent())
    _add(app.registerCustomEvent(COLOR_ID), _ColorPicked())
    _add(app.registerCustomEvent(PS_DONE_ID + 'Pull'), _PullDone())
    _add(ui.commandTerminated, _CaptureCommandDone())
    pev = app.registerCustomEvent(POLL_ID)
    _add(pev, _Poll())
    global _poll_stop
    _poll_stop = threading.Event()
    threading.Thread(target=_poll_loop, args=(_poll_stop,), daemon=True, name='InkwellPoll').start()
    threading.Thread(target=build_picker, daemon=True, name='InkwellPickerBuild').start()
    selguard.recover()
    log.info('started')


def stop():
    try:
        save_pin()                                         # before _cleanup() deletes the button
    except Exception:
        log.error('saving the toolbar pin failed')
    if _poll_stop:
        _poll_stop.set()                                   # thread exits before its next fire
    if job.Job.running:
        job.Job.running.cancel()
    pal = palette()
    if pal:
        _save_position(pal)
    for event, handler in reversed(_handlers):
        try:
            event.remove(handler)
        except Exception:
            pass
    _handlers.clear()
    close_picker()
    frame.clear()
    selguard.release()
    _cleanup()
    log.info('stopped')
