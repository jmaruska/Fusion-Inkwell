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


def _line_object(name):
    """The Grease Pencil object that draws a pass's lines. Made without operators, and its modifiers are
    off in the viewport from the start: Blender recomputed all the lines, for a viewport nobody sees,
    after every operator and again before and after the render (2026-12-22)."""
    gp = bpy.data.objects.new(name, bpy.data.grease_pencils.new(name))
    bpy.context.scene.collection.objects.link(gp)
    gp.show_in_front = True
    gp.use_grease_pencil_lights = False                  # ink: the key light tinted where toon and bold strokes meet
    gp.data.layers.new('Lines').frames.new(bpy.context.scene.frame_current)
    return gp


def _line_art(gp, collection, width, color, contour, inner):
    """One Line Art modifier: the lines of a collection, width in world units. contour: silhouettes.
    inner: the lines inside the shape (creases, borders between two colours on one body,
    intersections). Every modifier after an object's first uses the first one's result, which is
    nearly all of the work, so one object draws everything in a pass."""
    ink = _ink(color)
    if ink.name not in gp.data.materials:
        gp.data.materials.append(ink)
    mod = gp.modifiers.new('NPR_LineArt', 'LINEART')
    mod.show_viewport = False
    mod.use_cache = len(gp.modifiers) > 1
    mod.target_layer, mod.target_material = 'Lines', ink
    mod.source_type, mod.source_collection = 'COLLECTION', collection
    mod.radius = 0.5 * width
    mod.crease_threshold = math.radians(job.get('creaseDeg', 135))
    mod.use_contour = contour
    mod.use_crease = mod.use_material = inner
    mod.use_intersection = inner and bool(job.get('intersections', True))
    mod.use_loose = mod.use_edge_mark = False
    # (Back-face culling made Line Art ~30% faster but drew hidden edges through the drone, 2026-12-20.)


def _toon_lines(gp, collection, px_world, silhouette=1.0):
    """A collection's toon lines. silhouette: contours this many times heavier than the inner lines."""
    width = job['detailPx'] * px_world
    if abs(silhouette - 1.0) > 0.01:
        _line_art(gp, collection, width * silhouette, TOON, True, False)
        _line_art(gp, collection, width, TOON, False, True)
    else:
        _line_art(gp, collection, width, TOON, True, True)
    if job.get('lineFx'):
        line_fx(gp, job['lineFx'], px_world)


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
    """Render only the strokes, with the Workbench engine: every mesh is drawn in a fully transparent
    object color, but it's still there for Line Art, so parts in front still hide lines. (Cycles loaded the whole model for nothing, and had the lines computed twice, 2026-12-22.)"""
    r, d = scene.render, scene.display
    for o in scene.objects:
        if o.type == 'MESH':
            o.color = (0, 0, 0, 0)
    before = r.engine, r.filepath
    r.engine = 'BLENDER_WORKBENCH'
    d.shading.color_type = 'OBJECT'
    d.render_aa = 'OFF'                                  # strokes have their own antialiasing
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
        r.engine, r.filepath = before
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
    gp, px_world = _line_object('NPR_Lines'), PX * frame_h / H      # world length of one output pixel at target distance
    toon = bpy.data.collections.get('NPR_TOON')
    if toon and len(toon.objects):
        _toon_lines(gp, toon, px_world, float(job.get('silhouetteWeight', 1.0)))
    for col in [c for c in bpy.data.collections if c.name.startswith('NPR_BOLDPART_')]:
        _line_art(gp, col, job['boldPx'] * px_world, BOLD, True, False)
    return _render_pass(scene, 'Toon lines')


def glass_lines(scene, frame_h, parts):
    """The translucent parts' own lines (the parts themselves are left out of the main pass)."""
    progress(0.0, 'Lines of translucent parts')
    clear_lines(scene)
    for o in parts:
        o.hide_render = False
    _toon_lines(_line_object('NPR_Lines'), bpy.data.collections['NPR_GLASS'], PX * frame_h / H)
    return _render_pass(scene, 'Lines of %d translucent parts' % len(parts))
