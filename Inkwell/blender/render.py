"""Fusion-Inkwell: headless Blender side.

Full:    blender -b -P render.py -- --job job.json            (job.mode == 'full')
Camera:  blender -b scene.blend -P render.py -- --job job.json (job.mode == 'camera')

Full builds the scene from scene.obj/scene.json and saves scene.blend. Both modes then apply the
camera, rebuild the detail lines (Line Art), render a multilayer EXR (color + depth + one coverage AOV
per bold group) and composite in 2D: bold group outlines, assembly stroke, background.
Outline weights are TOTAL visible widths (the ring outside the shape + half the contour line).
Units: 1 BU = 1 cm (Fusion API units)."""
import bpy, bmesh, sys, json, math, os, re, time, tempfile, hashlib
import numpy as np
from mathutils import Vector, Matrix
import OpenImageIO as oiio

T0 = time.time()
DONE_MARK = 'NPR_RENDER_DONE'
PROGRESS_MARK = 'NPR_PROGRESS '


def progress(frac, label):
    """One line Fusion's job thread turns into the palette's progress bar."""
    print(PROGRESS_MARK + json.dumps({'frac': round(max(0.0, min(1.0, frac)), 3), 'label': label}), flush=True)


_last_sample = [None]


def _on_render_stats(stats):
    m = re.search(r'Sample (\d+)/(\d+)', stats or '')
    if m and m.group(0) != _last_sample[0]:
        _last_sample[0] = m.group(0)
        n, t = int(m.group(1)), int(m.group(2))
        progress(n / max(t, 1), 'Rendering: sample %d of %d' % (n, t))
argv = sys.argv[sys.argv.index('--') + 1:]
job = json.load(open(argv[argv.index('--job') + 1]))
W, H = int(job['width']), int(job['height'])
PX = H / 1080.0                      # weights are given in px at 1080 tall
ALBEDO, SKY = 0.94, 1.0              # Rhino Arctic: 240 grey under a uniform white sky
INK = 0.04
LA_FACTOR = 0.75   # Line Art renders ~0.75x its nominal width; 2D outlines match it so equal numbers look equal


def tlog(msg):
    print('NPR t=%.1fs %s' % (time.time() - T0, msg))


def lin(c):
    return tuple(((x + 0.055) / 1.055) ** 2.4 if x > 0.04045 else x / 12.92 for x in c)


# ---------------------------------------------------------------- full build
WHITE = (1.0, 1.0, 1.0)
LAYERS = {} if job.get('psd') else None    # name -> (straight sRGB, alpha): the PSD's layers


def make_material(name, rgb, ao, ngroups, albedo=None):
    """Shading colour rgb (white for everything but emissives: AO is rendered on white and the colour
    comes from the npr_albedo AOV, so Flat and Fusion colour go through the same blend), plus AOVs:
    npr_obj coverage, npr_g# bold groups, npr_albedo flat colour (linked to by textures and decals)."""
    m = bpy.data.materials.new(name)
    nt = m.node_tree
    nt.nodes.clear()
    out = nt.nodes.new('ShaderNodeOutputMaterial')
    if ao:
        sh = nt.nodes.new('ShaderNodeBsdfDiffuse')
        sh.inputs['Color'].default_value = (*rgb, 1)
        # AO strength: blend toward an unlit fill of the same colour (Fac 0 = full AO, 1 = flat).
        # Unoccluded diffuse under the white sky equals the albedo, so the fill matches it exactly.
        fill = nt.nodes.new('ShaderNodeEmission'); fill.inputs['Color'].default_value = (*rgb, 1)
        mix = nt.nodes.new('ShaderNodeMixShader'); mix.name = 'NPR_Fill'
        mix.inputs['Fac'].default_value = 0.0
        nt.links.new(sh.outputs['BSDF'], mix.inputs[1])
        nt.links.new(fill.outputs['Emission'], mix.inputs[2])
        nt.links.new(mix.outputs['Shader'], out.inputs['Surface'])
    else:   # flat: unlit, still opaque so it occludes its neighbours
        sh = nt.nodes.new('ShaderNodeEmission')
        sh.inputs['Color'].default_value = (*rgb, 1)
        nt.links.new(sh.outputs['Emission'], out.inputs['Surface'])
    alb = nt.nodes.new('ShaderNodeRGB'); alb.name = 'NPR_AlbedoRGB'
    alb.outputs[0].default_value = (*(albedo if albedo is not None else rgb), 1)
    aov_alb = nt.nodes.new('ShaderNodeOutputAOV'); aov_alb.aov_name = 'npr_albedo'; aov_alb.name = 'NPR_AlbedoAOV'
    nt.links.new(alb.outputs[0], aov_alb.inputs['Color'])
    # highlight: N.H for the key light (direction in the scene property npr_keydir, camera-relative,
    # set per render), so the composite can draw a flat specular strip without rendering gloss
    kd = nt.nodes.new('ShaderNodeAttribute'); kd.attribute_type = 'VIEW_LAYER'; kd.attribute_name = 'npr_keydir'
    geo = nt.nodes.new('ShaderNodeNewGeometry')
    hv = nt.nodes.new('ShaderNodeVectorMath'); hv.operation = 'ADD'
    nt.links.new(kd.outputs['Vector'], hv.inputs[0]); nt.links.new(geo.outputs['Incoming'], hv.inputs[1])
    hn = nt.nodes.new('ShaderNodeVectorMath'); hn.operation = 'NORMALIZE'
    nt.links.new(hv.outputs['Vector'], hn.inputs[0])
    nh = nt.nodes.new('ShaderNodeVectorMath'); nh.operation = 'DOT_PRODUCT'
    nt.links.new(hn.outputs['Vector'], nh.inputs[0]); nt.links.new(geo.outputs['Normal'], nh.inputs[1])
    aov_sp = nt.nodes.new('ShaderNodeOutputAOV'); aov_sp.aov_name = 'npr_spec'
    nt.links.new(nh.outputs['Value'], aov_sp.inputs['Value'])
        # object-only coverage (excludes Line Art strokes): outlines are measured from the geometry edge
    one = nt.nodes.new('ShaderNodeValue'); one.outputs[0].default_value = 1.0
    aov_obj = nt.nodes.new('ShaderNodeOutputAOV'); aov_obj.aov_name = 'npr_obj'
    nt.links.new(one.outputs[0], aov_obj.inputs['Value'])
    # one coverage AOV per bold group, driven by a per-object property
    for g in range(ngroups):
        at = nt.nodes.new('ShaderNodeAttribute')
        at.attribute_type = 'OBJECT'; at.attribute_name = 'npr_g%d' % g
        aov = nt.nodes.new('ShaderNodeOutputAOV'); aov.aov_name = 'npr_g%d' % g
        nt.links.new(at.outputs['Fac'], aov.inputs['Value'])
    return m


def make_decal_material(name, rgb, ao, ngroups, image_path, opacity):
    """make_material() with the decal image over the host colour (image alpha x decal opacity).
    Outside the image (CLIP) the host colour shows, so the overlay matches the body around it."""
    m = make_material(name, (ALBEDO,) * 3, ao, ngroups, albedo=rgb)
    nt = m.node_tree
    uv = nt.nodes.new('ShaderNodeUVMap'); uv.uv_map = 'NPR_Decal'
    tex = nt.nodes.new('ShaderNodeTexImage'); tex.extension = 'CLIP'
    tex.image = bpy.data.images.load(image_path, check_existing=True)
    tex.image.colorspace_settings.name = 'sRGB'
    tex.image.alpha_mode = 'STRAIGHT'
    nt.links.new(uv.outputs['UV'], tex.inputs['Vector'])
    fac = nt.nodes.new('ShaderNodeMath'); fac.operation = 'MULTIPLY'; fac.inputs[1].default_value = opacity
    nt.links.new(tex.outputs['Alpha'], fac.inputs[0])
    mix = nt.nodes.new('ShaderNodeMix'); mix.data_type = 'RGBA'
    mix.inputs['A'].default_value = (*rgb, 1)
    nt.links.new(fac.outputs['Value'], mix.inputs['Factor'])
    nt.links.new(tex.outputs['Color'], mix.inputs['B'])
    nt.links.new(mix.outputs['Result'], nt.nodes['NPR_AlbedoAOV'].inputs['Color'])   # the decal is colour
    return m


def make_emissive_material(name, rgb, ngroups):
    """Emissive part: unlit flat colour, plus the npr_emit (mask) and npr_emitc (colour) AOVs the
    composite uses to lay it on top as a flat graphic, untouched by AO, exposure or blend modes."""
    m = make_material(name, rgb, False, ngroups, albedo=rgb)   # emission-only shading, coverage AOVs
    nt = m.node_tree
    one = nt.nodes.new('ShaderNodeValue'); one.outputs[0].default_value = 1.0
    am = nt.nodes.new('ShaderNodeOutputAOV'); am.aov_name = 'npr_emit'
    nt.links.new(one.outputs[0], am.inputs['Value'])
    col = nt.nodes.new('ShaderNodeRGB'); col.outputs[0].default_value = (*rgb, 1)
    ac = nt.nodes.new('ShaderNodeOutputAOV'); ac.aov_name = 'npr_emitc'
    nt.links.new(col.outputs[0], ac.inputs['Color'])
    return m


def make_texture_material(name, rgb, ao, ngroups, tex, texmap):
    """make_material() with an appearance's image projected like Fusion's texture map:
    mesh coordinates -> the body's map space (texmap matrix) -> tile size, rotation and offsets.
    Planar projects along the map's Z; box/automatic use Blender's box projection."""
    m = make_material(name, (ALBEDO,) * 3, ao, ngroups, albedo=rgb)
    nt = m.node_tree
    tc = nt.nodes.new('ShaderNodeTexCoord')                   # 'Object' = the mesh's own coordinates
    M = texmap['matrix']
    inv = Matrix((M[0:4], M[4:8], M[8:12], M[12:16])).inverted_safe()
    loc, rot, sca = inv.decompose()
    to_map = nt.nodes.new('ShaderNodeMapping'); to_map.vector_type = 'POINT'
    to_map.inputs['Location'].default_value = loc
    to_map.inputs['Rotation'].default_value = rot.to_euler()
    to_map.inputs['Scale'].default_value = sca
    nt.links.new(tc.outputs['Object'], to_map.inputs['Vector'])
    # tiling: TEXTURE mapping = inverse transform: (v - offset) rotated by -angle, divided by tile size
    sx, sy = tex['size']; us, vs = tex.get('uvScale', [1, 1])

    tile = nt.nodes.new('ShaderNodeMapping'); tile.vector_type = 'TEXTURE'
    org = texmap.get('origin') or [0, 0, 0]                  # Fusion tiles from the body box's corner
    tile.inputs['Location'].default_value = (org[0] + tex['offset'][0] + tex['uvOffset'][0] * sx,
                                             org[1] + tex['offset'][1] + tex['uvOffset'][1] * sy, 0)
    # Fusion's W angle is measured from a base 90 deg off this mapping: the caution tape (WAngle 90)
    # matches the viewport at 0 here (one sample, 2026-12-16; stripes aligned to 0.01 of a repeat)
    tile.inputs['Rotation'].default_value = (0, 0, math.radians(tex.get('angle', 0.0) - 90.0))
    tile.inputs['Scale'].default_value = (max(sx / max(us, 1e-6), 1e-6), max(sy / max(vs, 1e-6), 1e-6), max(sx, sy))
    nt.links.new(to_map.outputs['Vector'], tile.inputs['Vector'])
    img = nt.nodes.new('ShaderNodeTexImage')
    img.image = bpy.data.images.load(tex['file'], check_existing=True)
    img.image.colorspace_settings.name = 'sRGB'
    img.extension = 'REPEAT' if all(tex.get('repeat', [True, True])) else 'CLIP'
    img.projection = 'FLAT' if texmap['type'] == 1 else ('SPHERE' if texmap['type'] == 3 else
                     'TUBE' if texmap['type'] == 4 else 'BOX')
    if img.projection == 'BOX':
        img.projection_blend = 0.15
    nt.links.new(tile.outputs['Vector'], img.inputs['Vector'])
    nt.links.new(img.outputs['Color'], nt.nodes['NPR_AlbedoAOV'].inputs['Color'])   # the texture is colour
    return m


def mesh_from_parts(name, data, parts):
    V, F, base = [], [], 0
    for p in parts:
        V.append(np.frombuffer(data, np.float32, p['v'][1] * 3, p['v'][0]))
        F.append(np.frombuffer(data, np.int32, p['i'][1] * 3, p['i'][0]) + base)
        base += p['v'][1]
    V = np.concatenate(V); F = np.concatenate(F)
    me = bpy.data.meshes.new(name)
    me.vertices.add(len(V) // 3); me.vertices.foreach_set('co', V)
    me.loops.add(len(F)); me.loops.foreach_set('vertex_index', F)
    me.polygons.add(len(F) // 3)
    me.polygons.foreach_set('loop_start', np.arange(0, len(F), 3, dtype=np.int32))
    try:
        me.polygons.foreach_set('loop_total', np.full(len(F) // 3, 3, np.int32))
    except Exception:
        pass
    me.update(calc_edges=True)
    return me


def build_decals(scene, scene_data, ngroups, bin_path):
    """Each decal becomes an overlay copy of the faces it covers, lifted a hair off the surface,
    UV-mapped from the decal's placement (the image spans -0.5..0.5 of its local x/y). Not in any
    Line Art set and casts no shadow, so lines and AO come from the body underneath."""
    decals = scene_data.get('decals') or []
    if not decals:
        return 0
    data = open(bin_path, 'rb').read()
    bodies = scene_data['bodies']
    lo = np.min([o.bound_box[0][:] for o in scene.objects if o.type == 'MESH'] or [[0, 0, 0]], axis=0)
    hi = np.max([o.bound_box[6][:] for o in scene.objects if o.type == 'MESH'] or [[1, 1, 1]], axis=0)
    lift = max(0.002, float(np.linalg.norm(hi - lo)) * 2e-5)      # cm: clear of z-fighting, invisible
    n = 0
    for k, d in enumerate(decals):
        b = bodies.get(d['host']); host = bpy.data.objects.get(d['host'])
        if not b or not host or not b.get('color') or not os.path.exists(d.get('image', '')):
            continue                                       # color off: the body shows plain, like any part
        me = mesh_from_parts('NPR_Decal_%03d' % k, data, d['parts'])
        m = d['matrix']; inv = Matrix((m[0:4], m[4:8], m[8:12], m[12:16])).inverted_safe()
        co = np.zeros(len(me.vertices) * 3, np.float32); me.vertices.foreach_get('co', co); co = co.reshape(-1, 3)
        nr = np.zeros(len(me.vertices) * 3, np.float32); me.vertices.foreach_get('normal', nr); nr = nr.reshape(-1, 3)
        M = np.array(inv)
        loc = co @ M[:3, :3].T + M[:3, 3]
        vi = np.zeros(len(me.loops), np.int32); me.loops.foreach_get('vertex_index', vi)
        uvl = me.uv_layers.new(name='NPR_Decal')
        # Fusion's decal space: the image spans -0.5..0.5 on local x and y (checked against the viewport:
        # IoU 0.94 for this mapping, 0.55-0.65 for every flipped/rotated alternative, 2026-12-16)
        uv = loc[vi, :2] + 0.5
        uvl.data.foreach_set('uv', uv.astype(np.float32).ravel())
        zdir = np.array([m[2], m[6], m[10]])                      # decal projection axis = outward
        sign = 1.0 if float((nr @ zdir).mean()) >= 0 else -1.0
        me.vertices.foreach_set('co', (co + nr * lift * sign).astype(np.float32).ravel())
        rgb = lin(b['rgb']) if b.get('rgb') else (ALBEDO,) * 3
        me.materials.append(make_decal_material('npr_decal_%03d' % k, rgb, b['ao'], ngroups, d['image'], d.get('opacity', 1.0)))
        for f in me.polygons:
            f.use_smooth = True
        ob = bpy.data.objects.new('NPR_Decal_%03d' % k, me)
        for key in host.keys():
            if key.startswith('npr_g'):
                ob[key] = host[key]                        # same bold-group coverage as its body
        ob.visible_shadow = False
        try:
            ob.lineart.usage = 'EXCLUDE'
        except Exception:
            pass
        scene.collection.objects.link(ob)
        n += 1
    return n


def load_bodies(scene, scene_data, path):
    """Build one mesh object per body from scene.bin (float32 xyz + int32 triangles per part).
    One material slot per Fusion appearance on the body, named after it."""
    t0 = time.time()
    with open(path, 'rb') as fh:
        data = fh.read()
    nverts = 0
    for bid, b in scene_data['bodies'].items():
        slots = []
        V, F, M, base = [], [], [], 0
        for p in b.get('parts', []):
            v = np.frombuffer(data, np.float32, p['v'][1] * 3, p['v'][0])
            i = np.frombuffer(data, np.int32, p['i'][1] * 3, p['i'][0]) + base
            if p['mat'] not in slots:
                slots.append(p['mat'])
            V.append(v); F.append(i); M.append(np.full(p['i'][1], slots.index(p['mat']), np.int32))
            base += p['v'][1]
        if not V:
            continue
        V = np.concatenate(V); F = np.concatenate(F); M = np.concatenate(M)
        me = bpy.data.meshes.new(bid)
        me.vertices.add(len(V) // 3)
        me.vertices.foreach_set('co', V)
        me.loops.add(len(F))
        me.loops.foreach_set('vertex_index', F)
        me.polygons.add(len(F) // 3)
        me.polygons.foreach_set('loop_start', np.arange(0, len(F), 3, dtype=np.int32))
        try:
            me.polygons.foreach_set('loop_total', np.full(len(F) // 3, 3, np.int32))
        except Exception:
            pass                                  # read-only in newer Blender: sizes follow loop_start
        me.polygons.foreach_set('material_index', M)
        me.update(calc_edges=True)
        for name in slots:
            me.materials.append(bpy.data.materials.get(name) or bpy.data.materials.new(name))
        ob = bpy.data.objects.new(bid, me)
        if b.get('matrix'):                       # cached component-space mesh: place it like the occurrence
            m = b['matrix']
            ob.matrix_world = Matrix((m[0:4], m[4:8], m[8:12], m[12:16]))
        scene.collection.objects.link(ob)
        nverts += len(V) // 3
    tlog('loaded %d bodies, %d verts from %.0f MB in %.1fs' % (len(scene_data['bodies']), nverts, len(data) / 1e6, time.time() - t0))


def apply_flags(scene_data):
    """Override the flags baked into scene.json with the palette's current ones (job 'flags' per owner
    path, 'boldKeys'), so checkbox changes need no new export. Returns a hash of the result."""
    bodies = scene_data['bodies']
    fl = job.get('flags')
    if fl is not None:
        for b in bodies.values():
            f = fl.get(b['owner'])
            if f:
                b.update(f)
        bold = []
        for key in job.get('boldKeys', []):
            members = [bid for bid, b in bodies.items()
                       if key == 'root' or b['owner'] == key or b['owner'].startswith(key + '+')]
            if members:
                bold.append({'key': key, 'members': members})
        scene_data['bold'] = bold
    fusion = bool(job.get('fusionImage'))
    for b in bodies.values():                          # emissives: with colour on, and always under
        b['emitShow'] = bool(b['color'] or fusion)     # Fusion shading (it darkens them with its AO)
    # (Fusion shading used to force colour off here. Since the colour pipeline was unified, parts
    # shade white either way and colour only feeds the flat albedo, which Flat color % mixes into
    # Fusion's capture: forcing it off made that mix white, 2026-12-20.)
    state = {bid: [b['toon'], b['ao'], b['color'], b['emitShow']] for bid, b in sorted(bodies.items())}
    smooth = bool(job.get('smoothMeshes', True)) if any(b.get('mesh') for b in bodies.values()) else None
    return hashlib.sha1(json.dumps([state, scene_data['bold'], smooth], sort_keys=True).encode()).hexdigest()


def load_scene_data():
    scene_data = json.load(open(job['scene']))
    return scene_data, apply_flags(scene_data)


def build_scene(scene_data=None, flags_hash=None):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    if scene_data is None:
        scene_data, flags_hash = load_scene_data()
    bodies = scene_data['bodies']
    leaf, groups = [], []          # leaf: one part -> Line Art contour; group: subassembly -> 2D outline
    for grp in scene_data['bold']:
        owners = {bodies[b]['owner'] for b in grp['members'] if b in bodies}
        (leaf if owners == {grp['key']} else groups).append(grp)
    member = {}
    for g, grp in enumerate(groups):
        for bid in grp['members']:
            member.setdefault(bid, set()).add(g)
    scene = bpy.context.scene
    load_bodies(scene, scene_data, job.get('bin') or os.path.join(os.path.dirname(job['scene']), 'scene.bin'))
    vl = scene.view_layers[0]
    a = vl.aovs.add(); a.name = 'npr_obj'; a.type = 'VALUE'
    a = vl.aovs.add(); a.name = 'npr_albedo'; a.type = 'COLOR'
    a = vl.aovs.add(); a.name = 'npr_spec'; a.type = 'VALUE'
    if scene_data.get('emissive'):
        a = vl.aovs.add(); a.name = 'npr_emit'; a.type = 'VALUE'
        a = vl.aovs.add(); a.name = 'npr_emitc'; a.type = 'COLOR'
    for g in range(len(groups)):
        a = vl.aovs.add(); a.name = 'npr_g%d' % g; a.type = 'VALUE'
    scene['npr_groups'] = json.dumps([g['key'] for g in groups])
    scene['npr_flags'] = flags_hash or ''
    toon_col = bpy.data.collections.new('NPR_TOON'); scene.collection.children.link(toon_col)
    mats, merged = {}, 0
    for o in [o for o in scene.objects if o.type == 'MESH']:
        b = scene_data['bodies'].get(o.name)
        if not b:
            continue
        me = o.data
        if 'custom_normal' in me.attributes:
            me.attributes.remove(me.attributes['custom_normal'])
        # Fusion meshes each B-rep face separately: weld so tangent seams are not open edges
        bm = bmesh.new(); bm.from_mesh(me); n0 = len(bm.verts)
        bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=job.get('weld', 5e-4))
        merged += n0 - len(bm.verts)
        # B-rep bodies: smooth, split at 30 deg. Mesh bodies: the Smooth meshes toggle, all smooth
        # (normals averaged across the facets) or flat facets
        is_mesh = bool(b.get('mesh'))
        smooth = bool(job.get('smoothMeshes', True)) if is_mesh else True
        for f in bm.faces:
            f.smooth = smooth
        bm.to_mesh(me); bm.free()
        if smooth and not is_mesh:
            try:
                me.set_sharp_from_angle(angle=math.radians(30))
            except Exception:
                pass
        def ours(src_rgb):
            alb = lin(src_rgb) if (b['color'] and src_rgb) else WHITE
            key = (tuple(round(c, 4) for c in alb), b['ao'])
            if key not in mats:
                mats[key] = make_material('npr_%d' % len(mats), (ALBEDO,) * 3, b['ao'], len(groups), albedo=alb)
            return mats[key]
        # one slot per Fusion appearance on this body (face-level appearances split a body);
        # the OBJ import keeps each face's slot through the weld
        src_colors = scene_data.get('materials', {})
        textures = scene_data.get('textures', {})
        if len(me.materials):
            for i, sm in enumerate(list(me.materials)):
                key_ = re.sub(r'\.\d{3}$', '', sm.name) if sm else ''
                tex = textures.get(key_)
                emit = scene_data.get('emissive', {}).get(key_)
                if emit and b.get('emitShow'):
                    ek = ('emit',) + tuple(round(c, 4) for c in emit)
                    if ek not in mats:
                        mats[ek] = make_emissive_material('npr_emit_%d' % len(mats), lin(emit), len(groups))
                    me.materials[i] = mats[ek]
                elif tex and b['color'] and b.get('texmap') and os.path.exists(tex['file']):
                    me.materials[i] = make_texture_material('npr_tex_%s_%s' % (o.name, i),
                                                            lin(src_colors.get(key_, b['rgb'])), b['ao'], len(groups), tex, b['texmap'])
                else:
                    me.materials[i] = ours(src_colors.get(key_, b['rgb']))
        else:
            emit = scene_data.get('emissive', {}).get((b.get('materials') or [''])[0])
            if emit and b.get('emitShow'):
                ek = ('emit',) + tuple(round(c, 4) for c in emit)
                if ek not in mats:
                    mats[ek] = make_emissive_material('npr_emit_%d' % len(mats), lin(emit), len(groups))
                me.materials.append(mats[ek])
            else:
                me.materials.append(ours(b['rgb']))
        o['npr_path'] = b['path']
        for g in range(len(groups)):
            o['npr_g%d' % g] = 1.0 if g in member.get(o.name, ()) else 0.0
        if b.get('opacity', 1.0) < 0.99:
            # translucent (Fusion component opacity): left out of the main pass so the parts behind
            # get their lines and AO; its own lines come from a second pass (render_glass_lines)
            glass_col = bpy.data.collections.get('NPR_GLASS')
            if glass_col is None:
                glass_col = bpy.data.collections.new('NPR_GLASS'); scene.collection.children.link(glass_col)
            glass_col.objects.link(o)
            o['npr_opacity'] = float(b['opacity'])
        elif b['toon']:
            toon_col.objects.link(o)   # detail lines only from here; everything still occludes
    for i, grp in enumerate(leaf):
        col = bpy.data.collections.new('NPR_BOLDPART_%03d' % i); col['npr_key'] = grp['key']
        scene.collection.children.link(col)
        for bid in grp['members']:
            ob = bpy.data.objects.get(bid)
            if ob:
                col.objects.link(ob)
    nd = build_decals(scene, scene_data, len(groups), job.get('bin') or os.path.join(os.path.dirname(job['scene']), 'scene.bin'))
    if nd:
        tlog('decals: %d' % nd)
    world = bpy.data.worlds.new('NPR_Sky'); scene.world = world
    bg = world.node_tree.nodes['Background']
    bg.inputs['Color'].default_value = (1, 1, 1, 1); bg.inputs['Strength'].default_value = SKY
    cd = bpy.data.cameras.new('NPR_Cam')
    co = bpy.data.objects.new('NPR_Cam', cd); scene.collection.objects.link(co); scene.camera = co
    tlog('build: bodies=%d materials=%d bold parts=%d bold groups=%d welded=%d' % (len(bodies), len(mats), len(leaf), len(groups), merged))
    bpy.ops.wm.save_as_mainfile(filepath=job['blend'], compress=False)


# ---------------------------------------------------------------- per render
def apply_camera(scene):
    c = json.load(open(job['camera']))
    co = scene.camera; cd = co.data
    eye, target, up = Vector(c['eye']), Vector(c['target']), Vector(c['up'])
    f = (target - eye).normalized(); r = f.cross(up).normalized(); u = r.cross(f).normalized()
    dist = (target - eye).length
    cd.sensor_fit = 'VERTICAL'; cd.clip_start = 0.05; cd.clip_end = 1e7
    crop_h = float(job.get('cropH', 1.0))   # the frame's share of the viewport height (letterbox < 1)
    if c['cameraType'] == 0:     # orthographic: frame height == viewExtents (or extents box fitted)
        oe = c.get('orthoExtents')
        cd.type = 'ORTHO'
        va = float(job.get('viewAspect', H / W))     # the VIEWPORT's h/w: the crop is taken from it
        cd.ortho_scale = (max(oe[1], oe[0] * va) if oe else c['viewExtents']) * crop_h
        # Just outside the model, never far away: ray-hit precision scales with distance, and at 1 km
        # (the old placement) it was ~0.1 mm, enough for a 0.05 mm vinyl skin's inner and outer faces
        # to fight (Inkwell, 2026-12-15, drone nose).
        pts = [o.matrix_world @ Vector(cn) for o in scene.objects if o.type == 'MESH' for cn in o.bound_box]
        reach = max(((p - target).length for p in pts), default=dist) * 1.1 + 1.0
        pos = target + (eye - target).normalized() * reach
        cd.clip_start = max(0.001, reach * 1e-4); cd.clip_end = reach * 3
        frame_h = cd.ortho_scale
    else:                        # perspective: perspectiveAngle is the vertical FOV
        cd.type = 'PERSP'; cd.angle = 2 * math.atan(math.tan(c['perspectiveAngle'] / 2) * crop_h); pos = eye
        frame_h = 2 * dist * math.tan(cd.angle / 2)
    co.matrix_world = Matrix(((r.x, u.x, -f.x, pos.x), (r.y, u.y, -f.y, pos.y), (r.z, u.z, -f.z, pos.z), (0, 0, 0, 1)))
    return frame_h


def auto_ground(meshes, ax, sgn):
    """Height (along up, signed) of the lowest SUBSTANTIAL downward-facing surface: the model's
    floor. The lowest point overall failed when small parts dip below it (the drone's prop arms
    3.2 cm through the pad: the ground dropped and the pad floated, 2026-12-17). Downward-facing
    area is binned by height; the lowest bin with at least 10% of the biggest bin's area wins."""
    hs, ar = [], []
    for o in meshes:
        me = o.data; n = len(me.polygons)
        if not n:
            continue
        M = np.array(o.matrix_world)
        c = np.zeros(n * 3, np.float32); me.polygons.foreach_get('center', c)
        nr = np.zeros(n * 3, np.float32); me.polygons.foreach_get('normal', nr)
        a = np.zeros(n, np.float32); me.polygons.foreach_get('area', a)
        c = c.reshape(-1, 3) @ M[:3, :3].T + M[:3, 3]
        nw = nr.reshape(-1, 3) @ np.linalg.inv(M[:3, :3])          # normals: inverse-transpose
        nw /= np.maximum(np.linalg.norm(nw, axis=1, keepdims=True), 1e-12)
        down = nw[:, ax] * sgn < -0.7
        if down.any():
            hs.append(c[down, ax] * sgn); ar.append(a[down] * abs(np.linalg.det(M[:3, :3])) ** (2 / 3))
    if not hs:
        return min((o.matrix_world @ Vector(cn))[ax] * sgn for o in meshes for cn in o.bound_box)
    h = np.concatenate(hs); a = np.concatenate(ar)
    lo, hi = float(h.min()), float(h.max())
    step = max((hi - lo) / 2000.0, 1e-3)
    bins = np.floor((h - lo) / step).astype(np.int64)
    area = np.bincount(bins, weights=a)
    k = int(np.nonzero(area >= 0.1 * area.max())[0][0])
    floor = float(h[bins == k].min())
    tlog('ground: floor at %.2f (lowest point %.2f)' % (floor * sgn, lo * sgn))
    return floor


def add_ground(scene):
    """Invisible shadow-catcher plane under the model: under the uniform sky it records only the
    occlusion that falls on it (ground AO), in alpha when the film is transparent. 'Down' is the
    camera's dominant up axis, so it works for Y-up and Z-up designs."""
    old_g = bpy.data.objects.get('NPR_Ground')
    if old_g:
        bpy.data.objects.remove(old_g, do_unlink=True)
    if not job.get('ground'):
        return
    up = Vector(json.load(open(job['camera']))['up'])
    ax = max(range(3), key=lambda i: abs(up[i]))
    sgn = 1.0 if up[ax] > 0 else -1.0
    meshes = [o for o in scene.objects if o.type == 'MESH' and not o.name.startswith('NPR_')]
    pts = [o.matrix_world @ Vector(c) for o in meshes for c in o.bound_box]
    if not pts:
        return
    if job.get('groundHeight') is not None:                          # set by the user (cm, along up)
        base = float(job['groundHeight']) * sgn - sgn * 0.002
    else:
        base = auto_ground(meshes, ax, sgn) * sgn - sgn * 0.002         # a hair below the floor
    others = [i for i in range(3) if i != ax]
    centre = [0.5 * (min(p[i] for p in pts) + max(p[i] for p in pts)) for i in range(3)]
    span = max(max(p[i] for p in pts) - min(p[i] for p in pts) for i in range(3)) * 50
    corners = []
    for du, dv in ((-1, -1), (1, -1), (1, 1), (-1, 1)):
        v = [0.0, 0.0, 0.0]
        v[ax] = base
        v[others[0]] = centre[others[0]] + du * span
        v[others[1]] = centre[others[1]] + dv * span
        corners.append(v)
    me = bpy.data.meshes.new('NPR_Ground')
    me.from_pydata(corners, [], [(0, 1, 2, 3)])
    me.update()
    if (Vector(corners[1]) - Vector(corners[0])).cross(Vector(corners[2]) - Vector(corners[0]))[ax] * sgn < 0:
        me.flip_normals()
    m = bpy.data.materials.get('NPR_GroundMat') or bpy.data.materials.new('NPR_GroundMat')
    me.materials.append(m)
    g = bpy.data.objects.new('NPR_Ground', me)
    g.is_shadow_catcher = True
    # it only catches: invisible to the model's own light rays, so walls still see the sky below the
    # horizon (as if the floor bounced it back) instead of going half-dark
    if not job.get('groundBlocks', True):
        g.visible_shadow = False; g.visible_diffuse = False; g.visible_glossy = False
        g.visible_transmission = False; g.visible_volume_scatter = False
    scene.collection.objects.link(g)


def key_dir():
    """Direction TO the key light: from above, a little left of and in front of the camera."""
    c = json.load(open(job['camera']))
    eye, target, up = Vector(c['eye']), Vector(c['target']), Vector(c['up'])
    f = (target - eye).normalized(); r = f.cross(up).normalized()
    ax = max(range(3), key=lambda i: abs(up[i]))
    world_up = Vector([0, 0, 0]); world_up[ax] = 1.0 if up[ax] > 0 else -1.0
    return (world_up * 1.0 - r * 0.45 - f * 0.35).normalized()


def add_key(scene):
    """Soft key light from above, a little left of and in front of the camera, sized relative to the
    sky (key = 0.3 means 30% of the sky's light on an up-facing surface)."""
    old_k = bpy.data.objects.get('NPR_Key')
    if old_k:
        bpy.data.objects.remove(old_k, do_unlink=True)
    k = float(job.get('key', 0.0))
    if k <= 0:
        return
    to_light = key_dir()
    ld = bpy.data.lights.new('NPR_Key', 'SUN')
    ld.energy = k * math.pi * SKY            # sky of radiance SKY gives pi*SKY on an up-facing surface
    ld.angle = math.radians(float(job.get('keySoftness', 40)))
    lo = bpy.data.objects.new('NPR_Key', ld)
    lo.rotation_euler = (-to_light).to_track_quat('-Z', 'Y').to_euler()
    scene.collection.objects.link(lo)


def hex_srgb(h, default=None):
    """'#rrggbb' -> sRGB 0-1 triple (default: the ink)."""
    try:
        return np.array([int(h[i:i + 2], 16) / 255.0 for i in (1, 3, 5)], np.float32)
    except Exception:
        return np.array(default if default is not None else (INK, INK, INK), np.float32)


def ink_material(color=None, alpha=1.0):
    """Grease Pencil ink, one material per colour and opacity (sRGB triple; None = INK). The lines
    pass keeps the strokes' colour and alpha, so toon and bold lines can each have their own."""
    c = tuple(float(x) for x in (color if color is not None else (INK, INK, INK)))
    alpha = max(0.0, min(1.0, float(alpha)))
    name = 'NPR_Ink_%02x%02x%02x_%03d' % (*(int(round(x * 255)) for x in c), int(round(alpha * 100)))
    m = bpy.data.materials.get(name)
    if not m:
        m = bpy.data.materials.new(name); bpy.data.materials.create_gpencil_data(m)
    m.grease_pencil.color = (*lin(c), alpha)                 # GP colour is scene-linear
    return m


def detail_lines(weight_px, frame_h, collection, name='NPR_Lines_Detail', crease=True, color=None, alpha=1.0,
                 kinds='all'):
    """One Line Art Grease Pencil object. kinds: 'all', 'contour' (silhouettes only) or 'inner'
    (creases, material borders, intersections: no silhouettes). Line style (taper, sketch) comes
    from job['lineFx'] and applies to the detail lines only."""
    bpy.ops.object.grease_pencil_add(type='LINEART_SCENE')
    gp = bpy.context.view_layer.objects.active
    gp.name = name
    ink = ink_material(color, alpha)
    gp.data.materials.clear(); gp.data.materials.append(ink)
    mod = [m for m in gp.modifiers if 'LINEART' in m.type][0]
    mod.target_material = ink
    px_world = PX * frame_h / H                          # world length of one output pixel at target distance
    mod.radius = 0.5 * weight_px * px_world
    inner = crease and kinds != 'contour'
    mod.use_contour = kinds != 'inner'
    mod.use_crease = inner
    mod.use_material = inner    # detail pass: a line where two colours meet on one body (a painted ring)
    mod.use_intersection = inner and job.get('intersections', True)   # where parts touch or pass through
    mod.use_loose = False; mod.use_edge_mark = False
    mod.crease_threshold = math.radians(job.get('creaseDeg', 135))
    mod.source_type = 'COLLECTION'; mod.source_collection = collection
    # (Back-face culling made Line Art ~30% faster but drew hidden edges through the drone, 2026-12-20.)
    if kinds == 'split':
        # silhouettes heavier than the lines inside: a second Line Art modifier on the SAME object,
        # reusing the first one's occlusion result (use_cache) instead of a second object computing
        # it all again
        mod.use_crease = mod.use_material = mod.use_intersection = False
        m2 = gp.modifiers.new('NPR_Inner', 'LINEART')
        for attr in ('source_type', 'source_collection', 'target_layer', 'target_material', 'crease_threshold'):
            try:
                setattr(m2, attr, getattr(mod, attr))
            except Exception:
                pass
        m2.use_cache = True
        m2.radius = mod.radius / max(1.0, float(job.get('silhouetteWeight', 1.0)))
        m2.use_contour = False; m2.use_crease = True; m2.use_material = True
        m2.use_intersection = bool(job.get('intersections', True))
        m2.use_loose = False; m2.use_edge_mark = False
    if crease:
        line_fx(gp, job.get('lineFx') or {}, px_world)
    return gp


def line_fx(gp, fx, px_world):
    """Grease Pencil modifiers after Line Art. fx: taper (0-1: thinner stroke ends), sketch (0-1:
    wobble, overshoot past corners, a second loose stroke)."""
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


def dilate(arr, r, op=np.maximum):
    """Octagonal (near-round) dilation by r px. op=np.minimum dilates a min-field (depth)."""
    a = arr.copy()
    for i in range(int(round(r))):
        b = a.copy()
        b[1:, :] = op(b[1:, :], a[:-1, :]); b[:-1, :] = op(b[:-1, :], a[1:, :])
        b[:, 1:] = op(b[:, 1:], a[:, :-1]); b[:, :-1] = op(b[:, :-1], a[:, 1:])
        if i % 2:
            b[1:, 1:] = op(b[1:, 1:], a[:-1, :-1]); b[:-1, :-1] = op(b[:-1, :-1], a[1:, 1:])
            b[1:, :-1] = op(b[1:, :-1], a[:-1, 1:]); b[:-1, 1:] = op(b[:-1, 1:], a[1:, :-1])
        a = b
    return a


def read_exr(path):
    inp = oiio.ImageInput.open(path)
    ch, k = {}, 0
    while inp.seek_subimage(k, 0):
        names = inp.spec().channelnames
        a = np.asarray(inp.read_image(oiio.FLOAT)).reshape(H, W, len(names))
        for i, n in enumerate(names):
            ch[n.split('.', 1)[-1]] = a[..., i]      # strip view-layer prefix
        k += 1
    inp.close()
    return ch


def to_srgb(x):
    x = np.clip(x, 0, 1)
    return np.where(x <= 0.0031308, 12.92 * x, 1.055 * np.power(x, 1 / 2.4) - 0.055)


def shadow_weight(N):
    """How much a tint applies at each pixel of our layer: 0 on lit / near-white areas, building to
    1 in the deep shadows (by the layer's own darkness), so tints colour shadows, not the whole part
    (a global umber turned every white part beige, 2026-12-18)."""
    dark = 1.0 - N.mean(-1, keepdims=True)
    t = np.clip((dark - 0.04) / 0.5, 0, 1)
    return t * t * (3 - 2 * t)                          # smoothstep


def shadow_tint(N, tint):
    """Tint our toon + AO layer: each channel raised to a power set by the tint colour, so white
    stays white, ink stays near black and the greys in between take the tint's hue (a warm tint keeps
    yellows and oranges from going olive under grey shadows). A neutral grey tint changes nothing."""
    T = np.clip(np.array(tint, np.float32), 0.02, 0.98)
    L = float(T.mean())
    if abs(L - 0.5) < 1e-6 and np.allclose(T, L):
        return N
    e = np.log(T) / np.log(L) if 0.02 < L < 0.98 else np.ones(3, np.float32)
    e = 1 + (e - 1) * shadow_weight(N)                   # shadows only
    return np.power(np.clip(N, 1e-6, 1), e)


def box_blur(img, r):
    """Box blur by r px (summed-area table): smooths the local colour so edges and texture don't speckle."""
    r = int(max(1, r))
    p = np.pad(img, ((r + 1, r), (r + 1, r), (0, 0)), mode='edge').astype(np.float64)
    c = p.cumsum(0).cumsum(1)
    k = 2 * r + 1
    out = c[k:, k:] - c[:-k, k:] - c[k:, :-k] + c[:-k, :-k]
    return (out / (k * k)).astype(np.float32)


WARM_BIAS = 0.5


def local_tint_exponents(B, strength, hue_shift, target=330.0):
    """Per-pixel shadow tint taken from Fusion's own colour: a muted version of the local hue,
    shifted toward red-magenta (blue -> purple, amber -> red, as painters shade). Returns per-pixel,
    per-channel exponents for shadow_tint's power law; neutral pixels (white, grey) get 1."""
    C = box_blur(B, max(2, B.shape[0] / 400.0))
    mx = C.max(-1); mn = C.min(-1); d = mx - mn
    r_, g_, b_ = C[..., 0], C[..., 1], C[..., 2]
    h = np.zeros_like(mx)
    m = d > 1e-5
    rm = m & (mx == r_); gm = m & (mx == g_) & ~rm; bm = m & ~rm & ~gm
    h[rm] = (60 * ((g_[rm] - b_[rm]) / d[rm])) % 360
    h[gm] = 60 * ((b_[gm] - r_[gm]) / d[gm]) + 120
    h[bm] = 60 * ((r_[bm] - g_[bm]) / d[bm]) + 240
    sat = np.where(mx > 1e-5, d / np.maximum(mx, 1e-5), 0)
    delta = ((target - h + 180) % 360) - 180                      # shortest way to the target hue
    h2 = (h + np.sign(delta) * np.minimum(np.abs(delta), hue_shift)) % 360
    # favour warm colours: cool hues (centred on 210 deg, cyan-blue) lose up to WARM_BIAS of their
    # shadow saturation, so blues don't go a toy-like ultramarine; ambers and reds keep theirs
    cool = np.maximum(0, np.cos(np.radians(h - 210.0)))
    s2 = np.clip(sat * strength * (1 - WARM_BIAS * cool), 0, 0.9)
    # HSV -> RGB at V = 0.5: only the channel ratios matter to the power law
    v = 0.5
    k = lambda n: (n + h2 / 60) % 6
    f = lambda n: v - v * s2 * np.maximum(0, np.minimum(np.minimum(k(n), 4 - k(n)), 1))
    T = np.clip(np.stack([f(5), f(3), f(1)], -1), 0.02, 0.98)
    L = T.mean(-1, keepdims=True)
    return np.log(T) / np.log(np.clip(L, 0.02, 0.98))


def fusion_blend(B, N):
    """Fusion shading: Fusion's image B (base) with our toon + AO layer N (top), display space.
    Each blend mode's change to B is scaled by its strength and the changes are added, so the mix is
    independent of order; 0% everywhere = Fusion's image alone."""
    hx = job.get('shadowTint') or '#808080'
    N = shadow_tint(N, [int(hx[i:i + 2], 16) / 255.0 for i in (1, 3, 5)])
    ls = float(job.get('shadowLocal', 0.0))
    if ls > 0:                                        # local shadow colour, on top of the global tint
        e = local_tint_exponents(B, ls, float(job.get('shadowHueShift', 30.0)))
        N = np.power(np.clip(N, 1e-6, 1), 1 + (e - 1) * shadow_weight(N))   # shadows only
    if LAYERS is not None:
        LAYERS['shadow'] = (np.clip(N, 0, 1), None)         # the tinted shadow layer, over white
    modes = {'multiply': B * N,
             'linearBurn': np.clip(B + N - 1, 0, 1),
             'colorBurn': 1 - np.clip((1 - B) / np.maximum(N, 1e-4), 0, 1)}
    w = job.get('blendMix') or {'multiply': 1.0}             # ('blend' is the .blend path)
    out = B.copy()
    for k, v in modes.items():
        if w.get(k):
            out += float(w[k]) * (v - B)
    return np.clip(out, 0, 1)


def composite(exr, out_path, group_keys, glass_lines=None, main_lines=None):
    ch = read_exr(exr)
    a = ch['Combined.A'][..., None]
    rgb = np.stack([ch['Combined.R'], ch['Combined.G'], ch['Combined.B']], -1)
    ev = float(job.get('exposure', 0.0))                # Rhino's Arctic sits ~+0.6 EV: up-facing clips to white
    rgb = to_srgb(rgb / np.maximum(a, 1e-6) * (2.0 ** ev))   # EXR is premultiplied scene-linear
    z = ch.get('Depth.Z')
    if job.get('ground'):
        # ground-shadow pixels (alpha from the shadow catcher, no object there): drop the faint
        # far-field tail and denoiser specks so cut-outs stay clean; contact shadows keep full strength
        obj0 = next((v for k_, v in ch.items() if k_.split('.')[0] == 'npr_obj'), None)
        if obj0 is not None:
            floor = 0.015
            ground_px = (obj0 < 0.01) & (a[..., 0] < 0.6)
            a = np.where(ground_px[..., None], np.clip((a - floor) / (1 - floor), 0, 1), a)
    # Colour: the base image B (over white) is Fusion's shaded viewport (Fusion shading) or our flat
    # appearance colours (the npr_albedo AOV: colour flags, textures, decals). Either way the AO layer
    # (rendered on white) is blended over it the same way, BEFORE lines and strokes go on at full ink.
    B = Bcov = None
    if job.get('fusionImage') and os.path.exists(job['fusionImage']):
        cfg = oiio.ImageSpec(); cfg.attribute('oiio:UnassociatedAlpha', 1)   # PNG alpha straight, as stored
        fi = oiio.ImageInput.open(job['fusionImage'], cfg)
        fs = fi.spec(); F = fi.read_image(oiio.FLOAT).reshape(fs.height, fs.width, -1); fi.close()
        if fs.width >= W and fs.height >= H and (fs.width, fs.height) != (W, H):
            x0, y0 = (fs.width - W) // 2, (fs.height - H) // 2  # the capture is the whole viewport
            F = np.ascontiguousarray(F[y0:y0 + H, x0:x0 + W])
            fs = oiio.ImageSpec(W, H, F.shape[-1], oiio.FLOAT)
        if (fs.width, fs.height) != (W, H):
            print('NPR Fusion shading size %dx%d differs from the render %dx%d: using flat colour' % (fs.width, fs.height, W, H))
        else:
            Bcov = F[..., 3:4] if F.shape[-1] > 3 else np.ones_like(F[..., :1])
            B = np.clip(F[..., :3] * Bcov + (1 - Bcov), 0, 1)
    Ba = Bacov = None                                        # our flat appearance colours, over white
    if 'npr_albedo.R' in ch:
        cov = next((v for k_, v in ch.items() if k_.split('.')[0] == 'npr_obj'), None)
        Bacov = np.clip(cov if cov is not None else a[..., 0], 0, 1)[..., None]
        raw = np.stack([ch['npr_albedo.R'], ch['npr_albedo.G'], ch['npr_albedo.B']], -1)
        alb = to_srgb(np.clip(raw / np.maximum(Bacov, 1e-4), 0, 1))   # AOV colour is coverage-weighted at edges
        Ba = alb * Bacov + (1 - Bacov)
    if LAYERS is not None and B is not None and Ba is not None:
        # Fusion colour with the flat colour as its own layer above it: Flat color % is that
        # layer's opacity (a Normal layer at k over Fusion = the mix below), so it can be tuned in
        # Photoshop and pulled back
        LAYERS['fusion'] = (np.clip((B - (1 - Bcov)) / np.maximum(Bcov, 1e-6), 0, 1), Bcov[..., 0])
        LAYERS['flat'] = (np.clip((Ba - (1 - Bacov)) / np.maximum(Bacov, 1e-6), 0, 1), Bacov[..., 0])
    if B is None:
        B, Bcov = Ba, Bacov
    elif Ba is not None and float(job.get('flatMix', 0)) > 0:
        # Fusion shading with some flat colour mixed in: crisper, truer hues under Fusion's lighting
        k = min(1.0, float(job.get('flatMix', 0)))
        B = B * (1 - k) + Ba * k
        Bcov = np.maximum(Bcov, Bacov)
    if LAYERS is not None and B is not None and 'fusion' not in LAYERS:
        LAYERS['color'] = (np.clip((B - (1 - Bcov)) / np.maximum(Bcov, 1e-6), 0, 1), Bcov[..., 0])
    if B is not None:
        # our layer over white too: where it's empty (background, translucent parts left out) it must
        # leave the colour alone, not blend in the empty pixels' colour
        Nw = np.clip(rgb, 0, 1) * a + (1 - a)
        C = fusion_blend(B, Nw)                              # composited over white
        a = np.maximum(a, Bcov)
        # back to straight colour + alpha, so the ground shadow isn't counted twice when the white
        # background (or a transparent one) is applied below
        rgb = np.clip((C - (1 - a)) / np.maximum(a, 1e-6), 0, 1)
    sp = ch.get('npr_spec') if 'npr_spec' in ch else next((v for k_, v in ch.items() if k_.split('.')[0] == 'npr_spec'), None)
    if job.get('highlight') and sp is not None:
        # a flat highlight where the normal is within `size` degrees of the key's half-vector: on a
        # tube that's a strip along its length, like a marker rendering's white gel-pen glint
        cov = next((v for k_, v in ch.items() if k_.split('.')[0] == 'npr_obj'), None)
        cov = np.clip(cov if cov is not None else a[..., 0], 0, 1)
        nh = np.clip(sp / np.maximum(cov, 1e-4), -1, 1)          # AOV is coverage-weighted at edges
        size = math.radians(max(0.5, float(job.get('highlightSize', 12))))
        soft = max(0.0, min(0.95, float(job.get('highlightSoft', 0.3))))
        lo, hi = math.cos(size * (1 + soft)), math.cos(size * (1 - soft))
        t = np.clip((nh - lo) / max(hi - lo, 1e-6), 0, 1)
        hcov = (t * t * (3 - 2 * t)) * cov
        hm = hcov * float(job.get('highlightOpacity', 0.85))
        hc = hex_srgb(job.get('highlightColor', '#ffffff'))
        hm = hm[..., None]
        rgb = rgb * (1 - hm) + hc * hm
        if LAYERS is not None:
            LAYERS['highlight'] = {'fill': hc, 'mask': hcov}
    em = next((v for k_, v in ch.items() if k_.split('.')[0] == 'npr_emit'), None)
    if em is not None and em.max() > 0:
        m = np.clip(em, 0, 1)[..., None]
        raw = np.stack([ch['npr_emitc.R'], ch['npr_emitc.G'], ch['npr_emitc.B']], -1)
        ec = to_srgb(np.clip(raw / np.maximum(m, 1e-4), 0, 1))     # AOV colour is coverage-weighted at edges
        gpx = float(job.get('glowPx', 0)) * PX
        if gpx >= 1:
            # outer glow, like Photoshop's: the emissive colour spread around the part, laid OVER the
            # image (normal mode). Screen did nothing over white, where most of these illustrations sit
            P = ec * m
            r = max(1, int(round(gpx / 3)))
            gm, gc = m, P
            for _ in range(3):                                 # three box blurs ~ a Gaussian
                gm = box_blur(gm, r); gc = box_blur(gc, r)
            ga = np.clip(gm * 2.0 * float(job.get('glowStrength', 0.6)), 0, 1)
            gcol = gc / np.maximum(gm, 1e-6)
            if LAYERS is not None:
                LAYERS['glow'] = (np.clip(gcol, 0, 1), ga[..., 0])
            # over the image; on a transparent background the glow keeps its own alpha
            P_ = rgb * a * (1 - ga) + gcol * ga                # premultiplied 'over'
            a = np.clip(a + ga * (1 - a), 0, 1)
            rgb = np.where(a > 1e-6, P_ / np.maximum(a, 1e-6), rgb)
        rgb = rgb * (1 - m) + ec * m                           # flat fill, on top of the shading
        if LAYERS is not None:
            LAYERS['emissive'] = (ec, m[..., 0])
        a = np.maximum(a, m)
    lcol, lop = hex_srgb(job.get('lineColor')), float(job.get('lineOpacity', 1.0))
    bcol, bop = hex_srgb(job.get('boldColor')), float(job.get('boldOpacity', 1.0))
    for name_, lines in (('lines', main_lines), ('glassLines', glass_lines)):   # Line Art strokes, on top
        if lines is None or lines[0].shape != a.shape[:2]:
            continue
        toon, bold = lines                                 # coverages; bold = single bold parts
        wt, wb = (toon * lop)[..., None], (bold * bop)[..., None]
        gl = np.clip(wt + wb, 0, 1)
        rgb = rgb * (1 - gl) + lcol * wt + bcol * wb
        a = np.maximum(a, gl)
        if LAYERS is not None:
            if toon.max() > 0:
                LAYERS[name_] = {'fill': lcol, 'mask': toon}
            if bold.max() > 0:
                LAYERS['bold'] = {'fill': bcol, 'mask': bold}
    def aov(name):
        return next((v for k_, v in ch.items() if k_.split('.')[0] == name), None)
    obj = aov('npr_obj')
    obj = np.clip(obj, 0, 1) if obj is not None else np.clip(a[..., 0], 0, 1)

    # Line Art strokes write a depth slightly in front of the surface they sit on, so a line along the
    # group's edge read as 'a part in front' and its pixels were skipped: a light seam inside the outline.
    # Open the depth (max then min filter) so features thinner than any line disappear; real parts in
    # front are wider and keep their depth.
    zs = None
    if z is not None:
        lw = max(job.get('detailPx', 2.0), job.get('boldPx', 4.5)) * PX
        rz = int(math.ceil(lw / 2)) + 1
        zs = dilate(dilate(z, rz, np.maximum), rz, np.minimum)

    def stroke(cover, width_px, depth_test, centered=True, color=None, opacity=1.0, layer=None):
        """Line of total width width_px CENTERED on the edge of `cover` (like Line Art strokes):
        half on the part itself (always on top), half outside it. The outside half is hidden where a
        part in front of the group covers it (depth_test).
        The outside half goes BEHIND the group, like a Photoshop outside stroke: it fills the empty
        share of anti-aliased edge pixels and replaces only what isn't the group. Painting it over the
        pixel (and keeping the edge pixel's partial alpha) left a see-through seam along the edge."""
        nonlocal rgb, a
        w = max(1.0, width_px)
        r_out, r_in = (int(math.ceil(w / 2)), int(math.floor(w / 2))) if centered else (int(round(w)), 0)
        d = dilate(cover, r_out)                                  # stroke disk, edge included
        a0 = a[..., 0]
        empty = 1 - a0
        other = np.clip(a0 - cover, 0, 1)                         # parts behind / lines, not the group
        if depth_test and zs is not None:
            z = zs
            solid = cover > 0.5
            zg = dilate(np.where(solid, z, np.inf), r_out + 1, np.minimum)
            # skip only what is clearly IN FRONT of the group. Edge pixels carry the group's own depth
            # (z == zg); requiring 'behind' left the anti-aliased ring un-inked: the white seam.
            other = other * ((a0 < 0.5) | (z >= zg * 0.995))
        op = max(0.0, min(1.0, float(opacity)))
        f = d * other * op                                        # share of the pixel to repaint as ink
        fill = d * empty * op                                         # empty share the stroke fills (behind)
        P = rgb * a
        ink = np.asarray(color if color is not None else (INK, INK, INK), np.float32)
        P = P * (1 - f / np.maximum(a0, 1e-6))[..., None] + ink * (f + fill)[..., None]
        a = (a0 + fill)[..., None]
        rgb = P / np.maximum(a, 1e-6)
        cov_ = d * (other + empty)                                # the stroke at 100%, for the PSD's mask
        if r_in > 0:                                              # inner half: on top of the group
            icov = cover * dilate(1 - cover, r_in)
            cov_ = cov_ + icov
            inner = (icov * op)[..., None]
            rgb = rgb * (1 - inner) + ink * inner
        if LAYERS is not None and layer:
            m0 = LAYERS[layer]['mask'] if layer in LAYERS else 0      # several bold outlines: one layer
            LAYERS[layer] = {'fill': ink, 'mask': 1 - (1 - m0) * (1 - np.clip(cov_, 0, 1))}

    drawn = 0
    for g, key in enumerate(group_keys):
        cov = next((v for k_, v in ch.items() if k_.split('.')[0] == 'npr_g%d' % g), None)
        if cov is None:
            print('NPR missing AOV for group', g); continue
        if job.get('assemblyStroke') and key == 'root':
            continue                                    # the assembly stroke is the root outline
        stroke(np.clip(cov, 0, 1), job.get('boldPx', 4.5) * PX * LA_FACTOR, True, color=hex_srgb(job.get('boldColor')),
               opacity=job.get('boldOpacity', 1.0), layer='bold'); drawn += 1
    if job.get('assemblyStroke'):
        # outside only (never covers parts); a setting of W puts W/2 outside, like the outer half of a Line Art line
        stroke(obj, job.get('assemblyPx', 3) * PX * 0.5, False, centered=False, color=hex_srgb(job.get('assemblyColor')),
               opacity=job.get('assemblyOpacity', 1.0), layer='assembly')
    if job.get('background', 'white') == 'white':
        rgb = rgb * a + (1 - a); a = np.ones_like(a)
    img = (np.clip(np.concatenate([rgb, a], -1), 0, 1) * 255 + 0.5).astype(np.uint8)
    out = oiio.ImageOutput.create(out_path)
    out.open(out_path, oiio.ImageSpec(W, H, 4, 'uint8'))
    out.write_image(img); out.close()
    if LAYERS is not None:
        write_layers(out_path, img)
    return drawn


# ---------------------------------------------------------------- PSD output
# (name, layer key, blend mode, opacity %, visible). Bottom to top. The three shadow layers are the
# same tinted shadow image in Multiply / Linear Burn / Color Burn at the Blend mix strengths: drag
# their opacities in Photoshop, then Pull look brings the numbers back. Photoshop STACKS them (each
# applies to the result below) where Inkwell mixes them side by side, so the two match closely,
# not exactly.
def psd_stack():
    w = job.get('blendMix') or {}
    pct = lambda k, d=1.0: 100.0 * float(job.get(k, d))
    return [('Color', 'color', 'NORMAL', 100, True),
            ('Fusion shading', 'fusion', 'NORMAL', 100, True),        # Fusion colour source:
            ('Flat color', 'flat', 'NORMAL', round(100 * float(job.get('flatMix', 0))), True),   # these two
            ('Shadow - Multiply', 'shadow', 'MULTIPLY', round(100 * float(w.get('multiply', 0))), True),
            ('Shadow - Linear Burn', 'shadow', 'LINEARBURN', round(100 * float(w.get('linearBurn', 0))), True),
            ('Shadow - Color Burn', 'shadow', 'COLORBURN', round(100 * float(w.get('colorBurn', 0))), True),
            ('Highlight', 'highlight', 'NORMAL', pct('highlightOpacity', 0.85), True),
            ('Emissive glow', 'glow', 'NORMAL', 100, True),
            ('Emissive', 'emissive', 'NORMAL', 100, True),
            ('Toon lines', 'lines', 'NORMAL', pct('lineOpacity'), True),
            ('Translucent lines', 'glassLines', 'NORMAL', pct('lineOpacity'), True),
            ('Bold outlines', 'bold', 'NORMAL', pct('boldOpacity'), True),
            ('Assembly stroke', 'assembly', 'NORMAL', pct('assemblyOpacity'), True),
            ('Inkwell composite (reference)', 'reference', 'NORMAL', 100, False)]


def write_layers(out_path, final_img):
    """<name>.psd beside the PNG: every layer with its name, blend mode, opacity and visibility,
    written directly (blender/psdwriter.py; no Photoshop needed). Lines, outlines and highlight are
    Solid Color fill layers, so their colours stay live. The whole look (Inkwell's settings) goes
    into File Info > Instructions for Pull look."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import psdwriter
    LAYERS['reference'] = (final_img[..., :3] / 255.0, final_img[..., 3] / 255.0)
    white = job.get('background', 'white') == 'white'
    stack = []
    if white:
        stack.append({'name': 'Background', 'rgba': np.full((H, W, 4), 255, np.uint8), 'mode': 'NORMAL',
                      'opacity': 100, 'visible': True})
    cache = {}
    for name, key, mode, op, vis in psd_stack():
        if key not in LAYERS:
            continue
        if isinstance(LAYERS[key], dict):                  # one live colour: a Solid Color fill + mask
            L_ = LAYERS[key]
            stack.append({'name': name, 'mode': mode, 'opacity': op, 'visible': vis,
                          'fill': [float(c) * 255 for c in L_['fill']],
                          'mask': (np.clip(L_['mask'], 0, 1) * 255 + 0.5).astype(np.uint8)})
            continue
        if key not in cache:
            rgb, al = LAYERS[key]
            al = np.ones((H, W), np.float32) if al is None else al
            cache[key] = (np.clip(np.concatenate([np.asarray(rgb, np.float32).reshape(H, W, 3), al[..., None]], -1), 0, 1)
                          * 255 + 0.5).astype(np.uint8)
        stack.append({'name': name, 'rgba': cache[key], 'mode': mode, 'opacity': op, 'visible': vis})
    merged = final_img[..., :3] if white else final_img
    path = os.path.splitext(out_path)[0] + '.psd'
    psdwriter.write_psd(path, W, H, stack, np.ascontiguousarray(merged), 
                        instructions='Inkwell ' + json.dumps({'v': 2, 'look': job.get('look') or {}}))
    tlog('PSD: %d layers, %s' % (len(stack), path))


TOON_ID, BOLD_ID = (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)     # stroke colours in the lines pass: which kind, not the look


def lines_only_pass(scene, frame_h, specs, label):
    """Render only Grease Pencil Line Art strokes, as an alpha layer: every mesh hidden from the
    camera but still there for Line Art, so parts in front still hide lines. specs: (weight_px,
    collection, name, crease). 1 sample, no denoise."""
    progress(0.0, label)
    for ob in [o for o in scene.objects if o.type == 'GREASEPENCIL']:
        bpy.data.objects.remove(ob, do_unlink=True)
    meshes = [o for o in scene.objects if o.type == 'MESH']
    saved = {o.name: o.visible_camera for o in meshes}
    for o in meshes:
        o.visible_camera = False
    for spec in specs:
        weight, col, name, crease = spec[:4]
        detail_lines(weight, frame_h, col, name=name, crease=crease,
                     color=spec[4] if len(spec) > 4 else None, alpha=spec[5] if len(spec) > 5 else 1.0,
                     kinds=spec[6] if len(spec) > 6 else 'all')
    c = scene.cycles; r = scene.render
    s0, d0, f0 = c.samples, c.use_denoising, r.filepath
    c.samples = 1; c.use_denoising = False
    # (EEVEE and Workbench were no faster here: the time is Line Art's, not the engine's, 2026-12-20.)
    exr = os.path.join(tempfile.gettempdir(), 'npr_lines_%d.exr' % os.getpid())
    r.filepath = exr
    try:
        bpy.ops.render.render(write_still=True)
        ch_ = read_exr(exr)
        la = np.clip(ch_['Combined.A'], 0, 1)
        r_, g_ = np.maximum(ch_['Combined.R'], 0), np.maximum(ch_['Combined.G'], 0)
        toon = la * r_ / np.maximum(r_ + g_, 1e-6)          # red strokes = toon, green = bold parts
        tlog('%s: %d line px' % (label, int((la > 0.5).sum())))
        return toon, np.clip(la - toon, 0, 1)
    except Exception as e:
        print('NPR lines pass failed:', e)
        return None
    finally:
        c.samples, c.use_denoising, r.filepath = s0, d0, f0
        for o in meshes:
            o.visible_camera = saved[o.name]
        try:
            os.remove(exr)
        except Exception:
            pass


def main_line_specs():
    specs = []
    toon_col = bpy.data.collections.get('NPR_TOON')
    if toon_col and len(toon_col.objects):
        ink, op = TOON_ID, 1.0                 # coverage only: colour and opacity go on in composite()
        sil = float((job.get('lineFx') or {}).get('silhouette', job.get('silhouetteWeight', 1.0)) or 1.0)
        if abs(sil - 1.0) > 0.01:      # silhouettes heavier than the lines inside the shape
            specs.append((job.get('detailPx', 3) * sil, toon_col, 'NPR_Lines_Detail', True, ink, op, 'split'))
        else:
            specs.append((job.get('detailPx', 3), toon_col, 'NPR_Lines_Detail', True, ink, op))
    for i, col in enumerate(c_ for c_ in bpy.data.collections if c_.name.startswith('NPR_BOLDPART_')):
        specs.append((job.get('boldPx', 4.5), col, 'NPR_Lines_BoldPart_%03d' % i, False, BOLD_ID, 1.0))
    return specs


def render_glass_lines(scene, glass_objs, frame_h):
    """The translucent parts' own lines (their parts are hidden in the main pass)."""
    tlog('glass pass: %d translucent parts' % len(glass_objs))
    for o in glass_objs:
        o.hide_render = False
    return lines_only_pass(scene, frame_h, [(job.get('detailPx', 3), bpy.data.collections['NPR_GLASS'],
                                             'NPR_Lines_Glass', True, TOON_ID, 1.0)], 'Lines of translucent parts')


def render():
    scene = bpy.context.scene
    for ob in [o for o in scene.objects if o.type == 'GREASEPENCIL' or o.name.startswith('NPR_Lines')]:
        bpy.data.objects.remove(ob, do_unlink=True)
    vl = scene.view_layers[0]; vl.use_pass_z = True
    r = scene.render; c = scene.cycles
    r.engine = 'CYCLES'; r.resolution_x, r.resolution_y, r.resolution_percentage = W, H, 100
    r.film_transparent = True
    r.image_settings.media_type = 'MULTI_LAYER_IMAGE'
    r.image_settings.file_format = 'OPEN_EXR_MULTILAYER'
    exr = os.path.join(tempfile.gettempdir(), 'npr_%d.exr' % os.getpid())
    r.filepath = exr
    scene.view_settings.view_transform = 'Standard'; scene.view_settings.look = 'None'
    c.samples = int(job.get('samples', 64)); c.use_denoising = bool(job.get('denoise', True)); c.denoiser = 'OPENIMAGEDENOISE'
    bounces = int(job.get('bounces', 0))               # 0 = pure AO (Arctic); 1 = parts light (and tint) each other
    c.max_bounces = bounces; c.diffuse_bounces = bounces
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
    progress(0.0, 'Setting up camera, light and lines')
    glass = bpy.data.collections.get('NPR_GLASS')
    glass_objs = list(glass.objects) if glass else []
    for o in glass_objs:
        o.hide_render = True                          # main pass: as if the translucent parts weren't there
    frame_h = apply_camera(scene)
    add_ground(scene)
    add_key(scene)
    scene['npr_keydir'] = list(key_dir())                 # the highlight follows the key, camera-relative
    vl_ = scene.view_layers[0]
    if 'npr_spec' not in [x.name for x in vl_.aovs]:      # blends built before the highlight existed
        a_ = vl_.aovs.add(); a_.name = 'npr_spec'; a_.type = 'VALUE'
    # Lines never go through the colour blend (a 20/50/10 mix turned black lines 0.33 grey,
    # 2026-12-18): the main pass is shading only, the lines come from their own pass after it
    progress(0.0, 'Rendering')
    bpy.app.handlers.render_stats.append(_on_render_stats)
    bpy.ops.render.render(write_still=True)
    tlog('rendered')
    main_lines = lines_only_pass(scene, frame_h, main_line_specs(), 'Toon lines')
    if job.get('debugLines') and main_lines is not None:    # test hook: the toon-line layer alone
        o_ = oiio.ImageOutput.create(job['debugLines'])
        o_.open(job['debugLines'], oiio.ImageSpec(W, H, 1, 'uint8'))
        o_.write_image(np.ascontiguousarray(((1 - np.clip(main_lines[0] + main_lines[1], 0, 1)) * 255 + 0.5).astype(np.uint8)[..., None])); o_.close()
    glass_lines = render_glass_lines(scene, glass_objs, frame_h) if glass_objs else None
    progress(1.0, 'Compositing outlines')
    keys = json.loads(scene.get('npr_groups', '[]'))
    drawn = composite(exr, job['out'], keys, glass_lines, main_lines)
    if job.get('keepExr'):
        import shutil; shutil.copy(exr, os.path.splitext(job['out'])[0] + '.exr')
    save_last(exr, keys, main_lines, glass_lines)       # moves the EXR into the cache
    tlog('composited (%d bold outlines)' % drawn)
    print(DONE_MARK + json.dumps({'out': job['out'], 'width': W, 'height': H, 'bold': drawn}))



# ---------------------------------------------------------------- composite-only Update
# The render and line layers depend on the geometry, camera, size, light and line settings; the
# composite settings (shadow blend and colour, highlight, glow, flat mix, strokes, background...)
# don't. The last render's layers are kept beside scene.blend; an Update that only changed
# composite settings redoes the composite from them (~1 s instead of a full render).
LAST_FORMAT = 2       # bump when the cached layers change shape
COMPOSITE_ONLY = {'out', 'mode', 'look', 'lineColor', 'lineOpacity', 'boldColor', 'boldOpacity', 'exposure', 'blendMix', 'shadowTint', 'shadowLocal', 'shadowHueShift',
                  'flatMix', 'fusionImage', 'highlight', 'highlightSize', 'highlightSoft',
                  'highlightOpacity', 'highlightColor', 'glowPx', 'glowStrength', 'assemblyStroke',
                  'assemblyPx', 'assemblyColor', 'assemblyOpacity', 'background', 'psd',
                  'openWhenDone', 'debugLines', 'keepExr'}


def last_dir():
    return os.path.join(os.path.dirname(job['blend']), 'last_render')


def render_key():
    d = {k: v for k, v in job.items() if k not in COMPOSITE_ONLY}
    cam = open(job['camera']).read() if os.path.exists(job['camera']) else ''
    bm = os.path.getmtime(job['blend']) if os.path.exists(job['blend']) else 0
    return hashlib.sha1(json.dumps([LAST_FORMAT, d, cam, bm], sort_keys=True, default=str).encode()).hexdigest()


def save_last(exr, keys, main_lines, glass_lines):
    try:
        d = last_dir(); os.makedirs(d, exist_ok=True)
        os.replace(exr, os.path.join(d, 'render.exr'))
        arrs = {}
        for n, l in (('main', main_lines), ('glass', glass_lines)):
            if l is not None:
                arrs[n + '_toon'] = (l[0] * 255 + 0.5).astype(np.uint8)
                arrs[n + '_bold'] = (l[1] * 255 + 0.5).astype(np.uint8)
        np.savez(os.path.join(d, 'lines.npz'), **arrs)
        with open(os.path.join(d, 'meta.json'), 'w') as f:
            json.dump({'key': render_key(), 'groups': keys}, f)
    except Exception as e:
        print('NPR could not keep the render for composite-only updates:', e)
        try:
            os.remove(exr)
        except Exception:
            pass


def try_recomposite():
    d = last_dir()
    try:
        meta = json.load(open(os.path.join(d, 'meta.json')))
        if meta.get('key') != render_key():
            return False
        progress(0.5, 'Recompositing (render and lines unchanged)')
        z = np.load(os.path.join(d, 'lines.npz'))
        ln = {n: (z[n + '_toon'].astype(np.float32) / 255.0, z[n + '_bold'].astype(np.float32) / 255.0)
              for n in ('main', 'glass') if n + '_toon' in z.files}
        drawn = composite(os.path.join(d, 'render.exr'), job['out'], meta['groups'], ln.get('glass'), ln.get('main'))
        tlog('recomposited (%d bold outlines)' % drawn)
        print(DONE_MARK + json.dumps({'out': job['out'], 'width': W, 'height': H, 'bold': drawn, 'recomposite': True}))
        return True
    except FileNotFoundError:
        return False
    except Exception as e:
        print('NPR recomposite failed, rendering:', e)
        return False


if job['mode'] != 'full' and try_recomposite():
    pass
elif job['mode'] == 'full':
    progress(0.0, 'Building the Blender scene')
    build_scene()
else:
    # Update: the cached scene.blend, unless the checkboxes changed since it was built; then
    # rebuild it from the cached geometry (scene.json + scene.bin), still no export from Fusion
    sd, fh = load_scene_data()
    if bpy.context.scene.get('npr_flags') != fh:
        tlog('flags changed: rebuilding from cached geometry')
        progress(0.0, 'Applying component settings')
        build_scene(sd, fh)
    render()
if job['mode'] == 'full':
    render()
