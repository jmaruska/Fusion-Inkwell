"""What every module needs to talk to the palette and to Fusion's events, and nothing else: it
imports no other part of the add-in, so all of them can import it.

  palette() / is_open()    the palette window
  send() / status()        messages to its page (dropped while it's closed)
  add() / custom_event()   register a handler; stop() removes every one"""
import adsk.core, json

app = adsk.core.Application.get()
ui = app.userInterface

PALETTE_ID = 'jm_InkwellPalette'
_handlers = []                           # (event, handler) pairs: a handler must stay referenced to fire
_custom = []                             # ids of our custom events


def palette():
    return ui.palettes.itemById(PALETTE_ID)


def is_open():
    pal = palette()
    return bool(pal and pal.isVisible)


def send(action, payload):
    if is_open():
        palette().sendInfoToHTML(action, json.dumps(payload))


def status(msg, kind='info'):
    send('status', {'msg': msg, 'kind': kind})


def add(event, handler):
    event.add(handler)
    _handlers.append((event, handler))


def _unregister(event_id):
    try:
        app.unregisterCustomEvent(event_id)
    except Exception:
        pass


def custom_event(event_id, handler):
    """Our own event, fired from threads or to run something after the current handler."""
    _unregister(event_id)                                    # left behind by a crashed run
    add(app.registerCustomEvent(event_id), handler)
    _custom.append(event_id)


def start():
    pass


def stop():
    for event, handler in reversed(_handlers):
        try:
            event.remove(handler)
        except Exception:
            pass
    _handlers.clear()
    for event_id in _custom:
        _unregister(event_id)
    _custom.clear()
