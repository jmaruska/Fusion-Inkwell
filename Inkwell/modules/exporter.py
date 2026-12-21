"""Fusion -> Blender export: scene.bin (raw mesh arrays, one object per visible body), scene.json (per-body flags/colors,
bold groups) and camera.json. Bodies are written as short ids (b00001...) because Blender truncates
object names at 63 chars; scene.json maps each id to its namespaced path (Occurrence:1+Child:1:Body)."""
import adsk.core, adsk.fusion, os, json, re, time, hashlib, struct, shutil
from array import array
from . import model, log


def _clean(s):
    return re.sub(r'[^A-Za-z0-9_:+.\-]', '_', s)


def effective_appearance(body, occ):
    """The appearance the viewport shows for a body.

    Fusion quirk (2026-12-15, charger Handle): an assembly-context body proxy with no appearance of
    its own reports its MATERIAL's appearance (appearanceSourceType == Material), ignoring an
    appearance applied to its occurrence, while the viewport shows the occurrence's. So resolve as
    the viewport does: body (or override) > nearest occurrence up the assembly > material."""
    S = adsk.core.AppearanceSourceTypes
    try:
        src = body.appearanceSourceType
    except Exception:
        src = None
    if src in (S.BodyAppearanceSource, S.OverrideAppearanceSource, S.FaceAppearanceSource):
        return body.appearance
    o = occ
    while o is not None:
        try:
            if o.appearance:
                return o.appearance
        except Exception:
            pass
        o = o.assemblyContext
    return body.appearance


def appearance_color(ap):
    if not ap:
        return None, None
    props = ap.appearanceProperties
    for pid in ('opaque_albedo', 'generic_diffuse', 'metal_f0', 'layered_diffuse', 'transparent_color'):
        p = adsk.core.ColorProperty.cast(props.itemById(pid))
        if p and p.value:
            c = p.value
            return ap.name, [c.red / 255.0, c.green / 255.0, c.blue / 255.0]
    for i in range(props.count):
        p = adsk.core.ColorProperty.cast(props.item(i))
        if p and p.value:
            c = p.value
            return ap.name, [c.red / 255.0, c.green / 255.0, c.blue / 255.0]
    return ap.name, None


TEX_COLOR_PROPS = ('opaque_albedo', 'generic_diffuse', 'layered_diffuse', 'metal_f0', 'transparent_color')


def appearance_texture(ap):
    """The image on an appearance's colour, if it has one: file and tiling. Only bitmap textures
    (procedural wood/checker/noise and bump/roughness maps don't fit the flat AO look).
    Fusion stores real-world sizes in inches; these are returned in cm."""
    if not ap:
        return None
    props = ap.appearanceProperties
    for pid in TEX_COLOR_PROPS:
        cp = adsk.core.ColorProperty.cast(props.itemById(pid))
        if not (cp and cp.hasConnectedTexture):
            continue
        t = cp.connectedTexture
        if t.textureType != adsk.core.TextureTypes.ImageTexture:
            return None
        tp = t.properties

        def val(i, d=None):
            p = tp.itemById(i)
            try:
                return p.value if p else d
            except Exception:
                return d
        fn = val('unifiedbitmap_Bitmap')
        if not fn or not os.path.exists(fn):
            return None
        IN = 2.54
        return {'file': fn,
                'size': [val('texture_RealWorldScaleX', 1.0) * IN, val('texture_RealWorldScaleY', 1.0) * IN],
                'offset': [val('texture_RealWorldOffsetX', 0.0) * IN, val('texture_RealWorldOffsetY', 0.0) * IN],
                'uvOffset': [val('texture_UOffset', 0.0), val('texture_VOffset', 0.0)],
                'uvScale': [val('texture_UScale', 1.0), val('texture_VScale', 1.0)],
                'angle': val('texture_WAngle', 0.0),
                'repeat': [bool(val('texture_URepeat', True)), bool(val('texture_VRepeat', True))]}
    return None


def mesh_body_triangles(mb):
    """A mesh body's own faces as triangles: MeshBody.mesh is a PolygonMesh (triangles, quads and
    n-gons, AttributeError on nodeIndices); quads split, n-gons fanned. Falls back to the display mesh."""
    try:
        m = mb.mesh
        idx = list(m.triangleNodeIndices)
        q = m.quadNodeIndices
        for k in range(0, len(q), 4):
            a, b, c, d = q[k:k + 4]
            idx += [a, b, c, a, c, d]
        p, counts = m.polygonNodeIndices, m.nodeCountPerPolygon
        k = 0
        for cnt in counts:
            poly = p[k:k + cnt]; k += cnt
            for j in range(1, cnt - 1):
                idx += [poly[0], poly[j], poly[j + 1]]
        if idx:
            return m.nodeCoordinatesAsDouble, idx
    except Exception:
        log.debug('polygon mesh of %s unreadable, using its display mesh' % mb.name)
    dm = mb.displayMesh
    return dm.nodeCoordinatesAsDouble, dm.nodeIndices


def body_opacity(body):
    """Opacity the viewport shows for a body: its own, its component's (Component.opacity, where Fusion's
    Opacity Control lives) and its parents' combined, which an assembly-context body reports as
    visibleOpacity (the native body raises InternalValidationError). 1.0 when unknown."""
    for a in ('visibleOpacity', 'opacity'):
        try:
            return float(getattr(body, a))
        except Exception:
            pass
    return 1.0


def appearance_emission(ap):
    """Flat 'graphic' colour of an emissive appearance (sRGB 0-1), or None. Only the opaque appearance
    type (paints, plastics) carries emission: opaque_emission on/off, opaque_luminance (brightness,
    ignored: the look is graphic, not photometric) and opaque_luminance_modifier (emission colour,
    white by default). The flat colour is the appearance colour x the emission colour."""
    if not ap:
        return None
    props = ap.appearanceProperties
    try:
        on = adsk.core.BooleanProperty.cast(props.itemById('opaque_emission'))
        if not (on and on.value):
            return None
        mod = adsk.core.ColorProperty.cast(props.itemById('opaque_luminance_modifier'))
        m = [mod.value.red / 255.0, mod.value.green / 255.0, mod.value.blue / 255.0] if mod and mod.value else [1, 1, 1]
        _, rgb = appearance_color(ap)
        rgb = rgb or [1, 1, 1]
        return [rgb[i] * m[i] for i in range(3)]
    except Exception:
        return None


MAX_NORMAL_DEV = 20.0   # degrees (the API takes degrees: 0.35 'radians' gave 27x the triangles)


def thin_body_tolerances(items):
    """Thin shells (a vinyl skin 0.05 mm thick) are thinner than Fusion's 'High' mesh tolerance
    (~0.09 mm on a 30 cm part), so their inner and outer skins can cross. Returns
    {path: surfaceTolerance (cm)} for those bodies only.
    Speed (167-body production drone, 2026-12-15): low-accuracy physical properties take 5 s where
    body.volume / body.area took 53 s; refining neighbours too pulled 158 bodies into fine meshing."""
    HQ = adsk.fusion.TriangleMeshQualityOptions.HighQualityTriangleMesh
    LOW = adsk.fusion.CalculationAccuracy.LowCalculationAccuracy
    out = {}
    for path, b, comp, owner, occ in items:
        try:
            if b.isSolid:
                pp = b.getPhysicalProperties(LOW)
                thick = pp.volume / (pp.area / 2) if pp.area > 0 else 0.0
            else:
                thick = 0.0                                     # open surface body
            if thick > 0.04:                                    # > 0.4 mm: always above the HQ tolerance
                continue
            mc = b.meshManager.createMeshCalculator(); mc.setQuality(HQ)
            hq = mc.surfaceTolerance
            if thick < 4 * hq:
                out[path] = max(0.0005, min(hq, (thick / 4) if thick > 0 else hq / 4))
        except Exception:
            log.error('thin-body check failed for %s' % path)
    if out:
        log.info('fine mesh for %d thin bodies' % len(out))
    return out


def write_camera(path):
    app = adsk.core.Application.get()
    vp = app.activeViewport
    cam = vp.camera
    ortho = None
    if cam.cameraType == adsk.core.CameraTypes.OrthographicCameraType:  # == 0
        ok, ew, eh = cam.getExtents()
        if ok:
            ortho = [ew, eh]
    data = {'eye': [cam.eye.x, cam.eye.y, cam.eye.z],
            'target': [cam.target.x, cam.target.y, cam.target.z],
            'up': [cam.upVector.x, cam.upVector.y, cam.upVector.z],
            'perspectiveAngle': cam.perspectiveAngle,   # vertical FOV (measured)
            'cameraType': int(cam.cameraType),          # 0 ortho, 1 persp, 2 persp w/ ortho faces
            'viewExtents': cam.viewExtents,             # ortho: frame height (measured)
            'orthoExtents': ortho,
            'viewport': [vp.width, vp.height]}
    with open(path, 'w') as f:
        json.dump(data, f, indent=2)
    return data


class MeshCache:
    """Native (component-space) body meshes on disk, so unchanged bodies are never re-meshed.
    Meshing is Fusion's cost, not ours: a 23,687-face imported body takes ~29 s every time
    (production drone, 2026-12-15). Keyed by the native body, its face count, its component-space
    box and the tolerance; placement comes from the occurrence transform, so moving parts, posing
    joints or adding instances reuses the mesh. Also remembers whether a body has face-level
    appearances (reading every face is as slow as meshing)."""

    def __init__(self, root):
        self.dir = os.path.join(root, 'meshcache')
        os.makedirs(self.dir, exist_ok=True)
        self.index_path = os.path.join(self.dir, 'index.json')
        try:
            self.index = json.load(open(self.index_path))
        except Exception:
            self.index = {}
        self.hits = self.misses = 0

    @staticmethod
    def key(nb, tol):
        bb = nb.boundingBox
        raw = '%s|%d|%.5f,%.5f,%.5f,%.5f,%.5f,%.5f|%s|nd%g' % (nb.entityToken, nb.faces.count, bb.minPoint.x, bb.minPoint.y,
                                                              bb.minPoint.z, bb.maxPoint.x, bb.maxPoint.y, bb.maxPoint.z, tol,
                                                              MAX_NORMAL_DEV)      # a mesh-setting change re-meshes
        return hashlib.sha1(raw.encode()).hexdigest()

    def get(self, key):
        p = os.path.join(self.dir, key + '.bin')
        try:
            with open(p, 'rb') as fh:
                nv, nt = struct.unpack('<ii', fh.read(8))
                co = array('f'); co.fromfile(fh, nv * 3)
                idx = array('i'); idx.fromfile(fh, nt * 3)
            self.hits += 1
            return co, idx
        except Exception:
            return None

    def put(self, key, co, idx):
        self.misses += 1
        co, idx = array('f', co), array('i', idx)
        with open(os.path.join(self.dir, key + '.bin'), 'wb') as fh:
            fh.write(struct.pack('<ii', len(co) // 3, len(idx) // 3))
            co.tofile(fh); idx.tofile(fh)
        return co, idx

    def save(self):
        try:
            json.dump(self.index, open(self.index_path, 'w'))
        except Exception:
            log.error('saving mesh cache index failed')


def export_scene(des, workdir, progress=None):
    """progress(frac, label), optional: called per body (the caller throttles and repaints)."""
    progress = progress or (lambda f, l: None)
    os.makedirs(workdir, exist_ok=True)
    flags = model.load_flags(des)
    root = des.rootComponent

    # (path, body, component, owning-occurrence-path or 'root')
    items = [(_clean(root.name + ':' + b.name), b, root, 'root', None) for b in root.bRepBodies]
    for occ in root.allOccurrences:
        for b in occ.bRepBodies:
            items.append((_clean(occ.fullPathName + ':' + b.name), b, occ.component, occ.fullPathName, occ))

    # Geometry goes to one raw binary file (float32 xyz, int32 triangle indices per part); scene.json
    # holds the byte offsets. Formatting millions of OBJ text lines in Python dominated the export
    # (610 MB of text for a 4.4 M-vertex drone, 2026-12-15); Blender reads these arrays in bulk.
    binf = open(os.path.join(workdir, 'scene.bin'), 'wb')
    T = {'mesh': 0.0, 'write': 0.0, 'scan': 0.0}
    t_all = time.time()
    mats, bodies, off, n, face_split = {}, {}, 0, 0, 0
    path_to_ids = {}
    HQ = adsk.fusion.TriangleMeshQualityOptions.HighQualityTriangleMesh
    S = adsk.core.AppearanceSourceTypes
    FACE_SRC = (S.FaceAppearanceSource, S.OverrideAppearanceSource)

    def tessellate(ent, display_ok=False, tol=None):
        t0 = time.time()
        try:
            return _tessellate(ent, display_ok, tol)
        finally:
            T['mesh'] += time.time() - t0

    def _tessellate(ent, display_ok=False, tol=None):
        # faces: Fusion's cached display mesh is instant and in assembly space (computing one per face
        # costs ~10 ms each, measured 2026-12-15); fall back to computing it
        if display_ok and tol is None:
            try:
                dm = ent.meshManager.displayMeshes.bestMesh
                if dm and dm.nodeCount:
                    return dm.nodeCoordinatesAsDouble, dm.nodeIndices
            except Exception:
                pass
        mc = ent.meshManager.createMeshCalculator()
        mc.setQuality(HQ)
        # Curved faces at most MAX_NORMAL_DEV degrees between facets: High quality meshes a small
        # fillet in ~2 steps that meet at ~135 deg, right on Line Art's crease threshold, so fillets
        # drew dashed crease lines (PoleArm pad ring, 2026-12-20). ~2x triangles on filleted parts.
        mc.maxNormalDeviation = MAX_NORMAL_DEV
        if tol is not None and tol < mc.surfaceTolerance:
            mc.surfaceTolerance = tol
        m = mc.calculate()
        return m.nodeCoordinatesAsDouble, m.nodeIndices

    textures = {}
    emissive = {}

    def mat_name(ap):
        apname, rgb = appearance_color(ap)
        mname = 'm_' + _clean(apname or 'default')
        mats[mname] = rgb or [0.8, 0.8, 0.8]
        if mname not in emissive:
            emissive[mname] = appearance_emission(ap)
        if mname not in textures:
            tex = None
            try:
                tex = appearance_texture(ap)
                if tex:                                  # copy: the library path can change between sessions
                    tdir = os.path.join(workdir, 'textures'); os.makedirs(tdir, exist_ok=True)
                    dst = os.path.join(tdir, hashlib.sha1(open(tex['file'], 'rb').read()).hexdigest() +
                                       os.path.splitext(tex['file'])[1].lower())
                    if not os.path.exists(dst):
                        shutil.copyfile(tex['file'], dst)
                    tex['file'] = dst
            except Exception:
                log.error('texture of %s skipped' % apname); tex = None
            textures[mname] = tex
        return mname

    cache = MeshCache(workdir)
    t0 = time.time()
    progress(0.0, 'Measuring thin parts')
    fine_tol = thin_body_tolerances([it for it in items if it[1].isVisible])
    T['thin'] = time.time() - t0

    n_items = len(items)
    for k_item, (path, b, comp, owner, occ) in enumerate(items):
        if not b.isVisible:
            continue
        progress(k_item / max(n_items, 1), 'Meshing %d of %d: %s' % (k_item + 1, n_items, path.split('+')[-1]))
        tol = fine_tol.get(path)
        body_ap = effective_appearance(b, occ)
        # faces with their own appearance (a painted ring, a decal-like stripe) split the body by appearance
        groups, matrix = {}, None
        nb = b.nativeObject or b                                 # component-space body (same for every instance)
        key = MeshCache.key(nb, tol)
        entry = cache.index.setdefault(key, {})
        t0 = time.time()
        split = False
        fl = model.flags_for_occ(flags, root, occ)
        if True:                                                 # split even when color is off: Update may turn it on
            if 'split' not in entry:
                try:
                    fs = nb.faces                                # indexed access: ~2x faster than iterating
                    entry['split'] = any(fs.item(i).appearanceSourceType in FACE_SRC for i in range(fs.count))
                except Exception:
                    entry['split'] = False
            split = entry['split']
        T['scan'] += time.time() - t0
        if split:
            face_split += 1
            for f in b.faces:                                    # rare: per-face, in assembly space
                ap = f.appearance if f.appearanceSourceType in FACE_SRC else body_ap
                groups.setdefault(mat_name(ap), []).append(tessellate(f, display_ok=True, tol=tol))
        else:
            hit = cache.get(key)
            if hit is None:
                hit = cache.put(key, *tessellate(nb, tol=tol))
            groups[mat_name(body_ap)] = [hit]
            if occ is not None:
                matrix = list(occ.transform2.asArray())          # row-major, full world placement
        if not any(idx for parts in groups.values() for _, idx in parts):
            continue
        n += 1
        bid = 'b%05d' % n
        apname, rgb = appearance_color(body_ap)
        f = fl
        texmap = None
        if any(textures.get(mn) for mn in groups):
            try:
                pm = adsk.core.ProjectedTextureMapControl.cast(nb.textureMapControl)
                if pm:
                    tm = pm.transform.copy()                     # component space
                    # Fusion tiles from the corner of the body's box in map space, not the map centre
                    inv = pm.transform.copy(); inv.invert()
                    bb = nb.boundingBox
                    lo = [1e30] * 3
                    for cx in (bb.minPoint.x, bb.maxPoint.x):
                        for cy in (bb.minPoint.y, bb.maxPoint.y):
                            for cz in (bb.minPoint.z, bb.maxPoint.z):
                                p = adsk.core.Point3D.create(cx, cy, cz); p.transformBy(inv)
                                lo = [min(lo[0], p.x), min(lo[1], p.y), min(lo[2], p.z)]
                    if matrix is None and occ is not None:       # face-split meshes are in assembly space
                        tm.transformBy(occ.transform2)
                    texmap = {'type': pm.projectedTextureMapType, 'matrix': list(tm.asArray()), 'origin': lo}
            except Exception:
                log.error('texture map of %s skipped' % path)
        bodies[bid] = {'path': path, 'owner': owner, 'appearance': apname, 'rgb': rgb, 'texmap': texmap,
                       'opacity': body_opacity(b),
                       'toon': f['toon'], 'ao': f['ao'], 'color': f['color'], 'materials': sorted(groups),
                       'matrix': matrix}
        path_to_ids.setdefault(owner, []).append(bid)
        t0 = time.time()
        parts_meta = []
        for mname, parts in groups.items():
            for co, idx in parts:
                if not idx:
                    continue
                v_off = binf.tell(); array('f', co).tofile(binf)
                i_off = binf.tell(); array('i', idx).tofile(binf)
                parts_meta.append({'mat': mname, 'v': [v_off, len(co) // 3], 'i': [i_off, len(idx) // 3]})
                off += len(co) // 3
        bodies[bid]['parts'] = parts_meta
        T['write'] += time.time() - t0

    # mesh bodies (STL/OBJ imports, scans, mannequins): Fusion's own triangles, component space,
    # placed like their occurrence. Cheap to read, so not cached. 'mesh' lets Blender shade them
    # smooth or faceted (Smooth meshes toggle) instead of the usual weld + angle split.
    progress(1.0, 'Mesh bodies')
    for occ, comp in [(None, root)] + [(o, o.component) for o in root.allOccurrences]:
        try:
            mbs = comp.meshBodies
            nmb = mbs.count
        except Exception:
            continue
        for mi in range(nmb):
            mb = mbs.item(mi)
            try:
                mp = mb.createForAssemblyContext(occ) if occ else mb
                if not mp.isVisible:
                    continue
                co, idx = mesh_body_triangles(mb)
                if not idx:
                    continue
                owner = occ.fullPathName if occ else 'root'
                path = _clean((occ.fullPathName if occ else root.name) + ':' + mb.name)
                ap = effective_appearance(mp, occ)
                mname = mat_name(ap)
                apname, rgb = appearance_color(ap)
                fl = model.flags_for_occ(flags, root, occ)
                n += 1
                bid = 'b%05d' % n
                v_off = binf.tell(); array('f', co).tofile(binf)
                i_off = binf.tell(); array('i', idx).tofile(binf)
                off += len(co) // 3
                bodies[bid] = {'path': path, 'owner': owner, 'appearance': apname, 'rgb': rgb, 'texmap': None,
                               'opacity': body_opacity(mp),
                               'toon': fl['toon'], 'ao': fl['ao'], 'color': fl['color'], 'materials': [mname],
                               'matrix': list(occ.transform2.asArray()) if occ is not None else None, 'mesh': True,
                               'parts': [{'mat': mname, 'v': [v_off, len(co) // 3], 'i': [i_off, len(idx) // 3]}]}
                path_to_ids.setdefault(owner, []).append(bid)
            except Exception:
                log.error('mesh body %s skipped' % mb.name)

    # bold groups: every bold node outlines all visible bodies in its subtree as one group
    bold = []
    nodes = [('root', root)] + [(o.fullPathName, o.component) for o in root.allOccurrences]
    for key, comp in nodes:
        if not flags.get(comp.id, {}).get('bold', False):
            continue
        prefix = None if key == 'root' else key
        members = [bid for owner, ids in path_to_ids.items()
                   if prefix is None or owner == prefix or owner.startswith(prefix + '+')
                   for bid in ids]
        if members:
            bold.append({'key': key, 'members': members})

    # decals: the faces each decal covers (as an overlay mesh), its image and placement.
    # Fusion keeps the image in a temp file; it's copied into the cache so Update can reuse it.
    progress(1.0, 'Decals')
    decals = []
    by_path = {b['path']: bid for bid, b in bodies.items()}
    ddir = os.path.join(workdir, 'decals')
    for occ, comp in [(None, root)] + [(o, o.component) for o in root.allOccurrences]:
        try:
            nd = comp.decals.count
        except Exception:
            continue
        for di in range(nd):
            dn = comp.decals.item(di)
            try:
                dp = dn.createForAssemblyContext(occ) if occ else dn
                if not dp.isVisible:
                    continue
                faces = [f for f in dp.faces if f.body.isVisible]
                if not faces:
                    continue
                host = by_path.get(_clean((occ.fullPathName if occ else root.name) + ':' + faces[0].body.name))
                if not host:
                    continue
                os.makedirs(ddir, exist_ok=True)
                img = None
                src = dn.imageFilename
                if src and os.path.exists(src):
                    img = os.path.join(ddir, hashlib.sha1(open(src, 'rb').read()).hexdigest() + os.path.splitext(src)[1].lower())
                    if not os.path.exists(img):
                        shutil.copyfile(src, img)
                else:
                    img = os.path.join(ddir, hashlib.sha1(dn.entityToken.encode()).hexdigest() + '.png')
                    dn.saveImage(img)
                tm = dn.transform.copy()                     # component space; placed like its occurrence
                if occ is not None:
                    tm.transformBy(occ.transform2)
                parts = []
                for f in faces:
                    co, idx = tessellate(f, display_ok=True)
                    if not idx:
                        continue
                    v_off = binf.tell(); array('f', co).tofile(binf)
                    i_off = binf.tell(); array('i', idx).tofile(binf)
                    parts.append({'v': [v_off, len(co) // 3], 'i': [i_off, len(idx) // 3]})
                if parts:
                    decals.append({'name': dn.name, 'host': host, 'image': img, 'opacity': dn.opacity,
                                   'matrix': list(tm.asArray()), 'parts': parts})
            except Exception:
                log.error('decal %s skipped' % dn.name)

    binf.close()
    cache.save()
    with open(os.path.join(workdir, 'scene.json'), 'w') as fh:
        json.dump({'bodies': bodies, 'bold': bold, 'materials': mats, 'decals': decals,
                   'textures': {k: v for k, v in textures.items() if v},
                   'emissive': {k: v for k, v in emissive.items() if v}}, fh, indent=1)
    T['total'] = time.time() - t_all
    return {'bodies': n, 'verts': off, 'bold_groups': len(bold), 'face_split_bodies': face_split,
            'fine_bodies': len(fine_tol), 'cache_hits': cache.hits, 'cache_misses': cache.misses,
            'secs': {k: round(v, 2) for k, v in T.items()}}
