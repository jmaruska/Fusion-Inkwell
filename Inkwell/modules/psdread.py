"""Reads the look back out of an Inkwell PSD without Photoshop: each layer's name, opacity,
visibility and Solid Color fill, plus File Info > Instructions (where Inkwell stores its settings).
Pixels are skipped. look_from() turns that, or the same facts from a document open in Photoshop, back
into settings. Standard library only (Fusion's Python has no numpy)."""
import colorsys, html, json, re, struct


class _R:
    def __init__(self, b, i=0):
        self.b, self.i = b, i

    def take(self, n):
        v = self.b[self.i:self.i + n]
        if len(v) < n:
            raise ValueError('truncated PSD')
        self.i += n
        return v

    def u(self, fmt):
        return struct.unpack('>' + fmt, self.take(struct.calcsize('>' + fmt)))

    def u32(self):
        return self.u('I')[0]

    def key(self):
        n = self.u32()
        return self.take(n or 4).decode('latin1')

    def ustr(self):
        return self.take(2 * self.u32()).decode('utf-16-be', 'replace').rstrip('\0')


def _value(r, t):
    if t in ('Objc', 'GlbO'):
        return _descriptor(r)
    if t == 'doub':
        return r.u('d')[0]
    if t == 'UntF':
        r.take(4)
        return r.u('d')[0]
    if t == 'TEXT':
        return r.ustr()
    if t == 'enum':
        r.key()
        return r.key()
    if t == 'long':
        return r.u('i')[0]
    if t == 'comp':
        return r.u('q')[0]
    if t == 'bool':
        return r.u('?')[0]
    if t == 'VlLs':
        return [_value(r, r.take(4).decode('latin1')) for _ in range(r.u32())]
    raise ValueError('descriptor type %r' % t)


def _descriptor(r):
    r.ustr()
    d = {'_class': r.key()}
    for _ in range(r.u32()):
        k = r.key()
        d[k] = _value(r, r.take(4).decode('latin1'))
    return d


def _hex(c):
    """A colour descriptor as '#rrggbb', or None for colour models we don't convert."""
    if 'Rd  ' in c:
        rgb = [c['Rd  '], c['Grn '], c['Bl  ']]
    elif 'H   ' in c:
        rgb = [255 * v for v in colorsys.hsv_to_rgb((c['H   '] % 360) / 360.0, c['Strt'] / 100.0, c['Brgh'] / 100.0)]
    else:
        return None
    return '#%02x%02x%02x' % tuple(max(0, min(255, int(round(v)))) for v in rgb)


def _layers(r):
    out = {}
    for _ in range(abs(r.u('h')[0])):
        r.take(16)
        for _c in range(r.u('H')[0]):
            r.take(6)
        r.take(8)                                      # '8BIM' + blend mode
        opacity, _clip, flags, _pad = r.u('BBBB')
        end = r.u32() + r.i
        r.take(r.u32())                                # mask
        r.take(r.u32())                                # blending ranges
        n = r.take(1)[0]
        name = r.take(n).decode('mac_roman', 'replace')
        r.take(-(n + 1) % 4)
        color = None
        while r.i + 12 <= end:
            if r.take(4) not in (b'8BIM', b'8B64'):
                break
            tag, size = r.take(4), r.u32()
            data = r.take(size)
            if tag == b'luni':
                name = _R(data).ustr()
            elif tag == b'SoCo':
                try:
                    color = _hex(_descriptor(_R(data, 4)).get('Clr ', {}))
                except Exception:
                    color = None                       # an unknown colour model: keep the setting
        r.i = end
        out[name] = {'opacity': opacity / 2.55, 'visible': not flags & 2, 'color': color}
    return out


def _instructions(xmp):
    t = xmp.decode('utf-8', 'replace')
    m = (re.search(r'<photoshop:Instructions>(.*?)</photoshop:Instructions>', t, re.S)
         or re.search(r'photoshop:Instructions="([^"]*)"', t))
    return html.unescape(m.group(1)) if m else ''


def read(path):
    """{'layers': {name: {opacity %, visible, color}}, 'instructions': str}"""
    with open(path, 'rb') as f:
        r = _R(f.read())
    if r.take(4) != b'8BPS':
        raise ValueError('not a PSD file')
    if r.u('H')[0] != 1:
        raise ValueError('PSB (large document) files are not supported')
    r.take(20)
    r.take(r.u32())
    end = r.u32() + r.i
    ins = ''
    while r.i + 12 <= end:
        r.take(4)
        rid = r.u('H')[0]
        n = r.take(1)[0]
        r.take(n + (n + 1) % 2)
        size = r.u32()
        data = r.take(size)
        r.take(size % 2)
        if rid == 1060:
            ins = _instructions(data) or ins
        elif rid == 1028 and not ins:                  # PSDs from before the settings moved to XMP
            m = re.search(rb'\x1c\x02\x28(..)', data, re.S)
            if m:
                ins = data[m.end():m.end() + struct.unpack('>H', m.group(1))[0]].decode('utf-8', 'replace')
    r.i = end
    end = r.u32() + r.i
    layers = {}
    size = r.u32()
    if size:
        layers = _layers(r)
    else:                                              # 16 / 32-bit documents keep them further on
        r.take(r.u32())
        while r.i + 12 <= end:
            r.take(4)
            tag, n = r.take(4), r.u32()
            if tag in (b'Lr16', b'Lr32'):
                layers = _layers(r)
                break
            r.take(n + (-n % 4))
    return {'layers': layers, 'instructions': ins}


# ------------------------------------------------------------------ layers -> settings
# (blender/composite.py psd_stack() names the layers)
# layer -> (opacity setting, colour setting, the switch that hiding the layer turns off)
PULL_LAYERS = {'Flat color': ('flatMix', None, None),
               'Shadow - Multiply': ('blendMultiply', None, None),
               'Shadow - Linear Burn': ('blendLinearBurn', None, None),
               'Shadow - Color Burn': ('blendColorBurn', None, None),
               'Highlight': ('highlightOpacity', 'highlightColor', 'highlight'),
               'Toon lines': ('lineOpacity', 'lineColor', None),
               'Bold outlines': ('boldOpacity', 'boldColor', None),
               'Assembly stroke': ('assemblyOpacity', 'assemblyColor', 'assemblyStroke')}
# opacities that older PSDs carry in the layer pixels
PULL_BAKED = ('highlightOpacity', 'lineOpacity', 'boldOpacity', 'assemblyOpacity')


def look_from(r, keys):
    """The settings (those in keys) of a PSD as read() describes it, or None when it isn't an Inkwell one."""
    layers = r.get('layers') or {}
    stored = {}
    m = re.match(r'(?:Inkwell|NPRender) (\{.*\})\s*$', r.get('instructions') or '', re.S)
    if m:
        try:
            stored = json.loads(m.group(1))
        except ValueError:
            pass                                      # damaged: the layers alone
    if not m and not any(k.startswith('Shadow - ') for k in layers):
        return None
    look = stored.get('look') if isinstance(stored.get('look'), dict) else None
    out = {k: v for k, v in (look or {}).items() if k in keys}
    for name, (okey, ckey, switch) in PULL_LAYERS.items():
        L = layers.get(name)
        if not L:
            continue
        op = float(L['opacity']) if L['visible'] else 0.0
        if switch and not L['visible']:
            out[switch] = False                       # hidden = off; its opacity stays for next time
        elif look is None:
            out[okey] = float(round(op * (float(stored.get(okey, 1.0)) if okey in PULL_BAKED else 1.0)))
        elif abs(op - min(100.0, float(look.get(okey, 100.0)))) > 0.3:
            out[okey] = float(round(op))              # only if it was moved: PSDs store 256 steps
        if ckey and L.get('color'):
            out[ckey] = L['color']
    glow = layers.get('Emissive glow')
    if glow and look:
        if not glow['visible']:
            out['glowPx'] = 0.0
        elif glow['opacity'] < 99.7:                  # the glow layer is drawn at its strength
            out['glowStrength'] = float(round(float(look.get('glowStrength', 60.0)) * glow['opacity'] / 100.0))
    return out or None
