"""Inkwell palette, its command button and the render job plumbing.
start() / stop() are called from the entry point. Patterns follow the fusion-addin skill:
cleanup-first run, every notify logged, one guarded sender, footer Close, fixed width,
remembered position, blank-on-show nudge, theme follows Fusion."""
import adsk.core, adsk.fusion, os, json, time, subprocess, sys, re, shutil, threading

from . import model, exporter, prefs, job, log, frame, selguard, psdread

app = adsk.core.Application.get()
ui = app.userInterface

# Custom events and UI objects; all removed by _cleanup()
CMD_ID = 'jm_InkwellCommand'
PALETTE_ID = 'jm_InkwellPalette'
EVENT_ID = 'jm_InkwellJobDone'
POLL_ID = 'jm_InkwellPoll'
PROGRESS_ID = 'jm_InkwellProgress'
PINS_ID = 'jm_InkwellRestorePin'
COLOR_ID = 'jm_InkwellColorPicked'
CAPTURE_ID = 'jm_InkwellCapture'
PULL_ID = 'jm_InkwellPulledLook'
POLL_SECS = 1.5                          # tree visibility poll
PANEL_ID = 'SolidScriptsAddinsPanel'
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # the add-in folder
HTML = os.path.join(HERE, 'assets', 'palette', 'index.html').replace('\\', '/')
RESOURCES = os.path.join(HERE, 'assets', 'icons')
SCRIPT = os.path.join(HERE, 'blender', 'render.py')
W = 320                                  # fixed palette width

_handlers = []                           # (event, handler) pairs, removed in stop()
_poll_stop = None                        # threading.Event of the poll thread, while the palette is open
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


# ------------------------------------------------------------------ is the export current?
# signature.txt in the document's cache is the model's fingerprint at its last export. It's written
# only once Blender has built scene.blend from that export (_JobDone): a cancelled or failed Render
# leaves none, so the next one is a full render rather than an Update of the old geometry.
def _signature_file(cdir, pending=False):
    return os.path.join(cdir, 'signature.pending' if pending else 'signature.txt')


def _last_signature(cdir):
    """The exported model's fingerprint, or None without a usable export."""
    path = _signature_file(cdir)
    if not (os.path.exists(path) and os.path.exists(os.path.join(cdir, 'scene.blend'))):
        return None
    with open(path) as f:
        return f.read()


def export_state(des):
    last = _last_signature(prefs.cache_dir(app.activeDocument))
    return {'exported': last is not None, 'stale': last is not None and last != model.signature(des)}


_flags_due = 0.0                         # when send_doc_flags() may look again


def send_doc_flags(now=False):
    """Whether the model changed since the export, for the Render / Update emphasis. It reads every
    body, so on a big assembly it backs off (at most ~5% of the time goes into it) unless now."""
    global _flags_due
    t0 = time.time()
    if t0 < _flags_due and not now:
        return
    try:
        des = model.active_design()
        if des:
            send('docFlags', export_state(des))
    except Exception:
        log.debug('doc flags skipped')
    t1 = time.time()
    _flags_due = t1 + 20 * (t1 - t0)


def doc_state():
    des = model.active_design()
    if not des:
        return {'hasDesign': False}
    return dict(export_state(des), hasDesign=True, doc=app.activeDocument.name, tree=model.tree(des))


def push_all():
    global _tree_sig
    des = model.active_design()
    _tree_sig = model.tree_signature(des) if des else None
    p = prefs.load()
    p['blenderFound'] = job.find_blender(p['blenderPath'])
    try:
        vp = app.activeViewport
        p['viewportSize'] = [vp.width, vp.height]          # the palette shows the height a custom width gets
    except Exception:
        p['viewportSize'] = None
    try:
        p['lengthUnits'] = des.unitsManager.defaultLengthUnits if des else ''
    except Exception:
        p['lengthUnits'] = ''
    send('state', {'prefs': p, 'lookKeys': prefs.LOOK, 'doc': doc_state(), 'busy': job.Job.running is not None, 'theme': ui_theme()})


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
    start_poll()


def _on_closed(pal):
    """Palette closed: from here the add-in is idle (no polling, no overlay, filters back)."""
    stop_poll()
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
    cw, ch = frame.crop(p)
    if p['resolution'] == 'custom':
        w = int(p['width'])
        return w, max(16, int(round(w * (vp.height * ch) / float(vp.width * cw))))
    s = float(p['scale'])
    return int(round(vp.width * cw * s)), int(round(vp.height * ch * s))


AO_CMD = 'ViewAmbientOcclusionCommand'
_capture_next = None                       # what the next capture event runs


def _set_ao(on):
    """Switch Fusion's screen-space AO on or off, at once. Returns what it was (None: couldn't).
    The command's list has two items, On and Off, that can be read and set. (Its execute() toggles
    instead, and only after the current handler: that got out of step, 2026-12-22.)"""
    try:
        items = ui.commandDefinitions.itemById(AO_CMD).controlDefinition.listItems
        was = items.item(0).isSelected
        if was != on:
            items.item(0 if on else 1).isSelected = True
        return was
    except Exception:
        log.error("Fusion's ambient occlusion could not be switched")
        return None


def capture_fusion(path, w, h, edges):
    """The viewport as Fusion shades it, for the 'Fusion shading' composite: plain Shaded (or with
    Fusion's visible edges when `edges`), transparent background, Fusion's own AO off. The view is put
    back as it was. Returns path, or None if it failed."""
    vp = app.activeViewport
    V = adsk.core.VisualStyles
    style, ao, ok = vp.visualStyle, None, False
    try:
        vp.visualStyle = V.ShadedWithVisibleEdgesOnlyVisualStyle if edges else V.ShadedVisualStyle
        ao = _set_ao(False)
        frame.set_visible(False)                             # the frame's bars aren't part of the image
        adsk.doEvents(); vp.refresh(); adsk.doEvents()
        # the click that started this can land in the viewport AFTER its handler ran (it selects on
        # the way up), so stray selections are dropped here, right before the capture, too
        drop_stray_selections(at='capture')
        adsk.doEvents(); vp.refresh(); adsk.doEvents()
        o = adsk.core.SaveImageFileOptions.create(path)
        o.width, o.height = w, h
        o.isBackgroundTransparent = True; o.isAntiAliased = True
        ok = vp.saveAsImageFileWithOptions(o)
    except Exception:
        log.error('viewport capture failed')
    finally:
        if ao:
            _set_ao(True)
        frame.set_visible(True)
        vp.visualStyle = style
    return path if ok else None


class _CaptureEvent(adsk.core.CustomEventHandler):
    """The capture runs from an event of its own, once the click that asked for it is over."""
    def notify(self, args):
        global _capture_next
        fn, _capture_next = _capture_next, None
        try:
            if fn:
                fn()
        except Exception as e:
            _render_failed(e)
        finally:
            selguard.set_capturing(False)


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


def _render_failed(why):
    """A render that ended before Blender started: give the buttons back and say so."""
    log.error('render not started')
    send('busy', {'busy': False})
    status('Render failed: %s. See the Text Commands window for details.' % why, 'error')


def start_render(mode):
    des = model.active_design()
    if not des:
        status('Open a design first.', 'error'); return
    drop_stray_selections()
    if job.Job.running:
        status('A render is already running.', 'warning'); return
    p = prefs.load()
    blender = job.find_blender(p['blenderPath'])
    if not blender:
        status('Blender not found. Set its path under Settings.', 'error'); return
    send('busy', {'busy': True})
    try:
        _export_and_launch(des, app.activeDocument, p, mode, blender)
    except Exception as e:
        _render_failed(e)


def _export_and_launch(des, doc, p, mode, blender):
    """First half of a render: the export (Render only), the camera and the Fusion capture."""
    cdir = prefs.cache_dir(doc)
    if mode == 'camera' and _last_signature(cdir) is None:
        mode = 'full'
    export_msg = ''
    if mode == 'full':
        t0 = time.time()
        if os.path.exists(_signature_file(cdir)):
            os.remove(_signature_file(cdir))                 # until Blender has built the new scene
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
        info = exporter.export_scene(des, cdir, export_progress)
        with open(_signature_file(cdir, pending=True), 'w') as f:
            f.write(model.signature(des))
        export_msg = '%d bodies, %.1fs export. ' % (info['bodies'], time.time() - t0)
        log.info('export: %s' % info)
    exporter.write_camera(os.path.join(cdir, 'camera.json'))
    w, h = render_size(p)

    def launch(fusion_img=None):
        _launch(des, doc, p, mode, cdir, blender, w, h, fusion_img, export_msg)
    if p['fusionShading']:
        # the capture is the viewport's shape already (render_size), so Fusion doesn't reframe it
        status('Capturing Fusion shading...')
        send('progress', {'frac': 0, 'label': 'Capturing Fusion shading'})
        # the whole viewport at the render's pixel density; Blender crops it to the frame
        cw, ch = frame.crop(p)
        global _capture_next
        _capture_next = lambda: launch(capture_fusion(os.path.join(cdir, 'fusion_shading.png'), int(round(w / cw)),
                                                      int(round(h / ch)), p['fusionEdges']))
        selguard.set_capturing(True)
        app.fireCustomEvent(CAPTURE_ID, '')
    else:
        launch()


def _job_settings(des, p, w, h):
    """The palette's settings as the Blender side reads them (blender/): percentages as 0-1, lengths in cm."""
    vp = app.activeViewport
    units = des.unitsManager
    as_is = ('denoise', 'smoothMeshes', 'background', 'exposure', 'shadowTint', 'shadowHueShift', 'glowPx',
             'detailPx', 'lineColor', 'intersections', 'silhouetteWeight', 'creaseDeg',
             'highlight', 'highlightSize', 'highlightColor',
             'boldPx', 'boldColor', 'assemblyStroke', 'assemblyPx', 'assemblyColor', 'ground')
    percent = ('flatMix', 'shadowLocal', 'glowStrength', 'lineOpacity', 'highlightSoft', 'highlightOpacity',
               'boldOpacity', 'assemblyOpacity', 'aoStrength', 'key')
    s = {k: p[k] for k in as_is}
    s.update({k: p[k] / 100.0 for k in percent})
    s.update(model.render_flags(des))
    s.update(width=w, height=h, cropH=frame.crop(p)[1], viewAspect=vp.height / float(vp.width),
             samples=256 if p['quality'] == 'final' else 48,
             bounces=1 if p['bounce'] else 0, groundBlocks=not p['groundBounce'],
             groundHeight=None if p['groundAuto'] else units.convert(p['groundHeight'], units.defaultLengthUnits, 'cm'),
             blendMix={'multiply': p['blendMultiply'] / 100.0, 'linearBurn': p['blendLinearBurn'] / 100.0,
                       'colorBurn': p['blendColorBurn'] / 100.0},
             psd=p['outputFormat'] == 'psd', look={k: p[k] for k in prefs.LOOK})
    return s


def _launch(des, doc, p, mode, cdir, blender, w, h, fusion_img, export_msg):
    """Second half of a render: the job file and Blender. Runs right away, or after the viewport
    capture for Fusion shading."""
    if p['fusionShading'] and not fusion_img:
        status('Fusion shading capture failed: rendering without it.', 'warning')
    outdir = os.path.expanduser(p['outputDir'])
    os.makedirs(outdir, exist_ok=True)
    safe = re.sub(r'[^A-Za-z0-9 _.-]', '_', doc.name).strip()
    in_cache = lambda name: os.path.join(cdir, name)
    settings = _job_settings(des, p, w, h)
    settings.update(mode=mode, scene=in_cache('scene.json'), bin=in_cache('scene.bin'), camera=in_cache('camera.json'),
                    blend=in_cache('scene.blend'), fusionImage=fusion_img,
                    out=os.path.join(outdir, '%s %s.png' % (safe, time.strftime('%Y-%m-%d %H%M%S'))))
    with open(in_cache('job.json'), 'w') as f:
        json.dump(settings, f, indent=1)
    send('progress', {'frac': 0, 'label': 'Starting Blender'})
    job.Job(app, EVENT_ID, PROGRESS_ID, blender, SCRIPT, in_cache('job.json'),
            blend=settings['blend'] if mode == 'camera' else None).start()
    log.info('render started: %s %dx%d' % (mode, w, h))
    status(export_msg + 'Rendering %d x %d...' % (w, h))


# ------------------------------------------------------------------ Pull look (Photoshop)
# The PSD is written by Blender (blender/psdwriter.py). Photoshop is only scripted for Pull look,
# over Apple Events (`do javascript`); the first time, macOS asks to let Fusion control Photoshop.
PS_ID = 'com.adobe.Photoshop'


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

def _apply_look(look, source):
    prefs.update(look)
    push_all()
    log.info('pulled %d settings from %s' % (len(look), source))
    status('Pulled the look from %s' % os.path.basename(source or 'Photoshop'), 'success')


def pull_look(pick=False):
    """pick: go straight to the file dialog. The dialog opens from the custom event, not from the
    palette's own message handler."""
    def fire(**d):
        app.fireCustomEvent(PULL_ID, json.dumps(d))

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
        look = psdread.look_from(psdread.read(path), prefs.LOOK)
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
                look = psdread.look_from(d['doc'], prefs.LOOK)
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


# The fast path on macOS: a tiny Swift helper (native/colorpicker.swift) that opens the colour
# panel itself. osascript's `choose color` needs `activate` to come to the front, and that alone
# takes ~2 s; the helper opens in a fraction of a second and streams the colour live while you
# drag, so the swatch (and a later Update) follow the panel. Built once with swiftc into
# prefs.base_dir()/bin, on a thread at start-up; until it exists, osascript is the fallback.
PICKER_SRC = os.path.join(HERE, 'native', 'colorpicker.swift')
PICK_TITLES = {'lineColor': 'Toon line color', 'boldColor': 'Bold outline color',
               'assemblyColor': 'Assembly stroke color', 'highlightColor': 'Highlight color',
               'shadowTint': 'Shadow tint'}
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


def _on_hover(d):
    """The cursor entered or left the palette (or it lost focus)."""
    selguard.set_hover(d['on'])
    if d['on']:
        snapshot_selection()
        send_doc_flags()
        _frame_back()                                      # it's taken down for a save (_DocLeaving)


def _on_clear_cache(d):
    doc = app.activeDocument
    if not doc:
        return
    if job.Job.running:
        status('A render is using the cache: clear it when that has finished.', 'warning'); return
    shutil.rmtree(prefs.cache_dir(doc), ignore_errors=True)
    log.info('cache cleared for %s' % doc.name)
    status('Cache cleared: the next Render re-meshes every body.', 'success')
    push_all()


ACTIONS = {
    'ready': _on_ready,
    'setFlag': _on_set_flag,
    'setPref': _on_set_pref,
    'setPrefs': lambda d: prefs.update(d['values']),
    'pullLook': lambda d: pull_look(bool(d.get('pick'))),
    'hover': _on_hover,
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


_view_left = None                        # the view when the frame was taken down; None while it's up


def _view_key():
    c = app.activeViewport.camera
    return [round(v, 4) for p in (c.eye, c.target, c.upVector) for v in (p.x, p.y, p.z)] + [round(c.viewExtents, 4)]


def _frame_back():
    global _view_left
    _view_left = None
    frame.ensure(prefs.load())


class _DocLeaving(adsk.core.DocumentEventHandler):
    """A document is about to be saved or closed: take the frame down first. Fusion writes custom
    graphics into the file (whatever the docs say): reopened, the bars sat stuck at the model's origin,
    in no graphics group, so nothing could delete them (2026-12-22). Drawing them again marks the
    document as changed, so they don't come straight back after a save, only once they're needed: the
    view moves (_Poll), the cursor enters the palette or another document is activated."""
    def notify(self, args):
        global _view_left
        try:
            frame.clear()
            _view_left = _view_key()
        except Exception:
            log.error('taking the frame down failed')


class _DocActivated(adsk.core.DocumentEventHandler):
    def notify(self, args):
        global _view_left
        try:
            pal = palette()
            if pal and pal.isVisible:        # closed palette: stay silent
                push_all()
                frame.draw(prefs.load())
                _view_left = None
        except Exception:
            log.error('document activated handler failed')


def _confirm_export(cdir):
    """Blender has rendered the export: its fingerprint now counts (see _signature_file)."""
    pending = _signature_file(cdir, pending=True)
    if os.path.exists(pending):
        os.replace(pending, _signature_file(cdir))


class _JobDone(adsk.core.CustomEventHandler):
    def notify(self, args):
        try:
            res = json.loads(args.additionalInfo)
            send('busy', {'busy': False})
            if res['ok']:
                out = res['info']['out']
                _confirm_export(res['info']['cache'])
                how = 'Recomposited' if res['info'].get('recomposite') else 'Done'
                log.info('render done in %.1fs: %s' % (res['secs'], out))
                log.debug('stages: ' + '; '.join(res['info']['stages']))
                psd = os.path.splitext(out)[0] + '.psd'
                has_psd = os.path.exists(psd)
                status('%s in %.1fs: %s%s' % (how, res['secs'], os.path.basename(out), ' + PSD' if has_psd else ''), 'success')
                if prefs.load()['openWhenDone']:
                    open_path(psd if has_psd else out)
            elif res.get('stopped') == 'cancelled':
                log.info('render cancelled')
                status('Render cancelled.')
            elif res.get('stopped') == 'timeout':
                log.warn('render stopped: over %d min' % (job.TIMEOUT // 60))
                status('Render stopped: it took over %d minutes. Try Draft, or a smaller size.' % (job.TIMEOUT // 60), 'error')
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


_vp_size = None                          # last viewport size sent to the palette


class _Poll(adsk.core.CustomEventHandler):
    """Fusion has no visibility-changed event: compare a cheap tree signature and resend the tree
    when the light bulbs, names or structure changed."""
    def notify(self, args):
        global _tree_sig, _vp_size
        try:
            pal = palette()
            if not (pal and pal.isVisible):
                return
            vp = app.activeViewport
            if vp and [vp.width, vp.height] != _vp_size:       # window or panels resized: new shape
                _vp_size = [vp.width, vp.height]
                send('viewport', {'size': _vp_size})
                frame.draw(prefs.load())
            des = model.active_design()
            if not des:
                return
            if _view_left is not None and _view_key() != _view_left:
                _frame_back()
            sig = model.tree_signature(des)
            if sig != _tree_sig:
                _tree_sig = sig
                send('tree', {'tree': model.tree(des)})
                send_doc_flags(now=True)
        except Exception:
            log.debug('tree poll skipped')               # e.g. mid-recompute; next tick retries


def start_poll():
    global _poll_stop
    stop_poll()
    _poll_stop = threading.Event()
    threading.Thread(target=_poll_loop, args=(_poll_stop,), daemon=True, name='InkwellPoll').start()


def stop_poll():
    if _poll_stop:
        _poll_stop.set()                                   # the thread exits before its next fire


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
    for eid in (EVENT_ID, POLL_ID, PROGRESS_ID, PINS_ID, CAPTURE_ID, COLOR_ID, PULL_ID):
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
    _add(app.registerCustomEvent(EVENT_ID), _JobDone())
    _add(app.documentActivated, _DocActivated())
    _add(app.documentSaving, _DocLeaving())
    _add(app.documentClosing, _DocLeaving())
    _add(app.registerCustomEvent(PROGRESS_ID), _Progress())
    _add(app.registerCustomEvent(CAPTURE_ID), _CaptureEvent())
    _add(app.registerCustomEvent(COLOR_ID), _ColorPicked())
    _add(app.registerCustomEvent(PULL_ID), _PullDone())
    _add(app.registerCustomEvent(POLL_ID), _Poll())
    threading.Thread(target=build_picker, daemon=True, name='InkwellPickerBuild').start()
    selguard.recover()
    log.info('started')


def stop():
    global _capture_next
    try:
        save_pin()                                         # before _cleanup() deletes the button
    except Exception:
        log.error('saving the toolbar pin failed')
    stop_poll()
    if job.Job.running:
        job.Job.running.cancel()
    _capture_next = None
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
