"""What every stage of a render shares: the job Fusion wrote (job.json), the output size, the look's
constants, colour conversions and the messages Fusion's job thread listens for.

Units: 1 BU = 1 cm (Fusion API units). Line weights are px at 1080 lines (PX scales them)."""
import functools, json, os, sys, time
import numpy as np
from mathutils import Vector

T0 = time.time()
DONE_MARK = 'NPR_RENDER_DONE'            # modules/job.py looks for these two
PROGRESS_MARK = 'NPR_PROGRESS '

_argv = sys.argv[sys.argv.index('--') + 1:]
JOB_PATH = _argv[_argv.index('--job') + 1]
LINES_KEY = _argv[_argv.index('--lines') + 1] if '--lines' in _argv else None     # set: draw only the lines (render.py)
job = json.load(open(JOB_PATH))
W, H = int(job['width']), int(job['height'])
PX = H / 1080.0
ALBEDO, SKY = 0.94, 1.0                  # Rhino Arctic: 240 grey under a uniform white sky
INK = 0.04


def progress(frac, label):
    """One line Fusion's job thread turns into the palette's progress bar."""
    print(PROGRESS_MARK + json.dumps({'frac': round(max(0.0, min(1.0, frac)), 3), 'label': label}), flush=True)


def done(outlines, **extra):
    print(DONE_MARK + json.dumps(dict({'out': job['out'], 'cache': os.path.dirname(job['blend']), 'width': W, 'height': H,
                                       'bold': outlines, 'stages': STAGES}, **extra)))


STAGES = []


def tlog(msg):
    """How far along we are; the add-in logs these with the result."""
    STAGES.append('%.1fs %s' % (time.time() - T0, msg))
    print('NPR t=' + STAGES[-1], flush=True)


# ---------------------------------------------------------------- colour
def lin(c):
    """sRGB triple -> scene linear."""
    return tuple(((x + 0.055) / 1.055) ** 2.4 if x > 0.04045 else x / 12.92 for x in c)


def to_srgb(x):
    x = np.clip(x, 0, 1)
    return np.where(x <= 0.0031308, 12.92 * x, 1.055 * np.power(x, 1 / 2.4) - 0.055)


def hex_srgb(h):
    """'#rrggbb' -> sRGB 0-1 triple; anything else: the ink."""
    try:
        return np.array([int(h[i:i + 2], 16) / 255.0 for i in (1, 3, 5)], np.float32)
    except Exception:
        return np.array((INK, INK, INK), np.float32)


def smoothstep(t):
    t = np.clip(t, 0, 1)
    return t * t * (3 - 2 * t)


# ---------------------------------------------------------------- camera
@functools.lru_cache(None)
def view():
    """The exported Fusion camera: camera.json plus its axes (f forward, r right, u up), and the
    world up axis: 'up' is the camera's dominant axis, so Y-up and Z-up designs both work."""
    c = json.load(open(job['camera']))
    eye, target, up = Vector(c['eye']), Vector(c['target']), Vector(c['up'])
    f = (target - eye).normalized(); r = f.cross(up).normalized()
    ax = max(range(3), key=lambda i: abs(up[i]))
    return dict(c, eye=eye, target=target, f=f, r=r, u=r.cross(f).normalized(),
                up_axis=ax, up_sign=1.0 if up[ax] > 0 else -1.0)
