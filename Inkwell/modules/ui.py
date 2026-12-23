"""The palette: its window, what its page asks for (ACTIONS), and keeping it in step with Fusion.
Patterns follow the fusion-addin skill: cleanup-first run, every notify logged, one guarded sender,
footer Close, fixed width, remembered position, blank-on-show nudge, theme follows Fusion."""
import adsk.core, json, os, shutil, threading

from . import capture, frame, job, log, model, picker, prefs, pull, renders, selguard, toolbar
from .bridge import PALETTE_ID, add, app, custom_event, is_open, palette, send, status, ui
from .state import push_all, push_tree_if_changed, send_doc_flags

POLL_ID = 'jm_InkwellPoll'
POLL_SECS = 1.5                          # tree visibility poll
HTML = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    'assets', 'palette', 'index.html').replace('\\', '/')
W = 320                                  # fixed palette width


# ------------------------------------------------------------------ the window
def _limit_width(pal, extra=0):
    pal.setMinimumSize(1, 1)                                  # 0 is refused
    pal.setMaximumSize(W + extra, 10000)
    pal.setMinimumSize(W + extra if extra == 0 else 1, 240)


def _nudge(pal):
    """A floating palette shown after creation keeps a blank page until resized."""
    try:
        w, h = pal.width, pal.height
        _limit_width(pal, extra=1)
        pal.setSize(w + 1, h)
        pal.setSize(w, h)
        _limit_width(pal)
    except Exception:
        log.error('palette nudge failed')


def _save_position(pal):
    try:
        if pal and pal.dockingState == adsk.core.PaletteDockingStates.PaletteDockStateFloating:
            p = prefs.load()
            p['paletteLeft'], p['paletteTop'] = int(pal.left), int(pal.top)
            prefs.save(p)
    except Exception:
        log.error('saving palette position failed')


def show_palette():
    pal = palette()
    if not pal:
        # add(id, name, html, isVisible, showCloseButton, isResizable, width, height)
        pal = ui.palettes.add(PALETTE_ID, 'Inkwell', HTML, False, False, True, W, 640)
        try:
            pal.dockingState = adsk.core.PaletteDockingStates.PaletteDockStateFloating
        except Exception:
            log.error('setting docking state failed')
        _limit_width(pal)
        add(pal.incomingFromHTML, _Incoming())
        add(pal.closed, _Closed())
        p = prefs.load()
        if p['paletteLeft'] >= 0 and p['paletteTop'] >= 0:
            try:
                pal.setPosition(p['paletteLeft'], p['paletteTop'])
            except Exception:
                log.error('restoring palette position failed')
    pal.isVisible = True
    _nudge(pal)
    push_all()
    capture.snapshot_selection()
    frame.draw(prefs.load())
    start_poll()


def _on_closed(pal):
    """Palette closed: from here the add-in is idle (no polling, no overlay, filters back)."""
    stop_poll()
    picker.close()
    selguard.release()
    frame.clear()
    _save_position(pal)
    try:
        pal.sendInfoToHTML('paletteClosed', '{}')
    except Exception:
        pass
    log.debug('palette closed')


# ------------------------------------------------------------------ palette actions
def _on_ready(d):
    pal = palette()
    if pal:
        _nudge(pal)
    push_all()


def _on_set_flag(d):
    model.set_flag(model.active_design(), d['key'], d['flag'], d['value'])
    push_all()


def _on_set_pref(d):
    prefs.set_value(d['key'], d['value'])
    if d['key'] in ('aspect', 'showFrame'):
        frame.draw(prefs.load())
    if d['key'] == 'blenderPath':
        push_all()


def _on_close(d):
    pal = palette()
    if pal:
        _on_closed(pal)        # same cleanup as Fusion's close box
        pal.isVisible = False


def _on_hover(d):
    """The cursor entered or left the palette (or it lost focus)."""
    selguard.set_hover(d['on'])
    if d['on']:
        capture.snapshot_selection()
        send_doc_flags()
        frame.ensure(prefs.load())                         # it's taken down for a save


def _on_clear_cache(d):
    doc = app.activeDocument
    if not doc:
        return
    if job.Job.running:
        status('A render is using the cache: clear it when that has finished.', 'warning'); return
    shutil.rmtree(prefs.cache_dir(doc), ignore_errors=True)
    log.info('cache cleared for %s' % doc.name)
    status('Cache cleared: the next Render re-meshes every body.', 'success')
    push_all()


ACTIONS = {
    'ready': _on_ready,
    'setFlag': _on_set_flag,
    'setPref': _on_set_pref,
    'setPrefs': lambda d: prefs.update(d['values']),
    'pullLook': lambda d: pull.pull_look(bool(d.get('pick'))),
    'hover': _on_hover,
    'pickColor': lambda d: picker.pick(d.get('key')),
    'render': lambda d: renders.start_render(d.get('mode', 'full')),
    'cancel': lambda d: renders.cancel(),
    'openFolder': lambda d: renders.open_path(os.path.expanduser(prefs.load()['outputDir'])),
    'close': _on_close,
    'clearCache': _on_clear_cache,
}


# ------------------------------------------------------------------ events (every notify logs, and tells the user when it matters)
class _Incoming(adsk.core.HTMLEventHandler):
    def notify(self, args):
        action = '?'
        try:
            a = adsk.core.HTMLEventArgs.cast(args)
            action = a.action
            if action == 'response':
                return
            data = json.loads(a.data) if a.data else {}
            fn = ACTIONS.get(action)
            if fn is None:
                log.warn('unknown palette action %r' % action)
                return
            fn(data)
            a.returnData = 'OK'
        except Exception:
            log.error('palette action %r failed' % action)
            status('%s failed. See the Text Commands window for details.' % action, 'error')


class _Closed(adsk.core.UserInterfaceGeneralEventHandler):
    def notify(self, args):
        try:
            _on_closed(palette())
        except Exception:
            log.error('palette closed handler failed')


class _DocActivated(adsk.core.DocumentEventHandler):
    def notify(self, args):
        try:
            if is_open():                    # closed palette: stay silent
                push_all()
                frame.draw(prefs.load())
        except Exception:
            log.error('document activated handler failed')


_vp_size = None                          # last viewport size sent to the palette


class _Poll(adsk.core.CustomEventHandler):
    """What Fusion has no event for: the viewport's shape, the view after a save, the tree's light bulbs."""
    def notify(self, args):
        global _vp_size
        try:
            if not is_open():
                return
            vp = app.activeViewport
            if vp and [vp.width, vp.height] != _vp_size:       # window or panels resized: new shape
                _vp_size = [vp.width, vp.height]
                send('viewport', {'size': _vp_size})
                frame.draw(prefs.load())
            des = model.active_design()
            if not des:
                return
            if frame.due_back():
                frame.ensure(prefs.load())
            push_tree_if_changed(des)
        except Exception:
            log.debug('tree poll skipped')               # e.g. mid-recompute; next tick retries


_poll_stop = None                        # threading.Event of the poll thread, while the palette is open


def start_poll():
    global _poll_stop
    stop_poll()
    _poll_stop = threading.Event()
    threading.Thread(target=_poll_loop, args=(_poll_stop,), daemon=True, name='InkwellPoll').start()


def stop_poll():
    if _poll_stop:
        _poll_stop.set()                                   # the thread exits before its next fire


def _poll_loop(stop_ev):
    while not stop_ev.wait(POLL_SECS):
        try:
            app.fireCustomEvent(POLL_ID, '')
        except Exception:
            pass


class _ShowExecute(adsk.core.CommandEventHandler):
    def notify(self, args):
        try:
            show_palette()
        except Exception:
            log.error('opening the palette failed')
            ui.messageBox('Inkwell could not open its palette. See the Text Commands window for details.')


class _ShowCreated(adsk.core.CommandCreatedEventHandler):
    def notify(self, args):
        try:
            cmd = args.command
            cmd.isRepeatable = False
            add(cmd.execute, _ShowExecute())
        except Exception:
            log.error('command created handler failed')


# ------------------------------------------------------------------ lifecycle
def _remove_palette():
    pal = palette()
    if pal:
        pal.deleteMe()


def start():
    selguard.recover()
    _remove_palette()                                        # left behind by a crashed run
    toolbar.add_button(_ShowCreated())
    add(app.documentActivated, _DocActivated())
    custom_event(POLL_ID, _Poll())


def stop():
    stop_poll()
    if palette():
        _save_position(palette())
    _remove_palette()
    toolbar.remove_button()
    selguard.release()
