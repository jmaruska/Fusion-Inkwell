"""Inkwell, Blender side: the entry point Fusion's add-in runs headless (modules/job.py).

  Render:  blender -b -P render.py -- --job job.json              (job.mode == 'full')
  Update:  blender -b scene.blend -P render.py -- --job job.json  (job.mode == 'camera')

Render builds the scene from the export (scene.json + scene.bin) and saves scene.blend. Update reuses
it, rebuilding from the same export when the checkboxes changed. Both then render a multilayer EXR
(shading, depth and AOVs), the line passes, and composite. An Update that only changed the look
redoes just the composite.

  context.py    the job, output size, colour conversions, messages to Fusion
  build.py      materials, bodies, decals; camera, ground and key light
  lines.py      toon lines (Line Art)
  composite.py  the 2D half: colour, shadows, highlight, glow, lines, outlines, PNG and PSD
  psdwriter.py  the layered PSD file"""
import hashlib, json, os, re, shutil, sys, tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bpy
import numpy as np

import build, lines
from composite import composite
from context import H, W, done, job, progress, tlog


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
    try:
        prefs = bpy.context.preferences.addons['cycles'].preferences
        prefs.compute_device_type = 'METAL' if sys.platform == 'darwin' else 'OPTIX'
        prefs.refresh_devices()
        for d in prefs.devices:
            d.use = True
        c.device = 'GPU'
    except Exception as e:
        print('NPR GPU unavailable, CPU:', e); c.device = 'CPU'


def render(flags_hash):
    scene = bpy.context.scene
    lines.clear_lines(scene)
    exr = os.path.join(tempfile.gettempdir(), 'npr_%d.exr' % os.getpid())
    _render_settings(scene, exr)
    progress(0.0, 'Setting up camera, light and ground')
    col = bpy.data.collections.get('NPR_GLASS')
    glass = list(col.objects) if col else []
    for o in glass:
        o.hide_render = True                          # main pass: as if the translucent parts weren't there
    frame_h = build.apply_camera(scene)
    build.add_ground(scene)
    build.add_key(scene)
    progress(0.0, 'Rendering')
    bpy.app.handlers.render_stats.append(_on_render_stats)
    bpy.ops.render.render(write_still=True)
    tlog('rendered')
    main = lines.main_lines(scene, frame_h)
    own = lines.glass_lines(scene, frame_h, glass) if glass else None
    progress(1.0, 'Compositing')
    keys = json.loads(scene['npr_groups'])
    n = composite(exr, keys, main, own)
    save_last(exr, flags_hash, keys, main, own)
    tlog('composited (%d bold groups)' % n)
    done(n)


# ---------------------------------------------------------------- composite-only Update
# The render and line passes depend on the geometry, camera, size, light and line settings; the
# settings below don't. The last render's EXR and line coverages are kept beside scene.blend, and an
# Update that only changed these redoes the composite from them (~2 s instead of a full render).
LAST_FORMAT = 3       # bump when the kept files, or what the render puts in them, change
COMPOSITE_ONLY = {'out', 'mode', 'look', 'psd', 'background', 'exposure', 'fusionImage', 'flatMix',
                  'blendMix', 'shadowTint', 'shadowLocal', 'shadowHueShift',
                  'highlight', 'highlightSize', 'highlightSoft', 'highlightOpacity', 'highlightColor',
                  'glowPx', 'glowStrength', 'lineColor', 'lineOpacity', 'boldColor', 'boldOpacity',
                  'assemblyStroke', 'assemblyPx', 'assemblyColor', 'assemblyOpacity',
                  'flags', 'boldKeys'}              # these two: flags_hash has what matters of them


def _last(name):
    return os.path.join(os.path.dirname(job['blend']), 'last_render', name)


def render_key(flags_hash):
    settings = {k: v for k, v in job.items() if k not in COMPOSITE_ONLY}
    with open(job['camera']) as f:
        camera = f.read()
    return hashlib.sha1(json.dumps([LAST_FORMAT, settings, camera, flags_hash, os.path.getmtime(job['blend'])],
                                   sort_keys=True).encode()).hexdigest()


def save_last(exr, flags_hash, keys, main, glass):
    try:
        os.makedirs(_last(''), exist_ok=True)
        if os.path.exists(_last('meta.json')):
            os.remove(_last('meta.json'))            # first out, last in: an interrupted save is never used
        shutil.move(exr, _last('render.exr'))
        np.savez(_last('lines.npz'), **{'%s_%s' % (name, kind): (cover * 255 + 0.5).astype(np.uint8)
                                        for name, pair in (('main', main), ('glass', glass)) if pair is not None
                                        for kind, cover in zip(('toon', 'bold'), pair)})
        with open(_last('meta.json'), 'w') as f:
            json.dump({'key': render_key(flags_hash), 'groups': keys}, f)
    except Exception as e:
        print('NPR could not keep the render for composite-only updates:', e)
        if os.path.exists(exr):
            os.remove(exr)


def recomposite(flags_hash):
    """Redo only the composite, when nothing else changed since the last render. False otherwise."""
    try:
        with open(_last('meta.json')) as f:
            meta = json.load(f)
        if meta['key'] != render_key(flags_hash):
            return False
        progress(0.5, 'Recompositing (render and lines unchanged)')
        z = np.load(_last('lines.npz'))
        main, glass = [tuple(z['%s_%s' % (name, kind)].astype(np.float32) / 255.0 for kind in ('toon', 'bold'))
                       if name + '_toon' in z.files else None for name in ('main', 'glass')]
        n = composite(_last('render.exr'), meta['groups'], main, glass)
    except FileNotFoundError:
        return False
    except Exception as e:
        print('NPR recomposite failed, rendering:', e)
        return False
    tlog('recomposited (%d bold groups)' % n)
    done(n, recomposite=True)
    return True


def main():
    data, flags_hash = build.load_scene_data()
    if job['mode'] == 'full':
        progress(0.0, 'Building the Blender scene')
        build.build_scene(data, flags_hash)
    elif recomposite(flags_hash):
        return
    elif bpy.context.scene.get('npr_flags') != flags_hash:
        tlog('checkboxes changed: rebuilding from the export')
        progress(0.0, 'Applying component settings')
        build.build_scene(data, flags_hash)
    render(flags_hash)


main()
