"""Inkwell, Blender side: the entry point Fusion's add-in runs headless (modules/job.py).

  Render:  blender -b -P render.py -- --job job.json              (job.mode == 'full')
  Update:  blender -b scene.blend -P render.py -- --job job.json  (job.mode == 'camera')

Render builds the scene from the export (scene.json + scene.bin) and saves scene.blend. Update reuses
it, rebuilding from the same export when the checkboxes changed. Both then render the image (a
multilayer EXR: shading, depth and AOVs) and the toon lines side by side, and composite. An Update
makes only what its changes affect: the image, the lines, or neither.

  context.py    the job, output size, colour conversions, messages to Fusion
  build.py      materials, bodies, decals; camera, ground and key light
  lines.py      toon lines (Line Art)
  composite.py  the 2D half: colour, shadows, highlight, glow, lines, outlines, PNG and PSD
  psdwriter.py  the layered PSD file"""
import hashlib, json, os, re, shutil, subprocess, sys, tempfile, threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bpy
import numpy as np

import build, lines
from composite import composite
from context import H, JOB_PATH, LINES_KEY, W, done, job, progress, tlog


# ---------------------------------------------------------------- the render
_last_sample = None


def _on_render_stats(stats):
    global _last_sample
    m = re.search(r'Sample (\d+)/(\d+)', stats or '')
    if m and m.group(0) != _last_sample:
        _last_sample = m.group(0)
        n, t = int(m.group(1)), int(m.group(2))
        progress(n / max(t, 1), 'Rendering: sample %d of %d' % (n, t))


def _render_settings(scene, exr):
    scene.view_layers[0].use_pass_z = True
    r, c = scene.render, scene.cycles
    r.engine = 'CYCLES'; r.resolution_x, r.resolution_y, r.resolution_percentage = W, H, 100
    r.film_transparent = True
    r.image_settings.media_type = 'MULTI_LAYER_IMAGE'
    r.image_settings.file_format = 'OPEN_EXR_MULTILAYER'
    r.filepath = exr
    scene.view_settings.view_transform = 'Standard'; scene.view_settings.look = 'None'
    c.samples = int(job.get('samples', 64))
    c.use_denoising = bool(job.get('denoise', True)); c.denoiser = 'OPENIMAGEDENOISE'
    c.max_bounces = c.diffuse_bounces = int(job.get('bounces', 0))     # 0 = pure AO (Arctic); 1 = parts light each other
    c.glossy_bounces = c.transmission_bounces = c.volume_bounces = c.transparent_max_bounces = 0
    fill = 1.0 - max(0.0, min(1.0, float(job.get('aoStrength', 1.0))))
    for m in bpy.data.materials:
        if m.node_tree and 'NPR_Fill' in m.node_tree.nodes:
            m.node_tree.nodes['NPR_Fill'].inputs['Fac'].default_value = fill
    c.device = _use_gpu()
    c.denoising_use_gpu = c.device == 'GPU'           # as good as on the CPU, and ~10 s faster at 3840 px


def _use_gpu():
    """The GPU alone: sharing the work with the CPU made it slower (M4 Max: 11 s, not 6) and took the
    cores the toon lines need."""
    try:
        prefs = bpy.context.preferences.addons['cycles'].preferences
        prefs.compute_device_type = 'METAL' if sys.platform == 'darwin' else 'OPTIX'
        prefs.refresh_devices()
        for d in prefs.devices:
            d.use = d.type != 'CPU'
        if any(d.use for d in prefs.devices):
            return 'GPU'
        print('NPR no GPU found: rendering on the CPU')
    except Exception as e:
        print('NPR GPU unavailable, CPU:', e)
    return 'CPU'


# ---------------------------------------------------------------- the two halves, and what's kept of them
# The image (Cycles, on the GPU) and the toon lines (Line Art, on the CPU) are made side by side and
# kept beside scene.blend, each with a key of what it depends on. An Update makes only the halves
# whose key changed, then redoes the composite. These settings are left out of the keys:
KEPT_FORMAT = 4       # bump when the kept files, or what the passes put in them, change
COMPOSITE_ONLY = {'out', 'mode', 'look', 'psd', 'background', 'exposure', 'fusionImage', 'flatMix',
                  'blendMix', 'shadowTint', 'shadowLocal', 'shadowHueShift',
                  'highlight', 'highlightSize', 'highlightSoft', 'highlightOpacity', 'highlightColor',
                  'glowPx', 'glowStrength', 'lineColor', 'lineOpacity', 'boldColor', 'boldOpacity',
                  'assemblyStroke', 'assemblyPx', 'assemblyColor', 'assemblyOpacity',
                  'flags', 'boldKeys'}              # these two: flags_hash has what matters of them
IMAGE_ONLY = {'samples', 'denoise', 'bounces', 'aoStrength', 'key', 'groundBlocks'}
LINES_ONLY = {'detailPx', 'boldPx', 'intersections', 'silhouetteWeight', 'creaseDeg', 'lineFx'}


def _kept(name):
    return os.path.join(os.path.dirname(job['blend']), 'last_render', name)


def _key(flags_hash, others):
    settings = {k: v for k, v in job.items() if k not in COMPOSITE_ONLY | others}
    with open(job['camera']) as f:
        camera = f.read()
    return hashlib.sha1(json.dumps([KEPT_FORMAT, settings, camera, flags_hash, os.path.getmtime(job['blend'])],
                                   sort_keys=True).encode()).hexdigest()


def _have_image(key):
    try:
        with open(_kept('image.json')) as f:
            return json.load(f)['key'] == key and os.path.exists(_kept('render.exr'))
    except (OSError, ValueError, KeyError):
        return False


def _load_lines(key):
    """((toon, bold) of the opaque parts, the same of the translucent ones or None); None if not kept."""
    try:
        with np.load(_kept('lines.npz')) as z:
            if str(z['key']) != key:
                return None
            return [tuple(z['%s_%s' % (name, kind)].astype(np.float32) / 255.0 for kind in ('toon', 'bold'))
                    if name + '_toon' in z.files else None for name in ('main', 'glass')]
    except Exception:                                # none yet, from an older version, or cut short
        return None


# ---------------------------------------------------------------- making them
def _set_up(scene, exr):
    """Everything both halves need. Returns (frame height, translucent parts)."""
    lines.clear_lines(scene)
    _render_settings(scene, exr)
    col = bpy.data.collections.get('NPR_GLASS')
    glass = list(col.objects) if col else []
    for o in glass:
        o.hide_render = True                          # main pass: as if the translucent parts weren't there
    frame_h = build.apply_camera(scene)
    build.add_ground(scene)
    build.add_key(scene)
    return frame_h, glass


def _make_image(exr, key):
    progress(0.0, 'Rendering')
    bpy.app.handlers.render_stats.append(_on_render_stats)
    bpy.ops.render.render(write_still=True)
    if os.path.exists(_kept('image.json')):
        os.remove(_kept('image.json'))               # first out, last in: a cut-short save is never used
    shutil.move(exr, _kept('render.exr'))
    with open(_kept('image.json'), 'w') as f:
        json.dump({'key': key}, f)
    tlog('image')


def _make_lines(scene, frame_h, glass, key):
    """Returns whether every pass worked. If not, what did is saved for this picture only."""
    pairs = {'main': lines.main_lines(scene, frame_h)}
    if glass:
        pairs['glass'] = lines.glass_lines(scene, frame_h, glass)
    ok = all(pairs.values())
    tmp = _kept('lines_new.npz')
    np.savez(tmp, key=key if ok else 'incomplete', **{'%s_%s' % (name, kind): (cover * 255 + 0.5).astype(np.uint8)
                              for name, pair in pairs.items() if pair for kind, cover in zip(('toon', 'bold'), pair)})
    os.replace(tmp, _kept('lines.npz'))
    return ok


def _start_lines(key):
    """The toon lines in a second Blender, from scene.blend, while this one renders the image. Line Art
    keeps the CPU busy and Cycles the GPU, so neither slows the other. (M4 Max, 3840 px, 200 parts: 2 s
    of lines beside 6-10 s of image, 2026-12-22.) The stdin pipe is its lifeline: it closes when this process ends,
    however that happens (Cancel, a crash), and the second Blender quits with it."""
    with open(_kept('lines.log'), 'w') as log:
        try:
            return subprocess.Popen([bpy.app.binary_path, '-b', job['blend'], '-P', os.path.abspath(__file__),
                                     '--', '--job', JOB_PATH, '--lines', key],
                                    stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT,
                                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except OSError as e:
            tlog('no second Blender (%s): the lines come after the image' % e)
            return None


def _finish_lines(proc):
    """Wait for the second Blender. Returns whether it delivered."""
    if proc.poll() is None:
        progress(1.0, 'Finishing the toon lines')
    ok = proc.wait() == 0
    with open(_kept('lines.log'), errors='replace') as f:
        log = f.read()
    for line in log.splitlines() if ok else log[-2000:].splitlines():
        if line.startswith('NPR t=') or not ok:
            tlog('second Blender: ' + line)
    return ok


def _lines_process():
    """This is the second Blender (see _start_lines)."""
    def quit_with_parent():
        while os.read(0, 64):
            pass
        os._exit(2)
    threading.Thread(target=quit_with_parent, daemon=True).start()
    scene = bpy.context.scene
    frame_h, glass = _set_up(scene, _temp_exr())
    ok = _make_lines(scene, frame_h, glass, LINES_KEY)
    sys.stdout.flush()
    os._exit(0 if ok else 1)


def _temp_exr():
    return os.path.join(tempfile.gettempdir(), 'npr_%d.exr' % os.getpid())


def main():
    if LINES_KEY:
        _lines_process()
    data, flags_hash = build.load_scene_data()
    scene = bpy.context.scene
    if job['mode'] == 'full' or scene.get('npr_flags') != flags_hash:
        progress(0.0, 'Building the Blender scene' if job['mode'] == 'full' else 'Applying component settings')
        build.build_scene(data, flags_hash)
        scene = bpy.context.scene
    os.makedirs(_kept(''), exist_ok=True)
    image_key, lines_key = _key(flags_hash, LINES_ONLY), _key(flags_hash, IMAGE_ONLY)
    have_image, strokes = _have_image(image_key), _load_lines(lines_key)
    have_lines = strokes is not None
    if not (have_image and have_lines):
        progress(0.0, 'Setting up camera, light and ground')
        exr = _temp_exr()
        frame_h, glass = _set_up(scene, exr)
        second = None if have_image or have_lines else _start_lines(lines_key)
        if not have_image:
            _make_image(exr, image_key)
        if not have_lines:
            if not (second and _finish_lines(second)):
                _make_lines(scene, frame_h, glass, lines_key)
            strokes = _load_lines(lines_key) or _load_lines('incomplete') or (None, None)
    progress(1.0, 'Compositing')
    n = composite(_kept('render.exr'), json.loads(scene['npr_groups']), *strokes)
    tlog('composited (%d bold groups)' % n)
    done(n, recomposite=have_image and have_lines)


main()
