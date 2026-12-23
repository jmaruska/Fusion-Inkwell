"""The viewport as Fusion shades it, for the Fusion shading composite, and the stray selections that
would otherwise end up in it."""
import adsk.core

from . import frame, log, selguard
from .bridge import app, custom_event, ui

EVENT_ID = 'jm_InkwellCapture'
_next = None                             # what the next capture event runs: (function, on_error)


AO_CMD = 'ViewAmbientOcclusionCommand'


def _set_ao(on):
    """Switch Fusion's screen-space AO on or off, at once. Returns what it was (None: couldn't).
    The command's list has two items, On and Off, that can be read and set. (Its execute() toggles
    instead, and only after the current handler: that got out of step, 2026-12-22.)"""
    try:
        items = ui.commandDefinitions.itemById(AO_CMD).controlDefinition.listItems
        was = items.item(0).isSelected
        if was != on:
            items.item(0 if on else 1).isSelected = True
        return was
    except Exception:
        log.error("Fusion's ambient occlusion could not be switched")
        return None


def capture_fusion(path, w, h, edges):
    """The viewport as Fusion shades it, for the 'Fusion shading' composite: plain Shaded (or with
    Fusion's visible edges when `edges`), transparent background, Fusion's own AO off. The view is put
    back as it was. Returns path, or None if it failed."""
    vp = app.activeViewport
    V = adsk.core.VisualStyles
    style, ao, ok = vp.visualStyle, None, False
    try:
        vp.visualStyle = V.ShadedWithVisibleEdgesOnlyVisualStyle if edges else V.ShadedVisualStyle
        ao = _set_ao(False)
        frame.set_visible(False)                             # the frame's bars aren't part of the image
        adsk.doEvents(); vp.refresh(); adsk.doEvents()
        # the click that started this can land in the viewport AFTER its handler ran (it selects on
        # the way up), so stray selections are dropped here, right before the capture, too
        drop_stray_selections(at='capture')
        adsk.doEvents(); vp.refresh(); adsk.doEvents()
        o = adsk.core.SaveImageFileOptions.create(path)
        o.width, o.height = w, h
        o.isBackgroundTransparent = True; o.isAntiAliased = True
        ok = vp.saveAsImageFileWithOptions(o)
    except Exception:
        log.error('viewport capture failed')
    finally:
        if ao:
            _set_ao(True)
        frame.set_visible(True)
        vp.visualStyle = style
    return path if ok else None


def later(fn, on_error):
    """Run fn (which captures) from an event of its own, once the click that asked for it is over.
    Nothing can be selected in the viewport until it has."""
    global _next
    _next = (fn, on_error)
    selguard.set_capturing(True)
    app.fireCustomEvent(EVENT_ID, '')


class _Event(adsk.core.CustomEventHandler):
    def notify(self, args):
        global _next
        job, _next = _next, None
        try:
            if job:
                job[0]()
        except Exception as e:
            job[1](e)
        finally:
            selguard.set_capturing(False)


# ------------------------------------------------------------------ stray selections
# A click on the palette's buttons can fall through to the viewport and select whatever is behind
# them, and Fusion shading then bakes the selection highlight into the render. The page reports
# when the cursor enters it; whatever got selected after that is a stray click and is dropped
# before the capture. Selections made in the viewport beforehand stay.
_sel_snapshot = None


def _sel_key(e):
    try:
        return e.entityToken
    except Exception:
        return None


def snapshot_selection():
    global _sel_snapshot
    try:
        sels = ui.activeSelections
        _sel_snapshot = {_sel_key(sels.item(i).entity) for i in range(sels.count)}
        log.debug('selection snapshot: %d' % len(_sel_snapshot))
    except Exception:
        _sel_snapshot = None


def drop_stray_selections(at='start'):
    try:
        sels = ui.activeSelections
        n = sels.count
        if _sel_snapshot is None:
            log.debug('selections at %s: %d (no snapshot)' % (at, n))
            return
        stray = [sels.item(i).entity for i in range(n)
                 if _sel_key(sels.item(i).entity) not in _sel_snapshot]
        for e in stray:
            sels.removeByEntity(e)
        if stray:
            log.info('dropped %d stray selection(s) at %s' % (len(stray), at))
    except Exception:
        log.debug('stray selection check skipped')


def start():
    custom_event(EVENT_ID, _Event())


def stop():
    global _next
    _next = None
