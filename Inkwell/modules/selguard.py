"""Selection guard: while the cursor is over the palette's buttons, and while a capture is in
flight, nothing in the viewport can be selected or pre-highlighted. A click on a palette button
can fall through to the viewport and select (or hover-highlight) the part behind it, and the
Fusion-shading capture then bakes the highlight into the render.

It works through Fusion's Selection Filters list (Select > Selection Filters): 'Select All' off
clears every filter; the saved states are put back afterwards. Existing selections are untouched.
The states are also saved to a file, so a crash or reload with the filters off restores them at
the next start."""
import adsk.core, json, os
from . import log, prefs

app = adsk.core.Application.get()
CMD = 'SelectionFilterCommand'
_saved = None            # [(name, isSelected)] while the guard is on
_hover = False
_capturing = False


def _items():
    d = app.userInterface.commandDefinitions.itemById(CMD)
    lc = adsk.core.ListControlDefinition.cast(d.controlDefinition) if d else None
    return lc.listItems if lc else None


def _file():
    return os.path.join(prefs.base_dir(), 'selection_filters.json')


def _off():
    global _saved
    if _saved is not None:
        return
    items = _items()
    if items is None:
        return
    try:
        _saved = [(items.item(i).name, items.item(i).isSelected) for i in range(items.count)
                  if not items.item(i).isSeparator]
        with open(_file(), 'w') as f:
            json.dump(_saved, f)
        for i in range(items.count):
            it = items.item(i)
            if it.name == 'Select All':
                it.isSelected = False                      # clears every filter
        log.debug('selection filters off')
    except Exception:
        log.error('turning the selection filters off failed')


def _on(states=None):
    global _saved
    states = states if states is not None else _saved
    _saved = None
    if not states:
        return
    items = _items()
    try:
        if items is not None:
            want = dict(states)
            for i in range(items.count):                   # list order: 'Select All' before the rest
                it = items.item(i)
                if not it.isSeparator and it.name in want and it.isSelected != want[it.name]:
                    it.isSelected = want[it.name]
        if os.path.exists(_file()):
            os.replace(_file(), _file() + '.done')         # no delete permission needed
        log.debug('selection filters restored')
    except Exception:
        log.error('restoring the selection filters failed')


def _update():
    if _hover or _capturing:
        _off()
    else:
        _on()


def set_hover(on):
    """The cursor entered / left the palette's buttons."""
    global _hover
    _hover = bool(on)
    _update()


def set_capturing(on):
    global _capturing
    _capturing = bool(on)
    _update()


def release():
    """Palette closed or add-in stopping: always put the filters back."""
    global _hover, _capturing
    _hover = _capturing = False
    _on()


def recover():
    """At start: a previous session that ended with the filters off left them in the file."""
    try:
        if os.path.exists(_file()):
            with open(_file()) as f:
                states = [tuple(x) for x in json.load(f)]
            log.info('restoring selection filters left off by the last session')
            _on(states)
    except Exception:
        log.error('selection filter recovery failed')
