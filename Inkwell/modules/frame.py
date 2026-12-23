"""Render framing: the render is a centered crop of the viewport with the chosen aspect, never
anything beyond the screen edges. The viewport shows the crop with dimmed letterbox / pillarbox
panels (adapted from CameraTools' overlay_utils: screen billboards placed from the upper-left
view corner)."""
import adsk.core, adsk.fusion, sys
from . import log
from .bridge import add, app

GROUP_ID = 'Inkwell_Frame'
ASPECTS = {'16:9': 16 / 9, '3:2': 3 / 2, '4:3': 4 / 3, '1:1': 1.0, '4:5': 4 / 5, '9:16': 9 / 16}
MASK_COLOR = (0, 0, 0, 110)                # the alpha dims; ShowThrough's opacity alone gave solid black
MASK_OPACITY = 1.0


def fit_rect(vw, vh, aspect):
    """Largest centered rectangle of `aspect` (w/h) inside vw x vh: (x, y, w, h)."""
    if not aspect or abs(vw / float(vh) - aspect) < 1e-3:
        return 0.0, 0.0, float(vw), float(vh)
    if vw / float(vh) > aspect:                       # pillarbox: full height
        w = vh * aspect
        return (vw - w) / 2.0, 0.0, w, float(vh)
    h = vw / aspect                                   # letterbox: full width
    return 0.0, (vh - h) / 2.0, float(vw), h


def crop(p):
    """(crop_w, crop_h): the render's share of the viewport's width and height."""
    vp = app.activeViewport
    _, _, w, h = fit_rect(vp.width, vp.height, ASPECTS.get(p['aspect']))
    return w / vp.width, h / vp.height


# ------------------------------------------------------------------ viewport overlay
def _display_scale(vp):
    """Viewport pixels per screen point (2 on Retina). viewToScreen gives points."""
    try:
        cx, cy = vp.width / 2.0, vp.height / 2.0
        a = vp.viewToScreen(adsk.core.Point2D.create(cx, cy))
        b = vp.viewToScreen(adsk.core.Point2D.create(cx + 100.0, cy))
        if a and b and b.x > a.x:
            return 100.0 / (b.x - a.x)
    except Exception:
        pass
    return 2.0 if sys.platform == 'darwin' else 1.0


def _groups():
    des = adsk.fusion.Design.cast(app.activeProduct)
    return des.rootComponent.customGraphicsGroups if des else None


def clear():
    """Remove our panels from every open design (switching documents left them behind), including
    any left by a reload."""
    for i in range(app.documents.count):
        try:
            des = adsk.fusion.Design.cast(app.documents.item(i).products.itemByProductType('DesignProductType'))
            if not des:
                continue
            gs = des.rootComponent.customGraphicsGroups
            for k in range(gs.count - 1, -1, -1):
                g = gs.item(k)
                if g.id == GROUP_ID:
                    g.deleteMe()
        except Exception:
            log.debug('frame overlay clear skipped in one document')


def set_visible(on):
    """Hide the panels for a viewport capture (saveAsImage includes custom graphics)."""
    try:
        gs = _groups()
        for i in range(gs.count if gs is not None else 0):
            g = gs.item(i)
            if g.id == GROUP_ID:
                g.isVisible = on
    except Exception:
        pass


def _panel(group, x, y, w, h, scale):
    """A dimming rectangle in viewport PIXELS (upper-left x, y; size w x h), drawn on top of the
    model. Screen-billboard units, measured on a Retina Mac (display scale 2), 2026-12-20:
      on screen:          offset unit = 1/2 pixel, mesh unit = 1 pixel
      in a viewport capture (drawn at scale 1): offset unit = 1 pixel, mesh unit = 2 pixels
    Both fit offset = px * scale, size = px * scale / 2. (Measuring only the capture gave bars at
    half size on screen.)"""
    x, y = x * scale, y * scale
    w, h = w * scale / 2.0, h * scale / 2.0
    coords = adsk.fusion.CustomGraphicsCoordinates.create([0, 0, 0, w, 0, 0, w, -h, 0, 0, -h, 0])
    mesh = group.addMesh(coords, [0, 1, 2, 0, 2, 3], [0.0, 0.0, 1.0] * 4, [0, 1, 2, 0, 2, 3])
    mesh.isSelectable = False
    mesh.color = adsk.fusion.CustomGraphicsShowThroughColorEffect.create(
        adsk.core.Color.create(*MASK_COLOR), MASK_OPACITY)
    o = adsk.core.Point3D.create(0, 0, 0)
    bb = adsk.fusion.CustomGraphicsBillBoard.create(o)
    bb.billBoardStyle = adsk.fusion.CustomGraphicsBillBoardStyles.ScreenBillBoardStyle
    mesh.billBoarding = bb
    mesh.viewScale = adsk.fusion.CustomGraphicsViewScale.create(1, o)
    mesh.viewPlacement = adsk.fusion.CustomGraphicsViewPlacement.create(
        o, adsk.fusion.ViewCorners.upperLeftViewCorner, adsk.core.Point2D.create(x, y))


def ensure(p):
    """Draw the frame if the active document doesn't have it."""
    global _view_left
    _view_left = None
    gs = _groups()
    if gs is not None and not any(gs.item(i).id == GROUP_ID for i in range(gs.count)):
        draw(p)


def draw(p):
    """Redraw the letterbox / pillarbox for the render's aspect (nothing for 'viewport')."""
    global _view_left
    _view_left = None
    clear()
    a = ASPECTS.get(p['aspect'])
    if not a or not p['showFrame']:
        return
    gs = _groups()
    vp = app.activeViewport
    if gs is None or vp is None:      # an empty collection is falsy (it has __len__): test None
        return
    s = _display_scale(vp)
    vw, vh = float(vp.width), float(vp.height)           # pixels
    x, y, w, h = fit_rect(vw, vh, a)
    if w >= vw - 0.5 and h >= vh - 0.5:
        return
    g = gs.add()
    g.id = GROUP_ID
    if y > 0.5:                                          # letterbox: top and bottom
        _panel(g, 0, 0, vw, y, s)
        _panel(g, 0, y + h, vw, vh - (y + h), s)
    if x > 0.5:                                          # pillarbox: left and right
        _panel(g, 0, 0, x, vh, s)
        _panel(g, x + w, 0, vw - (x + w), vh, s)
    vp.refresh()


# ------------------------------------------------------------------ out of the way of a save
_view_left = None                        # the view when the frame was taken down; None while it's up


def _view_key():
    c = app.activeViewport.camera
    return [round(v, 4) for p in (c.eye, c.target, c.upVector) for v in (p.x, p.y, p.z)] + [round(c.viewExtents, 4)]


def due_back():
    """Taken down for a save, and the view has moved since."""
    return _view_left is not None and _view_key() != _view_left


class _DocLeaving(adsk.core.DocumentEventHandler):
    """A document is about to be saved or closed: take the frame down first. Fusion writes custom
    graphics into the file (whatever the docs say): reopened, the bars sat stuck at the model's origin,
    in no graphics group, so nothing could delete them (2026-12-22). Drawing them again marks the
    document as changed, so they don't come straight back after a save, only once they're needed: the
    view moves (due_back), the cursor enters the palette or another document is activated."""
    def notify(self, args):
        global _view_left
        try:
            clear()
            _view_left = _view_key()
        except Exception:
            log.error('taking the frame down failed')


def start():
    add(app.documentSaving, _DocLeaving())
    add(app.documentClosing, _DocLeaving())


def stop():
    clear()
