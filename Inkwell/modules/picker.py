"""The system color picker for the palette's swatches."""
import adsk.core, json, os, re, subprocess, sys, threading, time

from . import log, prefs
from .bridge import app, custom_event, send

EVENT_ID = 'jm_InkwellColorPicked'


# The palette's <input type=color> opens Chromium's own picker, not the system one. On macOS,
# AppleScript's `choose color` opens the real NSColorPanel (eyedropper, crayons, saved swatches),
# modal in its own process: run it on a thread and come back through a custom event.
def _hex_to_rgb16(h):
    try:
        return [int(h[i:i + 2], 16) * 257 for i in (1, 3, 5)]
    except Exception:
        return [0, 0, 0]


def _fusion_app_path():
    """The running Fusion .app bundle (sys.executable lives inside it), to hand focus back."""
    p = sys.executable
    i = p.find('.app/')
    return p[:i + 4] if i > 0 else None


def _pick_mac(key, current):
    r, g, b = _hex_to_rgb16(current)
    value = None
    try:
        res = subprocess.run(['osascript', '-e', 'activate',
                              '-e', 'choose color default color {%d, %d, %d}' % (r, g, b)],
                             capture_output=True, text=True, timeout=600)
        if res.returncode == 0:
            c = [int(x) for x in res.stdout.strip().split(',')]
            value = '#%02x%02x%02x' % tuple(min(255, round(x / 257)) for x in c[:3])
        elif '-128' not in res.stderr:                    # -128 = the user pressed Cancel
            log.warn('choose color failed: %s' % res.stderr.strip())
    except Exception:
        log.error('choose color failed')
    fusion = _fusion_app_path()
    if fusion:
        subprocess.run(['open', '-a', fusion], capture_output=True)   # focus back to Fusion
    app.fireCustomEvent(EVENT_ID, json.dumps({'key': key, 'value': value}))


def _pick_windows(current):
    import ctypes
    from ctypes import wintypes

    class CHOOSECOLOR(ctypes.Structure):
        _fields_ = [('lStructSize', wintypes.DWORD), ('hwndOwner', wintypes.HWND),
                    ('hInstance', wintypes.HWND), ('rgbResult', wintypes.DWORD),
                    ('lpCustColors', ctypes.POINTER(wintypes.DWORD)), ('Flags', wintypes.DWORD),
                    ('lCustData', wintypes.LPARAM), ('lpfnHook', ctypes.c_void_p),
                    ('lpTemplateName', wintypes.LPCWSTR)]
    r, g, b = (int(current[i:i + 2], 16) for i in (1, 3, 5))
    cust = (wintypes.DWORD * 16)()
    cc = CHOOSECOLOR(ctypes.sizeof(CHOOSECOLOR), None, None, r | (g << 8) | (b << 16), cust, 0x3, 0, None, None)
    if not ctypes.windll.comdlg32.ChooseColorW(ctypes.byref(cc)):
        return None
    v = cc.rgbResult
    return '#%02x%02x%02x' % (v & 255, (v >> 8) & 255, (v >> 16) & 255)


# The fast path on macOS: a tiny Swift helper (native/colorpicker.swift) that opens the colour
# panel itself. osascript's `choose color` needs `activate` to come to the front, and that alone
# takes ~2 s; the helper opens in a fraction of a second and streams the colour live while you
# drag, so the swatch (and a later Update) follow the panel. Built once with swiftc into
# prefs.base_dir()/bin, on a thread at start-up; until it exists, osascript is the fallback.
PICKER_SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'native', 'colorpicker.swift')
PICK_TITLES = {'lineColor': 'Toon line color', 'boldColor': 'Bold outline color',
               'assemblyColor': 'Assembly stroke color', 'highlightColor': 'Highlight color',
               'shadowTint': 'Shadow tint'}
_picker_proc = None


def _picker_bin():
    return os.path.join(prefs.base_dir(), 'bin', 'npr_colorpicker')


def _picker_ready():
    b = _picker_bin()
    return os.path.exists(b) and os.path.getmtime(b) >= os.path.getmtime(PICKER_SRC)


def build():
    """Compile the helper if it's missing or older than its source (runs on a thread)."""
    if sys.platform != 'darwin' or _picker_ready():
        return
    b = _picker_bin()
    os.makedirs(os.path.dirname(b), exist_ok=True)
    try:
        r = subprocess.run(['xcrun', 'swiftc', '-O', PICKER_SRC, '-o', b + '.tmp'],
                           capture_output=True, text=True, timeout=300)
        if r.returncode == 0:
            os.replace(b + '.tmp', b)
            log.info('colour picker built')
        else:
            log.warn('colour picker build failed (using osascript): %s' % r.stderr.strip()[-300:])
    except Exception:
        log.warn('colour picker build skipped: no Command Line Tools? (using osascript)')


def close():
    global _picker_proc
    p, _picker_proc = _picker_proc, None
    if p and p.poll() is None:
        try:
            p.kill()
        except Exception:
            pass


def _pick_live(key, current):
    """Run the helper; forward its colours (at most ~20 a second) through the custom event."""
    global _picker_proc
    close()                                         # one panel at a time: last click wins
    p = subprocess.Popen([_picker_bin(), current, PICK_TITLES.get(key, 'Color')], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1)
    _picker_proc = p
    last_fire, pending = 0.0, None
    for line in p.stdout:
        v = line.strip()
        if not re.fullmatch(r'#[0-9a-f]{6}', v):
            continue
        pending = v
        if time.time() - last_fire > 0.05:
            app.fireCustomEvent(EVENT_ID, json.dumps({'key': key, 'value': v}))
            last_fire, pending = time.time(), None
    if pending:
        app.fireCustomEvent(EVENT_ID, json.dumps({'key': key, 'value': pending}))
    if p.wait() > 0 and last_fire == 0:                    # crashed at launch (not killed): old way
        log.warn('colour picker helper failed (%d); using osascript' % p.returncode)
        _pick_mac(key, current)


def pick(key):
    """Open the picker on a color setting; the palette follows ('colorPicked')."""
    if key not in prefs.DEFAULTS:
        return
    current = prefs.load().get(key, '#808080')
    if sys.platform == 'darwin':
        target = _pick_live if _picker_ready() else _pick_mac
        threading.Thread(target=target, args=(key, current), daemon=True, name='InkwellColor').start()
    elif sys.platform == 'win32':
        value = _pick_windows(current)                    # modal on the main thread, like Fusion's own
        if value:
            prefs.set_value(key, value)
            send('colorPicked', {'key': key, 'value': value})


class _ColorPicked(adsk.core.CustomEventHandler):
    def notify(self, args):
        try:
            d = json.loads(args.additionalInfo)
            if d.get('value'):
                prefs.set_value(d['key'], d['value'])
                send('colorPicked', d)
        except Exception:
            log.error('colour pick failed')


def start():
    custom_event(EVENT_ID, _ColorPicked())
    threading.Thread(target=build, daemon=True, name='InkwellPickerBuild').start()


def stop():
    close()
