"""Toon lines: Blender's Line Art on Grease Pencil, rendered in passes of their own (lines never go
through the colour blend: a 20/50/10 mix turned black lines 0.33 grey, 2026-12-18).

A pass returns coverages, not colours: (toon, bold), HxW 0-1. Strokes are drawn in pure red (toon) or
green (bold parts) and told apart by channel; the look's colours and opacities go on in composite.py,
so changing them needs no new render (and Grease Pencil's lighting can't darken them)."""
import math, os, tempfile
import bpy
import numpy as np

from context import H, PX, job, progress, tlog
from composite import read_exr

TOON, BOLD = (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)


def _ink(color):
    name = 'NPR_Ink_%d%d%d' % color
    m = bpy.data.materials.get(name)
    if not m:
        m = bpy.data.materials.new(name); bpy.data.materials.create_gpencil_data(m)
        m.grease_pencil.color = (*color, 1.0)
    return m


def _set_edges(mod, contour, inner):
    """Which edges a Line Art modifier draws: silhouettes, and/or the lines inside the shape (creases,
    borders between two colours on one body, intersections)."""
    mod.use_contour = contour
    mod.use_crease = mod.use_material = inner
    mod.use_intersection = inner and bool(job.get('intersections', True))
    mod.use_loose = mod.use_edge_mark = False


def add_lines(name, collection, weight_px, frame_h, color, inner=True, silhouette=1.0):
    """One Line Art object for a collection. inner: also the lines inside the shape (off: contour
    only). silhouette: contours this many times heavier than the inner lines."""
    bpy.ops.object.grease_pencil_add(type='LINEART_SCENE')
    gp = bpy.context.view_layer.objects.active
    gp.name = name
    gp.use_grease_pencil_lights = False                  # ink: the key light tinted where toon and bold strokes meet
    ink = _ink(color)
    gp.data.materials.clear(); gp.data.materials.append(ink)
    mod = [m for m in gp.modifiers if 'LINEART' in m.type][0]
    mod.target_material = ink
    px_world = PX * frame_h / H                          # world length of one output pixel at target distance
    mod.radius = 0.5 * weight_px * silhouette * px_world
    mod.crease_threshold = math.radians(job.get('creaseDeg', 135))
    mod.source_type = 'COLLECTION'; mod.source_collection = collection
    # (Back-face culling made Line Art ~30% faster but drew hidden edges through the drone, 2026-12-20.)
    split = inner and abs(silhouette - 1.0) > 0.01
    _set_edges(mod, True, inner and not split)
    if split:
        # a second modifier on the SAME object reuses the first one's occlusion result (use_cache);
        # a second object would compute it all again
        m2 = gp.modifiers.new('NPR_Inner', 'LINEART')
        for attr in ('source_type', 'source_collection', 'target_layer', 'target_material', 'crease_threshold'):
            setattr(m2, attr, getattr(mod, attr))
        m2.use_cache = True
        m2.radius = 0.5 * weight_px * px_world
        _set_edges(m2, False, True)
    if inner and job.get('lineFx'):
        line_fx(gp, job['lineFx'], px_world)
    return gp


def line_fx(gp, fx, px_world):
    """Experimental line styles, not in the palette (see the README's roadmap): Grease Pencil modifiers
    after Line Art. fx: taper (0-1: thinner stroke ends), sketch (0-1: wobble, overshoot past
    corners, a second loose stroke)."""
    taper = float(fx.get('taper', 0) or 0)
    sketch = float(fx.get('sketch', 0) or 0)
    if sketch > 0:
        ln = gp.modifiers.new('NPR_Overshoot', 'GREASE_PENCIL_LENGTH')
        ln.mode = 'ABSOLUTE'
        ln.start_length = ln.end_length = 6 * sketch * px_world
        ln.use_random = True; ln.random_start_factor = ln.random_end_factor = 0.8; ln.seed = 3
        ln.use_curvature = False
        mu = gp.modifiers.new('NPR_Double', 'GREASE_PENCIL_MULTIPLY')
        mu.duplicates = 1
        mu.distance = 1.2 * sketch * px_world
        mu.offset = 0.6
        nz = gp.modifiers.new('NPR_Wobble', 'GREASE_PENCIL_NOISE')
        nz.factor = 1.5 * sketch * px_world
        nz.factor_thickness = 0.5 * sketch
        nz.noise_scale = 0.25
        nz.seed = 7
    if taper > 0:
        th = gp.modifiers.new('NPR_Taper', 'GREASE_PENCIL_THICKNESS')
        th.use_custom_curve = True
        c = th.custom_curve
        pts = c.curves[0].points
        lo = 1 - taper
        pts[0].location = (0.0, lo); pts[-1].location = (1.0, lo)
        pts.new(0.2, 1.0); pts.new(0.8, 1.0)
        c.update()


def _render_pass(scene, label):
    """Render only the strokes: every mesh hidden from the camera but still there for Line Art, so
    parts in front still hide lines. 1 sample, no denoise. (EEVEE and Workbench were no faster: the
    time is Line Art's, not the engine's, 2026-12-20.)"""
    meshes = [(o, o.visible_camera) for o in scene.objects if o.type == 'MESH']
    for o, _ in meshes:
        o.visible_camera = False
    c, r = scene.cycles, scene.render
    before = c.samples, c.use_denoising, r.filepath
    c.samples, c.use_denoising = 1, False
    r.filepath = exr = os.path.join(tempfile.gettempdir(), 'npr_lines_%d.exr' % os.getpid())
    try:
        bpy.ops.render.render(write_still=True)
        ch = read_exr(exr)
        alpha = np.clip(ch['Combined.A'], 0, 1)
        red, green = np.maximum(ch['Combined.R'], 0), np.maximum(ch['Combined.G'], 0)
        toon = alpha * red / np.maximum(red + green, 1e-6)
        tlog('%s: %d line px' % (label, int((alpha > 0.5).sum())))
        return toon, np.clip(alpha - toon, 0, 1)
    except Exception as e:
        print('NPR lines pass failed:', e)
        return None
    finally:
        c.samples, c.use_denoising, r.filepath = before
        for o, visible in meshes:
            o.visible_camera = visible
        try:
            os.remove(exr)
        except OSError:
            pass


def clear_lines(scene):
    for ob in [o for o in scene.objects if o.type == 'GREASEPENCIL']:
        bpy.data.objects.remove(ob, do_unlink=True)


def main_lines(scene, frame_h):
    """The opaque parts: toon lines, and the outlines of single bold parts."""
    progress(0.0, 'Toon lines')
    clear_lines(scene)
    toon = bpy.data.collections.get('NPR_TOON')
    if toon and len(toon.objects):
        add_lines('NPR_Lines_Detail', toon, job['detailPx'], frame_h, TOON,
                  silhouette=float(job.get('silhouetteWeight', 1.0)))
    for col in [c for c in bpy.data.collections if c.name.startswith('NPR_BOLDPART_')]:
        add_lines('NPR_Lines_%s' % col.name[4:], col, job['boldPx'], frame_h, BOLD, inner=False)
    return _render_pass(scene, 'Toon lines')


def glass_lines(scene, frame_h, parts):
    """The translucent parts' own lines (the parts themselves are left out of the main pass)."""
    progress(0.0, 'Lines of translucent parts')
    clear_lines(scene)
    for o in parts:
        o.hide_render = False
    add_lines('NPR_Lines_Glass', bpy.data.collections['NPR_GLASS'], job['detailPx'], frame_h, TOON)
    return _render_pass(scene, 'Lines of %d translucent parts' % len(parts))
