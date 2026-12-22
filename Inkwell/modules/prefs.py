"""User preferences (remembered across sessions) and per-document cache folders.
JSON with defaults overlaid, so missing files, bad JSON and new keys all fall back."""
import os, sys, json, re
from . import log

DEFAULTS = {
    'blenderPath': '',
    'outputDir': os.path.expanduser('~/Pictures/Inkwell'),
    'resolution': 'viewport',      # viewport | custom
    'aspect': 'viewport',          # viewport | 16:9 | 3:2 | 4:3 | 1:1 | 4:5 | 9:16: a centred crop of the viewport
    'showFrame': True,             # dim the viewport outside the crop while the palette is open
    'scale': 1.0,                  # viewport multiplier
    'width': 1920,                 # custom width; the height follows the frame's aspect
    'quality': 'draft',            # draft (48 samples) | final (256)
    'denoise': True,               # off = Cycles' natural grain
    'fusionShading': False,        # colour source: False = flat appearance colours, True = Fusion's viewport
    'flatMix': 0.0,                # % flat appearance colour mixed into the Fusion capture
    'fusionEdges': False,          # keep Fusion's visible edge lines in that capture
    'blendMultiply': 100.0,        # Fusion shading mix, %: each mode's change added at this strength
    'blendLinearBurn': 0.0,
    'blendColorBurn': 0.0,
    'shadowTint': '#808080',       # hue of our shadows over Fusion's colours; grey = neutral
    'shadowLocal': 0.0,            # %: shadows take a muted version of Fusion's local colour
    'shadowHueShift': 30.0,        # degrees that local shadow hue moves toward red-magenta
    'colorPresets': {},            # the user's saved looks: name -> {LOOK settings}
    'glowPx': 0.0,                 # outer glow around emissive parts (px at 1080); 0 = off
    'glowStrength': 60.0,          # %
    'smoothMeshes': True,          # mesh bodies: smooth (averaged normals) or faceted
    'detailPx': 2.0,               # px at 1080 tall
    'lineColor': '#0a0a0a',        # toon lines (Toon tab)
    'lineOpacity': 100.0,          # %
    'intersections': True,         # toon lines where parts touch or pass through each other
    'silhouetteWeight': 1.0,       # x the detail width for silhouettes (1 = same)
    'highlight': False,            # flat specular strip from the key light's direction
    'highlightSize': 12.0,         # degrees
    'highlightSoft': 30.0,         # % edge softness
    'highlightOpacity': 85.0,      # %
    'highlightColor': '#ffffff',
    'boldPx': 4.0,
    'assemblyStroke': False,
    'assemblyPx': 4.0,
    'boldColor': '#0a0a0a',        # bold outlines (parts and groups)
    'assemblyColor': '#0a0a0a',    # assembly stroke
    'boldOpacity': 100.0,          # %
    'assemblyOpacity': 100.0,      # %
    'outputFormat': 'png',         # png | psd (PNG plus a layered PSD)
    'background': 'white',         # white | transparent
    'ground': False,               # shadow-catcher ground (AO in alpha)
    'groundAuto': True,            # ground under the model's floor; off = groundHeight
    'groundHeight': 0.0,           # design length units, along the view's up axis
    'bounce': False,               # one diffuse bounce: lighter crevices, colour bleed
    'aoStrength': 100.0,           # % : 100 = full AO, lower blends toward flat
    'exposure': 0.5,               # EV; Rhino's Arctic sits ~+0.6 (up-facing clips to white)
    'key': 30.0,                   # % of the sky: soft key from above-left of the camera
    'groundBounce': False,         # off = ground blocks light like Rhino; on = walls see the sky below
    'creaseDeg': 135.0,
    'openWhenDone': True,
    'paletteLeft': -1, 'paletteTop': -1,
}

# The look: what a saved look and a PSD store. Everything that shapes the picture; not the framing,
# size, output, ground height or per-part checkboxes.
LOOK = ('fusionShading', 'flatMix', 'fusionEdges', 'blendMultiply', 'blendLinearBurn', 'blendColorBurn',
        'shadowTint', 'shadowLocal', 'shadowHueShift', 'glowPx', 'glowStrength',
        'detailPx', 'lineColor', 'lineOpacity', 'intersections', 'silhouetteWeight', 'creaseDeg',
        'highlight', 'highlightSize', 'highlightSoft', 'highlightOpacity', 'highlightColor',
        'boldPx', 'boldColor', 'boldOpacity', 'assemblyStroke', 'assemblyPx', 'assemblyColor',
        'assemblyOpacity', 'aoStrength', 'exposure', 'key', 'bounce')


def base_dir():
    if sys.platform == 'win32':
        root = os.path.join(os.environ.get('APPDATA', os.path.expanduser('~')), 'Autodesk')
    else:
        root = os.path.expanduser('~/Library/Application Support/Autodesk')
    d = os.path.join(root, 'Inkwell')
    old = os.path.join(root, 'NPRender')       # the add-in's name until 2026-12-21: move its settings,
    if not os.path.exists(d) and os.path.isdir(old):   # looks, toolbar pin and caches over once
        try:
            os.rename(old, d)
        except OSError:
            pass
    os.makedirs(d, exist_ok=True)
    return d


def _path():
    return os.path.join(base_dir(), 'prefs.json')


def _coerce(default, v):
    """Same type as the default; numbers may arrive as int or float from the page."""
    num = (int, float)
    if isinstance(default, bool) or isinstance(v, bool):
        return v if isinstance(default, bool) and isinstance(v, bool) else None
    if isinstance(default, num) and isinstance(v, num):
        return type(default)(v)
    return v if type(v) is type(default) else None


def load():
    s = dict(DEFAULTS)
    try:
        with open(_path()) as f:
            for k, v in json.load(f).items():
                if k in DEFAULTS:
                    c = _coerce(DEFAULTS[k], v)
                    if c is not None:
                        s[k] = c
    except FileNotFoundError:
        pass
    except Exception:
        log.error('reading prefs failed')
    return s


def save(p):
    try:
        with open(_path(), 'w') as f:
            json.dump(p, f, indent=2)
    except Exception:
        log.error('saving prefs failed')


def update(values):
    """Save several settings at once; unknown keys and values of the wrong type are skipped."""
    p = load()
    for key, value in values.items():
        c = _coerce(DEFAULTS[key], value) if key in DEFAULTS else None
        if c is None:
            log.warn('setting %r not saved: %r' % (key, value))
        else:
            p[key] = c
    save(p)


def set_value(key, value):
    update({key: value})


def cache_dir(doc):
    key = doc.dataFile.id if doc.dataFile else doc.name
    d = os.path.join(base_dir(), 'cache', re.sub(r'[^A-Za-z0-9_.-]', '_', key))
    os.makedirs(d, exist_ok=True)
    return d
