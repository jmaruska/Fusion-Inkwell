"""What the palette shows of the document: its settings, component tree and whether the last export
still matches the model (Render or Update)."""
import adsk.core, os, time

from . import job, log, model, prefs
from .bridge import app, send


# ------------------------------------------------------------------ is the export current?
# signature.txt in the document's cache is the model's fingerprint at its last export. It's written
# only once Blender has built scene.blend from that export (confirm_export): a cancelled or failed Render
# leaves none, so the next one is a full render rather than an Update of the old geometry.
def _signature_file(cdir, pending=False):
    return os.path.join(cdir, 'signature.pending' if pending else 'signature.txt')


def last_signature(cdir):
    """The exported model's fingerprint, or None without a usable export."""
    path = _signature_file(cdir)
    if not (os.path.exists(path) and os.path.exists(os.path.join(cdir, 'scene.blend'))):
        return None
    with open(path) as f:
        return f.read()


def export_state(des):
    last = last_signature(prefs.cache_dir(app.activeDocument))
    return {'exported': last is not None, 'stale': last is not None and last != model.signature(des)}


def begin_export(cdir):
    """An export starts: until Blender has built the new scene there is no usable one."""
    if os.path.exists(_signature_file(cdir)):
        os.remove(_signature_file(cdir))


def end_export(cdir, des):
    with open(_signature_file(cdir, pending=True), 'w') as f:
        f.write(model.signature(des))


def confirm_export(cdir):
    """Blender has rendered the export: its fingerprint now counts."""
    pending = _signature_file(cdir, pending=True)
    if os.path.exists(pending):
        os.replace(pending, _signature_file(cdir))


# ------------------------------------------------------------------ to the palette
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


def ui_theme():
    T = adsk.core.UserInterfaceThemes
    t = app.preferences.generalPreferences.activeUserInterfaceTheme
    return 'light' if t in (T.LightGrayUserInterfaceTheme, T.ClassicUserInterfaceTheme) else 'dark'


_tree_sig = None                         # last tree signature sent to the palette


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


def push_tree_if_changed(des):
    """Fusion has no visibility-changed event: compare a cheap signature and resend the tree when the
    light bulbs, names or structure changed."""
    global _tree_sig
    sig = model.tree_signature(des)
    if sig != _tree_sig:
        _tree_sig = sig
        send('tree', {'tree': model.tree(des)})
        send_doc_flags(now=True)
