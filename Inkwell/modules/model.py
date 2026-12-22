"""Component tree, per-component render flags and model signature.

Flags live in ONE attribute on the root component (keyed by component id), so they work for
referenced (xref) components too and travel with the document.

Flag semantics (per component, applies to that component's own bodies):
  toon  - draw detail lines (off: no lines, but still hides lines behind it)
  ao    - ambient-occlusion shading (off: flat, unlit white/color)
  color - use the body's appearance color (off: white)
  bold  - outline this component's subtree as ONE group, at the bold weight.
          Does not cascade: bold on a parent outlines the group, bold on a child outlines the child.
toon/ao/color cascade from a parent to all its descendants when set from the palette.
"""
import adsk.core, adsk.fusion, json, hashlib

ATTR_GROUP = 'Inkwell'
OLD_ATTR_GROUP = 'NPRender'      # the add-in's name until 2026-12-21: flags saved then are still read
ATTR_FLAGS = 'flags'
FLAG_NAMES = ('toon', 'ao', 'color', 'bold')
CASCADING = ('toon', 'ao', 'color')
DEFAULT = {'toon': True, 'ao': True, 'color': False, 'bold': False}


def active_design():
    return adsk.fusion.Design.cast(adsk.core.Application.get().activeProduct)


def load_flags(des):
    a = (des.rootComponent.attributes.itemByName(ATTR_GROUP, ATTR_FLAGS)
         or des.rootComponent.attributes.itemByName(OLD_ATTR_GROUP, ATTR_FLAGS))
    try:
        return json.loads(a.value) if a else {}
    except Exception:
        return {}


def save_flags(des, flags):
    des.rootComponent.attributes.add(ATTR_GROUP, ATTR_FLAGS, json.dumps(flags, sort_keys=True))


def flags_for(flags, comp_id, parent=None):
    """Effective flags of a component. toon/ao/color the component hasn't set itself come from its
    parent's effective flags (so a component added after a parent was set still follows it);
    bold never inherits."""
    f = dict(DEFAULT)
    if parent:
        for k in CASCADING:
            f[k] = parent[k]
    f.update(flags.get(comp_id, {}))
    return f


def flags_for_occ(flags, root, occ):
    """Effective flags for an occurrence (None = root), walking its assembly context from the root."""
    chain = []
    while occ is not None:
        chain.append(occ.component.id)
        occ = occ.assemblyContext
    f = flags_for(flags, root.id)
    for cid in reversed(chain):
        f = flags_for(flags, cid, f)
    return f


def _occ_by_key(des, key):
    if key == 'root':
        return None
    for occ in des.rootComponent.allOccurrences:
        if occ.fullPathName == key:
            return occ
    return None


def _descendant_component_ids(comp):
    return {o.component.id for o in comp.allOccurrences}


def set_flag(des, key, flag, value):
    """Sets the flag on this component. A cascading flag also clears descendants' own settings for
    it, so they inherit this one now and whatever is added under it later."""
    flags = load_flags(des)
    occ = _occ_by_key(des, key)
    comp = des.rootComponent if occ is None else occ.component
    flags.setdefault(comp.id, {})[flag] = bool(value)
    if flag in CASCADING:
        for cid in _descendant_component_ids(comp):
            if cid != comp.id and cid in flags:
                flags[cid].pop(flag, None)
    for cid in [c for c, e in flags.items() if not e]:
        flags.pop(cid)
    save_flags(des, flags)


def _node(comp, name, key, flags, visible, child_occs, parent=None):
    """child_occs must be assembly-context occurrences (proxies), so fullPathName is the
    full path from the root: that is the key set_flag() and the exporter use."""
    own = flags_for(flags, comp.id, parent)
    children = [_node(o.component, o.name, o.fullPathName, flags, visible and o.isLightBulbOn, o.childOccurrences, own)
                for o in child_occs]
    state = {}
    for fl in FLAG_NAMES:
        v = own[fl]
        if fl in CASCADING and children and any(c['flags'][fl] != v for c in children):
            v = 'mixed'
        state[fl] = v
    return {'key': key, 'compId': comp.id, 'name': name, 'bodies': comp.bRepBodies.count + comp.meshBodies.count,
            'visible': visible, 'flags': state, 'children': children}


def tree(des):
    flags = load_flags(des)
    root = des.rootComponent
    return _node(root, root.name, 'root', flags, True, root.occurrences)


def render_flags(des):
    """What Blender needs to apply the palette's checkboxes to an existing export:
    effective toon/ao/color per owner path ('root' or an occurrence fullPathName) and the
    keys of components that have bold set on themselves (bold doesn't inherit)."""
    flags = load_flags(des)
    root = des.rootComponent
    out = {}

    def add(key, f):
        out[key] = {k: f[k] for k in CASCADING}
        return f

    def walk(occs, parent):
        for i in range(occs.count):
            o = occs.item(i)
            walk(o.childOccurrences, add(o.fullPathName, flags_for(flags, o.component.id, parent)))
    walk(root.occurrences, add('root', flags_for(flags, root.id)))
    bold = (['root'] if flags.get(root.id, {}).get('bold') else []) + \
           [o.fullPathName for o in root.allOccurrences if flags.get(o.component.id, {}).get('bold')]
    return {'flags': out, 'boldKeys': bold}


def tree_signature(des):
    """Very cheap fingerprint of what the palette tree shows (~5 ms for 82 occurrences): structure,
    names, light bulbs and body counts. Polled while the palette is open."""
    h = hashlib.sha1()
    root = des.rootComponent
    h.update(('%s|%d\n' % (root.name, root.bRepBodies.count)).encode())
    occs = root.allOccurrences
    for i in range(occs.count):                          # indexed access is ~2x faster than iterating
        o = occs.item(i)
        h.update(('%s|%d|%d|%d\n' % (o.fullPathName, o.isLightBulbOn, o.bRepBodies.count, o.component.meshBodies.count)).encode())
    return h.hexdigest()


def body_shape(b):
    """Changes whenever the body's geometry does: its revision, or for mesh bodies (no revision) its box.
    Not both: Fusion recomputes a precise box on every read (190 bodies: 1 s; revisions: 1 ms)."""
    try:
        return b.revisionId
    except Exception:
        bb = b.boundingBox
        lo, hi = bb.minPoint, bb.maxPoint
        return '%.4f,%.4f,%.4f,%.4f,%.4f,%.4f' % (lo.x, lo.y, lo.z, hi.x, hi.y, hi.z)


def signature(des):
    """Fingerprint of the exported geometry (structure, visibility, placement, appearances).
    Changes => Update renders the previous geometry. Flags are not part of it: Update applies the
    current checkboxes to the cached geometry."""
    h = hashlib.sha1()

    def add(fmt, *args):
        h.update((fmt % args).encode())

    def add_matrix(m):
        h.update(','.join('%.4f' % v for v in m.asArray()).encode())

    try:
        add('%d/%d', des.timeline.markerPosition, des.timeline.count)
    except Exception:
        pass                                             # direct modelling: no timeline
    root = des.rootComponent
    comps = {root.id: root}
    occs = root.allOccurrences
    for i in range(occs.count):
        occ = occs.item(i)
        comps.setdefault(occ.component.id, occ.component)
        add('%s|%s|%s', occ.fullPathName, occ.isLightBulbOn, occ.appearance.name if occ.appearance else '')
        add_matrix(occ.transform2)
    for comp in comps.values():                          # once per component, however many instances
        try:
            add('%.3f', comp.opacity)                    # translucent parts render differently
        except Exception:
            pass
        for bodies in (comp.bRepBodies, comp.meshBodies):
            for i in range(bodies.count):
                b = bodies.item(i)
                add('%s|%s|%s|%s', b.name, b.isLightBulbOn, b.appearance.name if b.appearance else '', body_shape(b))
        try:
            for i in range(comp.decals.count):
                d = comp.decals.item(i)                  # (imageFilename is a per-session temp path)
                add('%s|%d|%.3f', d.name, d.isLightBulbOn, d.opacity)
                add_matrix(d.transform)
        except Exception:
            pass
    return h.hexdigest()
