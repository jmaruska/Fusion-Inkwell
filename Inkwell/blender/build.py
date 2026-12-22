"""The Blender scene: bodies, materials and decals from the export (build_scene), then the camera,
ground and key light of each render."""
import hashlib, json, math, os, time
import bmesh, bpy
import numpy as np
from mathutils import Matrix, Vector

from context import ALBEDO, SKY, H, W, job, lin, tlog, view

WHITE = (1.0, 1.0, 1.0)
BUILD_FORMAT = 2         # bump when build_scene() changes: older scene.blends are rebuilt
WELD = 5e-4              # cm
KEY_SOFTNESS = 40.0      # degrees


# ---------------------------------------------------------------- materials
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


# ---------------------------------------------------------------- meshes
def mesh_from_parts(name, data, parts):
    """One mesh from scene.bin (float32 xyz + int32 triangles per part). Returns (mesh, the
    appearance names of its material slots, in slot order)."""
    slots, V, F, M, base = [], [], [], [], 0
    for p in parts:
        mat = p.get('mat')
        if mat not in slots:
            slots.append(mat)
        V.append(np.frombuffer(data, np.float32, p['v'][1] * 3, p['v'][0]))
        F.append(np.frombuffer(data, np.int32, p['i'][1] * 3, p['i'][0]) + base)
        M.append(np.full(p['i'][1], slots.index(mat), np.int32))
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
        pass                                      # read-only in newer Blender: sizes follow loop_start
    me.polygons.foreach_set('material_index', np.concatenate(M))
    me.update(calc_edges=True)
    return me, slots


def build_decals(scene, scene_data, ngroups, data):
    """Each decal becomes an overlay copy of the faces it covers, lifted a hair off the surface,
    UV-mapped from the decal's placement (the image spans -0.5..0.5 of its local x/y). Not in any
    Line Art set and casts no shadow, so lines and AO come from the body underneath."""
    decals = scene_data.get('decals') or []
    if not decals:
        return 0
    bodies = scene_data['bodies']
    lo = np.min([o.bound_box[0][:] for o in scene.objects if o.type == 'MESH'] or [[0, 0, 0]], axis=0)
    hi = np.max([o.bound_box[6][:] for o in scene.objects if o.type == 'MESH'] or [[1, 1, 1]], axis=0)
    lift = max(0.002, float(np.linalg.norm(hi - lo)) * 2e-5)      # cm: clear of z-fighting, invisible
    n = 0
    for k, d in enumerate(decals):
        b = bodies.get(d['host']); host = bpy.data.objects.get(d['host'])
        if not b or not host or not b.get('color') or not os.path.exists(d.get('image', '')):
            continue                                       # color off: the body shows plain, like any part
        me = mesh_from_parts('NPR_Decal_%03d' % k, data, d['parts'])[0]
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


# ---------------------------------------------------------------- scene data and flags
def load_scene_data():
    """scene.json with the palette's current checkboxes on it, and a hash of everything the built
    scene depends on besides the geometry: when it differs from the .blend's, rebuild."""
    data = json.load(open(job['scene']))
    bodies = data['bodies']
    emissive = data.get('emissive') or {}
    for b in bodies.values():
        # flags exported with the body stay for owners the job doesn't know (renamed since the export)
        b.update(job['flags'].get(b['owner'], {}))
        # emissives: with colour on, and always under Fusion shading (it darkens them with its AO)
        b['emitShow'] = (any(m in emissive for m in b.get('materials', []))
                         and bool(b['color'] or job.get('fusionImage')))
    data['bold'] = []
    for key in job['boldKeys']:
        members = [bid for bid, b in bodies.items()
                   if key == 'root' or b['owner'] == key or b['owner'].startswith(key + '+')]
        if members:
            data['bold'].append({'key': key, 'members': members})
    state = {bid: [b['toon'], b['ao'], b['color'], b['emitShow']] for bid, b in sorted(bodies.items())}
    smooth = bool(job.get('smoothMeshes', True)) if any(b.get('mesh') for b in bodies.values()) else None
    return data, hashlib.sha1(json.dumps([BUILD_FORMAT, state, data['bold'], smooth], sort_keys=True).encode()).hexdigest()


def _collection(scene, name):
    col = bpy.data.collections.get(name)
    if col is None:
        col = bpy.data.collections.new(name); scene.collection.children.link(col)
    return col


def _shade_smooth(me, is_mesh):
    """Weld the per-face meshes (so tangent seams aren't open edges) and set the shading. B-rep
    bodies: smooth, split at 30 deg. Mesh bodies: the Smooth meshes toggle, all smooth (normals
    averaged across the facets) or flat facets. Returns the number of vertices merged."""
    if 'custom_normal' in me.attributes:
        me.attributes.remove(me.attributes['custom_normal'])
    bm = bmesh.new(); bm.from_mesh(me); n0 = len(bm.verts)
    bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=WELD)
    merged = n0 - len(bm.verts)
    smooth = bool(job.get('smoothMeshes', True)) if is_mesh else True
    for f in bm.faces:
        f.smooth = smooth
    bm.to_mesh(me); bm.free()
    if smooth and not is_mesh:
        try:
            me.set_sharp_from_angle(angle=math.radians(30))
        except Exception:
            pass
    return merged


class Materials:
    """Our materials for the export's appearances, shared between bodies that look the same."""

    def __init__(self, data, ngroups):
        self.colors, self.textures = data.get('materials', {}), data.get('textures', {})
        self.emissive = data.get('emissive', {})
        self.ngroups, self.made = ngroups, {}

    def _shared(self, key, make):
        if key not in self.made:
            self.made[key] = make('%s_%d' % ('npr_emit' if key[0] == 'emit' else 'npr', len(self.made)))
        return self.made[key]

    def get(self, body_id, b, slot, appearance):
        emit = self.emissive.get(appearance)
        if emit and b['emitShow']:
            return self._shared(('emit',) + tuple(round(c, 4) for c in emit),
                                lambda name: make_emissive_material(name, lin(emit), self.ngroups))
        rgb = self.colors.get(appearance, b['rgb'])
        tex = self.textures.get(appearance)
        if tex and b['color'] and b.get('texmap') and os.path.exists(tex['file']):
            return make_texture_material('npr_tex_%s_%s' % (body_id, slot), lin(rgb), b['ao'], self.ngroups,
                                         tex, b['texmap'])
        albedo = lin(rgb) if (b['color'] and rgb) else WHITE
        return self._shared((tuple(round(c, 4) for c in albedo), b['ao']),
                            lambda name: make_material(name, (ALBEDO,) * 3, b['ao'], self.ngroups, albedo=albedo))


def build_scene(data, flags_hash):
    """The whole scene from the export, saved as scene.blend for the next Update."""
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    bodies = data['bodies']
    leaf, groups = [], []          # leaf: one part -> Line Art contour; group: subassembly -> 2D outline
    for grp in data['bold']:
        owners = {bodies[b]['owner'] for b in grp['members']}
        (leaf if owners == {grp['key']} else groups).append(grp)
    member = {}
    for g, grp in enumerate(groups):
        for bid in grp['members']:
            member.setdefault(bid, set()).add(g)
    aovs = [('npr_obj', 'VALUE'), ('npr_albedo', 'COLOR'), ('npr_spec', 'VALUE')]
    if data.get('emissive'):
        aovs += [('npr_emit', 'VALUE'), ('npr_emitc', 'COLOR')]
    for name, kind in aovs + [('npr_g%d' % g, 'VALUE') for g in range(len(groups))]:
        a = scene.view_layers[0].aovs.add(); a.name = name; a.type = kind
    scene['npr_groups'] = json.dumps([g['key'] for g in groups])
    scene['npr_flags'] = flags_hash

    t0 = time.time()
    with open(job['bin'], 'rb') as fh:
        raw = fh.read()
    toon_col = _collection(scene, 'NPR_TOON')
    materials, merged, nverts = Materials(data, len(groups)), 0, 0
    for bid, b in bodies.items():
        if not b.get('parts'):
            continue
        me, slots = mesh_from_parts(bid, raw, b['parts'])
        nverts += len(me.vertices)
        ob = bpy.data.objects.new(bid, me)
        if b.get('matrix'):                       # cached component-space mesh: place it like the occurrence
            m = b['matrix']
            ob.matrix_world = Matrix((m[0:4], m[4:8], m[8:12], m[12:16]))
        scene.collection.objects.link(ob)
        for i, appearance in enumerate(slots):    # face-level appearances give a body several slots
            me.materials.append(materials.get(bid, b, i, appearance))
        merged += _shade_smooth(me, bool(b.get('mesh')))
        for g in range(len(groups)):
            ob['npr_g%d' % g] = 1.0 if g in member.get(bid, ()) else 0.0
        if b.get('opacity', 1.0) < 0.99:
            # translucent (Fusion component opacity): left out of the main pass so the parts behind
            # get their lines and AO; its own lines come from a second pass (lines.glass_lines)
            _collection(scene, 'NPR_GLASS').objects.link(ob)
        elif b['toon']:
            toon_col.objects.link(ob)   # detail lines only from here; everything still occludes
    for i, grp in enumerate(leaf):
        col = _collection(scene, 'NPR_BOLDPART_%03d' % i)
        for bid in grp['members']:
            ob = bpy.data.objects.get(bid)
            if ob:
                col.objects.link(ob)
    nd = build_decals(scene, data, len(groups), raw)

    world = bpy.data.worlds.new('NPR_Sky'); scene.world = world
    bg = world.node_tree.nodes['Background']
    bg.inputs['Color'].default_value = (1, 1, 1, 1); bg.inputs['Strength'].default_value = SKY
    co = bpy.data.objects.new('NPR_Cam', bpy.data.cameras.new('NPR_Cam'))
    scene.collection.objects.link(co); scene.camera = co
    tlog('build: %d bodies, %d verts (%d welded), %d materials, %d decals, %d bold parts, %d bold groups in %.1fs' % (
        len(bodies), nverts, merged, len(materials.made), nd, len(leaf), len(groups), time.time() - t0))
    bpy.ops.wm.save_as_mainfile(filepath=job['blend'], compress=False)


# ---------------------------------------------------------------- per render
def apply_camera(scene):
    """Match Fusion's camera, cropped to the frame. Returns the frame's height in the scene (cm, at
    the target distance)."""
    c = view()
    co = scene.camera; cd = co.data
    eye, target, f, r, u = c['eye'], c['target'], c['f'], c['r'], c['u']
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
    occlusion that falls on it (ground AO), in alpha when the film is transparent."""
    old_g = bpy.data.objects.get('NPR_Ground')
    if old_g:
        bpy.data.objects.remove(old_g, do_unlink=True)
    if not job.get('ground'):
        return
    ax, sgn = view()['up_axis'], view()['up_sign']
    meshes = [o for o in scene.objects if o.type == 'MESH' and not o.name.startswith('NPR_')]
    pts = [o.matrix_world @ Vector(c) for o in meshes for c in o.bound_box]
    if not pts:
        return
    if job.get('groundHeight') is not None:                          # set by the user (cm, along up)
        floor = float(job['groundHeight'])
    else:
        floor = auto_ground(meshes, ax, sgn)
    base = (floor - 0.002) * sgn                                     # a hair below the floor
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
    c = view()
    world_up = Vector([0, 0, 0]); world_up[c['up_axis']] = c['up_sign']
    return (world_up * 1.0 - c['r'] * 0.45 - c['f'] * 0.35).normalized()


def add_key(scene):
    """Soft key light, sized relative to the sky (key = 0.3 means 30% of the sky's light on an
    up-facing surface). The highlight follows its direction whether or not the light is on."""
    scene['npr_keydir'] = list(key_dir())
    old_k = bpy.data.objects.get('NPR_Key')
    if old_k:
        bpy.data.objects.remove(old_k, do_unlink=True)
    k = float(job.get('key', 0.0))
    if k <= 0:
        return
    ld = bpy.data.lights.new('NPR_Key', 'SUN')
    ld.energy = k * math.pi * SKY            # sky of radiance SKY gives pi*SKY on an up-facing surface
    ld.angle = math.radians(KEY_SOFTNESS)
    lo = bpy.data.objects.new('NPR_Key', ld)
    lo.rotation_euler = (-key_dir()).to_track_quat('-Z', 'Y').to_euler()
    scene.collection.objects.link(lo)
