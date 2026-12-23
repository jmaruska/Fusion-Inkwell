"""The add-in's button, and its "Pin to toolbar"."""
import adsk.core, json, os

from . import log, prefs
from .bridge import add, app, custom_event, ui

CMD_ID = 'jm_InkwellCommand'
PANEL_ID = 'SolidScriptsAddinsPanel'
EVENT_ID = 'jm_InkwellRestorePin'
ICONS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'assets', 'icons')


# Our button is deleted and recreated on every start, and Fusion forgets a pin on a control that was
# deleted: the user's "Pin to toolbar" vanished after each Stop/Run. Remember it ourselves.
def _pin_path():
    return os.path.join(prefs.base_dir(), 'toolbar.json')


def _control():
    panel = ui.allToolbarPanels.itemById(PANEL_ID)
    return adsk.core.CommandControl.cast(panel.controls.itemById(CMD_ID)) if panel else None


def save_pin():
    ctl = _control()
    if ctl:
        with open(_pin_path(), 'w') as f:
            json.dump({'pinned': bool(ctl.isPromoted)}, f)


def restore_pin():
    """Re-apply the remembered pin; nothing remembered yet: leave Fusion's state alone."""
    try:
        with open(_pin_path()) as f:
            want = bool(json.load(f)['pinned'])
    except (OSError, ValueError, KeyError):
        return
    ctl = _control()
    if ctl and ctl.isPromoted != want:
        ctl.isPromoted = want


class _RestorePin(adsk.core.CustomEventHandler):
    def notify(self, args):
        try:
            restore_pin()
        except Exception:
            log.error('restoring the toolbar pin failed')


def _remove_button():
    ctl = _control()
    if ctl:
        ctl.deleteMe()
    d = ui.commandDefinitions.itemById(CMD_ID)
    if d:
        d.deleteMe()


def add_button(on_created):
    _remove_button()                                         # left behind by a crashed run
    cmd = ui.commandDefinitions.addButtonDefinition(
        CMD_ID, 'Inkwell', 'Arctic-style AO, toon lines and flat renders via Blender', ICONS)
    add(cmd.commandCreated, on_created)
    panel = ui.allToolbarPanels.itemById(PANEL_ID)
    if panel:
        panel.controls.addCommand(cmd)
    # the user's pin: now, and again once Fusion has finished its own start-up toolbar restore
    # (a custom event fires after start() returns)
    try:
        restore_pin()
        custom_event(EVENT_ID, _RestorePin())
        app.fireCustomEvent(EVENT_ID, '')
    except Exception:
        log.error('toolbar pin restore failed')


def remove_button():
    try:
        save_pin()                                           # before the button, which holds it, goes
    except Exception:
        log.error('saving the toolbar pin failed')
    _remove_button()
