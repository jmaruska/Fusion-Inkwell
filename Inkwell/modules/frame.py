"""Render framing: the render is a centred crop of the viewport with the chosen aspect, never
anything beyond the screen edges. The viewport shows the crop with dimmed letterbox / pillarbox
panels (adapted from CameraTools' overlay_utils: screen billboards placed from the upper-left
view corner, in screen points)."""
import adsk.core, adsk.fusion, sys
from . import log

app = adsk.core.Application.get()

GROUP_ID = 'Inkwell_Frame'
ASPECTS = {'16:9': 16 / 9, '3:2': 3 / 2, '4:3': 4 / 3, '1:1': 1.0, '4:5': 4 / 5, '9:16': 9 / 16}
MASK_COLOR = (0, 0, 0, 110)                # the alpha dims; ShowThrough's opacity alone gave solid black
MASK_OPACITY = 1.0


def fit_rect(vw, vh, aspect):
    """Largest centred rectangle of `aspect` (w/h) inside vw x vh: (x, y, w, h)."""
    if not aspect or abs(vw / float(vh) - aspect) < 1e-3:
        return 0.0, 0.0, float(vw), float(vh)
    if vw / float(vh) > aspect:                       # pillarbox: full height
        w = vh * aspect
        return (vw - w) / 2.0, 0.0, w, float(vh)
    h = vw / aspect                                   # letterbox: full width
    return 0.0, (vh - h) / 2.0, float(vw), h


def crop(p):
    """(aspect or None, crop_w, crop_h): the render's share of the viewport's width and height."""
    vp = app.activeViewport
    a = ASPECTS.get(p.get('aspect', 'viewport'))
    _, _, w, h = fit_rect(vp.width, vp.height, a)
    return a, w / vp.width, h / vp.height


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
    """Remove our panels from the active design (also any left by a reload)."""
    try:
        gs = _groups()
        if gs is None:
            return
        for i in range(gs.count - 1, -1, -1):
            g = gs.item(i)
            if g.id == GROUP_ID:
                g.deleteMe()
    except Exception:
        log.debug('frame overlay clear skipped')


def set_visible(on):
    """Hide the panels for a viewport capture (saveAsImage includes custom graphics)."""
    try:
        gs = _groups()
        for i in range(gs.count if gs else 0):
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


def draw(p):
    """Redraw the letterbox / pillarbox for the render's aspect (nothing for 'viewport')."""
    clear()
    a = ASPECTS.get(p.get('aspect', 'viewport'))
    if not a or not p.get('showFrame', True):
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
