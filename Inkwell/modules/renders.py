"""A render from click to picture: export, camera, Fusion capture, the Blender job and its result."""
import adsk.core, json, os, re, subprocess, sys, time

from . import capture, exporter, frame, job, log, model, prefs, state
from .bridge import app, custom_event, is_open, send, status, ui

DONE_ID = 'jm_InkwellJobDone'
PROGRESS_ID = 'jm_InkwellProgress'
SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'blender', 'render.py')


def render_size(p):
    """The render is a centered crop of the viewport with the chosen aspect (Output > Aspect; the
    viewport shows it with dimmed bars), never anything beyond the screen edges. Size sets the
    pixels: the cropped viewport x scale, or a custom width."""
    vp = app.activeViewport
    cw, ch = frame.crop(p)
    if p['resolution'] == 'custom':
        w = int(p['width'])
        return w, max(16, int(round(w * (vp.height * ch) / float(vp.width * cw))))
    s = float(p['scale'])
    return int(round(vp.width * cw * s)), int(round(vp.height * ch * s))


def _render_failed(why):
    """A render that ended before Blender started: give the buttons back and say so."""
    log.error('render not started')
    send('busy', {'busy': False})
    status('Render failed: %s. See the Text Commands window for details.' % why, 'error')


def start_render(mode):
    des = model.active_design()
    if not des:
        status('Open a design first.', 'error'); return
    capture.drop_stray_selections()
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
    if mode == 'camera' and state.last_signature(cdir) is None:
        mode = 'full'
    export_msg = ''
    if mode == 'full':
        t0 = time.time()
        state.begin_export(cdir)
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
        state.end_export(cdir, des)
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
        capture.later(lambda: launch(capture.capture_fusion(os.path.join(cdir, 'fusion_shading.png'), int(round(w / cw)),
                                                            int(round(h / ch)), p['fusionEdges'])), _render_failed)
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
    job.Job(app, DONE_ID, PROGRESS_ID, blender, SCRIPT, in_cache('job.json'),
            blend=settings['blend'] if mode == 'camera' else None).start()
    log.info('render started: %s %dx%d' % (mode, w, h))
    status(export_msg + 'Rendering %d x %d...' % (w, h))


def cancel():
    if job.Job.running:
        job.Job.running.cancel()
        status('Cancelling...', 'warning')


# ------------------------------------------------------------------ the result
def open_path(path):
    if sys.platform == 'darwin':
        subprocess.Popen(['open', path])
    elif sys.platform == 'win32':
        os.startfile(path)


class _JobDone(adsk.core.CustomEventHandler):
    def notify(self, args):
        try:
            res = json.loads(args.additionalInfo)
            send('busy', {'busy': False})
            if res['ok']:
                out = res['info']['out']
                state.confirm_export(res['info']['cache'])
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
            if is_open():
                state.push_all()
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


def start():
    custom_event(DONE_ID, _JobDone())
    custom_event(PROGRESS_ID, _Progress())


def stop():
    if job.Job.running:
        job.Job.running.cancel()
