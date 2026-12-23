"""Pull look: the look of an Inkwell PSD back into the settings (psdread.py works out what changed)."""
import adsk.core, json, os, subprocess, sys, threading

from . import log, prefs, psdread
from .bridge import app, custom_event, status, ui
from .state import push_all

EVENT_ID = 'jm_InkwellPulledLook'


# The PSD is written by Blender (blender/psdwriter.py). Photoshop is only scripted for Pull look,
# over Apple Events (`do javascript`); the first time, macOS asks to let Fusion control Photoshop.
PS_ID = 'com.adobe.Photoshop'


def _photoshop(code, timeout=60):
    """Run JavaScript in Photoshop (macOS); returns (ok, result or error)."""
    src = 'tell application id "%s" to do javascript "%s"' % (PS_ID, code.replace('\\', '\\\\').replace('"', '\\"'))
    r = subprocess.run(['osascript', '-e', src], capture_output=True, text=True, timeout=timeout)
    return r.returncode == 0, (r.stdout if r.returncode == 0 else r.stderr).strip()


# Pull look: the look of an Inkwell PSD back into the settings. From the front Photoshop document
# (unsaved changes included), or from a PSD file when there isn't one or the user picks a file.
# Every layer's opacity, visibility and Solid Color fill, as psdread.read() returns them.
# One line when sent: no // comments in here.
PULL_JSX = r"""(function () {
  if (app.documents.length == 0) return 'null';
  var S = stringIDToTypeID, d = app.activeDocument, path = '', ins = '', out = [];
  function q(t) { return '"' + String(t).replace(/\\/g, '\\\\').replace(/"/g, '\\"').replace(/[\r\n\t]/g, ' ') + '"'; }
  function fill(l) {
    try {
      if (l.kind != LayerKind.SOLIDFILL) return 'null';
      var ref = new ActionReference(); ref.putIdentifier(charIDToTypeID('Lyr '), l.id);
      var c = executeActionGet(ref).getList(S('adjustment')).getObjectValue(0).getObjectValue(S('color'));
      var sc = new SolidColor();
      if (c.hasKey(S('red'))) { sc.rgb.red = c.getDouble(S('red')); sc.rgb.green = c.getDouble(S('grain')); sc.rgb.blue = c.getDouble(S('blue')); }
      else if (c.hasKey(S('hue'))) { sc.hsb.hue = c.getUnitDoubleValue(S('hue')); sc.hsb.saturation = c.getDouble(S('saturation')); sc.hsb.brightness = c.getDouble(S('brightness')); }
      else return 'null';
      return q('#' + String(sc.rgb.hexValue).toLowerCase());
    } catch (e) { return 'null'; }
  }
  function walk(p) {
    for (var i = 0; i < p.layers.length; i++) {
      var l = p.layers[i];
      if (l.typename == 'LayerSet') walk(l);
      else out.push(q(l.name) + ':{"opacity":' + l.opacity + ',"visible":' + (l.visible ? 'true' : 'false') + ',"color":' + fill(l) + '}');
    }
  }
  try { path = d.fullName.fsName; } catch (e) { path = d.name; }
  try { ins = d.info.instructions; } catch (e) {}
  walk(d);
  return '{"path":' + q(path) + ',"instructions":' + q(ins) + ',"layers":{' + out.join(',') + '}}';
})();"""


def _apply_look(look, source):
    prefs.update(look)
    push_all()
    log.info('pulled %d settings from %s' % (len(look), source))
    status('Pulled the look from %s' % os.path.basename(source or 'Photoshop'), 'success')


def pull_look(pick=False):
    """pick: go straight to the file dialog. The dialog opens from the custom event, not from the
    palette's own message handler."""
    def fire(**d):
        app.fireCustomEvent(EVENT_ID, json.dumps(d))

    def work():
        try:
            r = subprocess.run(['osascript', '-e', 'application id "%s" is running' % PS_ID],
                               capture_output=True, text=True, timeout=20)      # doesn't launch it
            if r.stdout.strip() != 'true':
                return fire(pick='Photoshop is not running')
            ok, msg = _photoshop(code=PULL_JSX.replace('\n', ' '), timeout=60)
            if not ok:
                return fire(pick='Photoshop could not be read (%s)' % msg[-120:])
            d = json.loads(msg)
            if d is None:
                return fire(pick='No document is open in Photoshop')
            fire(doc=d)
        except Exception as e:
            fire(pick='Photoshop could not be read (%r)' % e)

    if pick or sys.platform != 'darwin':
        fire(pick='')
    else:
        status('Reading the look from Photoshop...')
        threading.Thread(target=work, daemon=True, name='InkwellPull').start()


def _pick_psd(why):
    status((why + ': pick a PSD.') if why else 'Pick an Inkwell PSD.')
    dlg = ui.createFileDialog()
    dlg.title = 'Pull look from an Inkwell PSD'
    dlg.filter = 'Photoshop (*.psd)'
    dlg.isMultiSelectEnabled = False
    d = os.path.expanduser(prefs.load()['outputDir'])
    if os.path.isdir(d):
        dlg.initialDirectory = d
    if dlg.showOpen() != adsk.core.DialogResults.DialogOK:
        status('')
        return
    path = dlg.filename
    try:
        look = psdread.look_from(psdread.read(path), prefs.LOOK)
    except Exception:
        log.error('reading %s failed' % path)
        status('Could not read %s: see the Text Commands window.' % os.path.basename(path), 'error')
        return
    if look:
        _apply_look(look, path)
    else:
        status('%s has no Inkwell layers.' % os.path.basename(path), 'warning')


class _PullDone(adsk.core.CustomEventHandler):
    def notify(self, args):
        try:
            d = json.loads(args.additionalInfo)
            if 'doc' in d:
                look = psdread.look_from(d['doc'], prefs.LOOK)
                if look:
                    _apply_look(look, d['doc'].get('path'))
                    return
                d = {'pick': 'The front Photoshop document is not an Inkwell PSD'}
            _pick_psd(d.get('pick') or '')
        except Exception:
            log.error('pull look failed')
            status('Pull look failed: see the Text Commands window.', 'error')


def start():
    custom_event(EVENT_ID, _PullDone())


def stop():
    pass
