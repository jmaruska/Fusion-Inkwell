"""The 2D half of a render, in numpy (display-space sRGB, 0-1): base colour, shadow blend, highlight,
emissives and glow, toon lines, bold outlines and the assembly stroke; then the PNG and the PSD.
Everything here comes from the EXR and the line coverages, so look changes redo only this. The work
runs in strips of rows on every core: @by_rows for what looks at one pixel at a time, _with_margin
for the filters, which also need the rows around a strip."""
import json, math, os, threading
import numpy as np
import OpenImageIO as oiio

import psdwriter
from context import H, PX, W, hex_srgb, job, smoothstep, tlog, to_srgb
from parallel import STRIP, by_rows, each, join, strips

LINE_ART_WIDTH = 0.75    # Line Art renders ~0.75x its nominal width; 2D outlines match it so equal numbers look equal


# ---------------------------------------------------------------- images
def read_exr(path):
    """Every channel of a multilayer EXR as {name without the view layer: HxW float}."""
    inp = oiio.ImageInput.open(path)
    ch, k = {}, 0
    while inp.seek_subimage(k, 0):
        names = inp.spec().channelnames
        a = np.asarray(inp.read_image(oiio.FLOAT)).reshape(H, W, len(names))
        for i, n in enumerate(names):
            ch[n.split('.', 1)[-1]] = a[..., i]
        k += 1
    inp.close()
    return ch


def aov(ch, name):
    """A value AOV, or None."""
    return next((v for k, v in ch.items() if k.split('.')[0] == name), None)


def color_aov(ch, name, cover):
    """A colour AOV as sRGB. AOVs are coverage-weighted at edges: divide the coverage out."""
    return _uncovered(ch[name + '.R'], ch[name + '.G'], ch[name + '.B'], cover)


@by_rows
def _uncovered(r, g, b, cover, gain=1.0):
    """Coverage-weighted scene-linear channels -> straight sRGB."""
    return to_srgb(np.stack([r, g, b], -1) / np.maximum(cover, 1e-4) * gain)


# PNG alpha is straight. OpenImageIO assumes premultiplied and divides the colour by alpha on the way
# out (multiplies on the way in) unless told: soft edges and shadows came out too bright, 2026-12-22.
STRAIGHT = 'oiio:UnassociatedAlpha'


def read_png(path):
    cfg = oiio.ImageSpec(); cfg.attribute(STRAIGHT, 1)
    inp = oiio.ImageInput.open(path, cfg)
    s = inp.spec(); a = inp.read_image(oiio.FLOAT).reshape(s.height, s.width, -1); inp.close()
    return a


def write_png(path, img):
    spec = oiio.ImageSpec(W, H, 4, 'uint8'); spec.attribute(STRAIGHT, 1)
    out = oiio.ImageOutput.create(path)
    out.open(path, spec); out.write_image(img); out.close()


@by_rows
def to8(*parts):
    """0-1 images -> 8-bit, their channels side by side."""
    x = parts[0] if len(parts) == 1 else np.concatenate(parts, -1)
    return (np.clip(x, 0, 1) * 255 + 0.5).astype(np.uint8)


@by_rows
def over_white(rgb, a):
    return rgb * a + (1 - a)


@by_rows
def painted(rgb, color, cover):
    """A colour (one, or an image) painted over an image, not adding alpha."""
    return rgb * (1 - cover) + color * cover


@by_rows
def off_white(img, a):
    """The straight colour that gives img when composited over white with alpha a."""
    return np.clip((img - (1 - a)) / np.maximum(a, 1e-6), 0, 1)


# ---------------------------------------------------------------- filters
def _with_margin(fn, arr, r):
    """fn (a filter that looks r px around each pixel) in strips, each given r more rows either side."""
    def one(s):
        top = max(0, s.start - r)
        return fn(arr[top:s.stop + r])[s.start - top:s.stop - top]
    return join(each(one, strips(arr.shape[0], max(STRIP, 4 * r))))


def dilate(arr, r, op=np.maximum):
    """Octagonal (near-round) dilation by r px. op=np.minimum dilates a min-field (depth)."""
    r = int(round(r))
    return _with_margin(lambda a: _dilate(a, r, op), arr, r)


def _dilate(a, r, op):
    for i in range(r):
        b = a.copy()
        b[1:, :] = op(b[1:, :], a[:-1, :]); b[:-1, :] = op(b[:-1, :], a[1:, :])
        b[:, 1:] = op(b[:, 1:], a[:, :-1]); b[:, :-1] = op(b[:, :-1], a[:, 1:])
        if i % 2:
            b[1:, 1:] = op(b[1:, 1:], a[:-1, :-1]); b[:-1, :-1] = op(b[:-1, :-1], a[1:, 1:])
            b[1:, :-1] = op(b[1:, :-1], a[:-1, 1:]); b[:-1, 1:] = op(b[:-1, 1:], a[1:, :-1])
        a = b
    return a


def box_blur(img, r):
    """Box blur by r px (summed-area table): smooths the local colour so edges and texture don't speckle."""
    r = int(max(1, r))
    k = 2 * r + 1
    p = np.pad(img, ((r + 1, r), (r + 1, r), (0, 0)), mode='edge')

    def one(s):
        c = p[s.start:s.stop + k].astype(np.float64).cumsum(0)
        c = (c[k:] - c[:-k]).cumsum(1)
        return ((c[:, k:] - c[:, :-k]) / (k * k)).astype(np.float32)
    return join(each(one, strips(img.shape[0], max(STRIP, 2 * k))))


# ---------------------------------------------------------------- shadow colour and blend
def shadow_weight(N):
    """How much a tint applies at each pixel of our layer: 0 on lit / near-white areas, building to
    1 in the deep shadows (by the layer's own darkness), so tints colour shadows, not the whole part
    (a global umber turned every white part beige, 2026-12-18)."""
    dark = 1.0 - N.mean(-1, keepdims=True)
    return smoothstep((dark - 0.04) / 0.5)


def shadow_tint(N, tint):
    """Tint our toon + AO layer: each channel raised to a power set by the tint colour, so white
    stays white, ink stays near black and the greys in between take the tint's hue (a warm tint keeps
    yellows and oranges from going olive under grey shadows). A neutral grey tint changes nothing."""
    T = np.clip(np.array(tint, np.float32), 0.02, 0.98)
    L = float(T.mean())
    if abs(L - 0.5) < 1e-6 and np.allclose(T, L):
        return N
    e = np.log(T) / math.log(L) if 0.02 < L < 0.98 else np.ones(3, np.float32)
    e = 1 + (e - 1) * shadow_weight(N)                   # shadows only
    return np.power(np.clip(N, 1e-6, 1), e)


WARM_BIAS = 0.5


def local_tint_exponents(C, strength, hue_shift, target=330.0):
    """Per-pixel shadow tint taken from the base colour C (smoothed): a muted version of the local hue,
    shifted toward red-magenta (blue -> purple, amber -> red, as painters shade). Returns per-pixel,
    per-channel exponents for shadow_tint's power law; neutral pixels (white, grey) get 1."""
    mx = C.max(-1); mn = C.min(-1); d = mx - mn
    r_, g_, b_ = C[..., 0], C[..., 1], C[..., 2]
    h = np.zeros_like(mx)
    m = d > 1e-5
    rm = m & (mx == r_); gm = m & (mx == g_) & ~rm; bm = m & ~rm & ~gm
    h[rm] = (60 * ((g_[rm] - b_[rm]) / d[rm])) % 360
    h[gm] = 60 * ((b_[gm] - r_[gm]) / d[gm]) + 120
    h[bm] = 60 * ((r_[bm] - g_[bm]) / d[bm]) + 240
    sat = np.where(mx > 1e-5, d / np.maximum(mx, 1e-5), 0)
    delta = ((target - h + 180) % 360) - 180                      # shortest way to the target hue
    h2 = (h + np.sign(delta) * np.minimum(np.abs(delta), hue_shift)) % 360
    # favour warm colours: cool hues (centred on 210 deg, cyan-blue) lose up to WARM_BIAS of their
    # shadow saturation, so blues don't go a toy-like ultramarine; ambers and reds keep theirs
    cool = np.maximum(0, np.cos(np.radians(h - 210.0)))
    s2 = np.clip(sat * strength * (1 - WARM_BIAS * cool), 0, 0.9)
    # HSV -> RGB at V = 0.5: only the channel ratios matter to the power law
    v = 0.5
    k = lambda n: (n + h2 / 60) % 6
    f = lambda n: v - v * s2 * np.maximum(0, np.minimum(np.minimum(k(n), 4 - k(n)), 1))
    T = np.clip(np.stack([f(5), f(3), f(1)], -1), 0.02, 0.98)
    L = T.mean(-1, keepdims=True)
    return np.log(T) / np.log(np.clip(L, 0.02, 0.98))


def blend_shadows(B, N):
    """The base colour B with the AO layer N blended over it, display space. Each blend mode's change
    to B is scaled by its strength and the changes are added, so the mix is independent of order; 0%
    everywhere = the base alone. Returns (the result, N with its shadow colours on)."""
    local = float(job.get('shadowLocal', 0.0)) > 0
    return _blend_shadows(B, N, box_blur(B, max(2, B.shape[0] / 400.0)) if local else None)


@by_rows
def _blend_shadows(B, N, smooth):
    N = shadow_tint(N, hex_srgb(job.get('shadowTint') or '#808080'))
    if smooth is not None:                            # local shadow colour, on top of the global tint
        e = local_tint_exponents(smooth, float(job['shadowLocal']), float(job.get('shadowHueShift', 30.0)))
        N = np.power(np.clip(N, 1e-6, 1), 1 + (e - 1) * shadow_weight(N))   # shadows only
    modes = {'multiply': B * N,
             'linearBurn': np.clip(B + N - 1, 0, 1),
             'colorBurn': 1 - np.clip((1 - B) / np.maximum(N, 1e-4), 0, 1)}
    w = job.get('blendMix') or {'multiply': 1.0}             # ('blend' is the .blend path)
    out = B.copy()
    for k, v in modes.items():
        if w.get(k):
            out += float(w[k]) * (v - B)
    return np.clip(out, 0, 1), np.clip(N, 0, 1)


# ---------------------------------------------------------------- the picture
class Picture:
    """The image so far: straight colour rgb (HxWx3) and alpha a (HxWx1), plus the layers the PSD
    gets: name -> (rgb, alpha) for pixels, or (one colour, coverage) in `fills` for live colours."""

    def __init__(self, ch):
        self.ch = ch
        self.a = ch['Combined.A'][..., None]
        ev = float(job.get('exposure', 0.0))            # Rhino's Arctic sits ~+0.6 EV: up-facing clips to white
        self.rgb = _uncovered(ch['Combined.R'], ch['Combined.G'], ch['Combined.B'], self.a, 2.0 ** ev)
        obj = aov(ch, 'npr_obj')
        self.has_obj = obj is not None
        self.obj = np.clip(obj if self.has_obj else self.a[..., 0], 0, 1)  # coverage of the parts themselves
        self.pixels, self.fills = {}, {}

    def clean_ground(self, floor=0.015):
        """Ground-shadow pixels (alpha from the shadow catcher, no object there): drop the faint
        far-field tail and denoiser specks so cut-outs stay clean; contact shadows keep full strength."""
        if self.has_obj:
            ground = (self.obj < 0.01) & (self.a[..., 0] < 0.6)
            self.a = np.where(ground[..., None], np.clip((self.a - floor) / (1 - floor), 0, 1), self.a)

    def lay(self, color, cover):
        """Paint a colour over the image (not adding alpha)."""
        self.rgb = painted(self.rgb, color, cover)

    # -------------------------------------------------------- base colour + shadows
    def _fusion_base(self):
        """(Fusion's shaded viewport over white, its coverage), cropped to the frame; None without one."""
        path = job.get('fusionImage')
        if not (path and os.path.exists(path)):
            return None
        F = read_png(path)                               # the whole viewport at the render's pixel density
        h, w = F.shape[:2]
        if w < W or h < H:
            print('NPR Fusion shading %dx%d is smaller than the render %dx%d: using flat colour' % (w, h, W, H))
            return None
        y0, x0 = (h - H) // 2, (w - W) // 2
        F = F[y0:y0 + H, x0:x0 + W]
        cov = F[..., 3:4] if F.shape[-1] > 3 else np.ones_like(F[..., :1])
        return over_white(F[..., :3], cov), cov

    def color(self):
        """The base colour, with the AO layer (rendered on white) blended over it. The base is Fusion's
        shaded viewport, our flat appearance colours (colour flags, textures, decals), or a mix;
        either way the blend is the same, BEFORE lines and strokes go on at full ink."""
        cov = self.obj[..., None]
        flat = over_white(color_aov(self.ch, 'npr_albedo', cov), cov), cov
        fusion = self._fusion_base()
        if fusion:
            # two layers: Flat color % is the upper one's opacity (a Normal layer at k = the mix here)
            self.pixels['fusion'] = off_white(*fusion), fusion[1]
            self.pixels['flat'] = off_white(*flat), cov
            k = min(1.0, float(job.get('flatMix', 0)))
            base = fusion if k <= 0 else (painted(fusion[0], flat[0], k), np.maximum(fusion[1], cov))
        else:
            base = flat
            self.pixels['color'] = off_white(*base), base[1]
        # our layer over white too: where it's empty (background, translucent parts left out) it must
        # leave the colour alone, not blend in the empty pixels' colour
        img, shadow = blend_shadows(base[0], over_white(self.rgb, self.a))
        self.pixels['shadow'] = shadow, np.ones_like(cov)
        self.a = np.maximum(self.a, base[1])
        # back to straight colour, so the ground shadow isn't counted twice when the white background
        # (or a transparent one) is applied at the end
        self.rgb = off_white(img, self.a)

    # -------------------------------------------------------- highlight, emissives
    def highlight(self):
        """A flat highlight where the normal is within Size degrees of the key's half-vector: on a tube
        that's a strip along its length, like a marker rendering's white gel-pen glint."""
        spec = aov(self.ch, 'npr_spec')
        if not job.get('highlight') or spec is None:
            return
        size = math.radians(max(0.5, float(job.get('highlightSize', 12))))
        soft = max(0.0, min(0.95, float(job.get('highlightSoft', 0.3))))
        lo, hi = math.cos(size * (1 + soft)), math.cos(size * (1 - soft))
        cover = _highlight_cover(spec, self.obj, lo, hi)
        color = hex_srgb(job.get('highlightColor', '#ffffff'))
        self.lay(color, (cover * float(job.get('highlightOpacity', 0.85)))[..., None])
        self.fills['highlight'] = color, cover

    def emissives(self):
        """Emissive parts as a flat graphic, with an outer glow like Photoshop's: the colour spread
        around the part, laid OVER the image. (Screen did nothing over white, where most of these
        illustrations sit.)"""
        m = aov(self.ch, 'npr_emit')
        if m is None or m.max() <= 0:
            return
        m = np.clip(m, 0, 1)[..., None]
        color = color_aov(self.ch, 'npr_emitc', m)
        radius = float(job.get('glowPx', 0)) * PX
        if radius >= 1:
            r = max(1, int(round(radius / 3)))
            gm, gc = m, color * m
            for _ in range(3):                                 # three box blurs ~ a Gaussian
                gm = box_blur(gm, r); gc = box_blur(gc, r)
            self.rgb, self.a, gcol, glow = _glow_over(self.rgb, self.a, gc, gm, 2.0 * float(job.get('glowStrength', 0.6)))
            self.pixels['glow'] = gcol, glow
        self.lay(color, m)                                     # flat fill, on top of the shading
        self.a = np.maximum(self.a, m)
        self.pixels['emissive'] = color, m

    # -------------------------------------------------------- lines and outlines
    def line_art(self, name, lines):
        """A Line Art pass (lines.py): toon lines and single bold parts, in the look's colours."""
        if lines is None or lines[0].shape != (H, W):
            return
        toon, bold = lines
        tc, bc = hex_srgb(job.get('lineColor')), hex_srgb(job.get('boldColor'))
        self.rgb, self.a = _inked(self.rgb, self.a, toon, float(job.get('lineOpacity', 1.0)), tc,
                                  bold, float(job.get('boldOpacity', 1.0)), bc)
        if toon.max() > 0:
            self.fills[name] = tc, toon
        if bold.max() > 0:
            self._add_fill('bold', bc, bold)

    def _add_fill(self, name, color, cover):
        """Several outlines share one layer."""
        before = self.fills[name][1] if name in self.fills else 0
        self.fills[name] = color, 1 - (1 - before) * (1 - np.clip(cover, 0, 1))

    def outlines(self, group_keys):
        """Bold groups (each subassembly as ONE shape) and the assembly stroke. Returns how many groups."""
        depth = self.ch.get('Depth.Z')
        if depth is not None:
            # Line Art strokes write a depth slightly in front of the surface they sit on, so a line
            # along the group's edge read as 'a part in front' and its pixels were skipped: a light
            # seam inside the outline. Open the depth (max then min filter) so features thinner than
            # any line disappear; real parts in front are wider and keep their depth.
            r = int(math.ceil(max(job['detailPx'], job['boldPx']) * PX / 2)) + 1
            depth = dilate(dilate(depth, r, np.maximum), r, np.minimum)
        n = 0
        for g, key in enumerate(group_keys):
            cover = aov(self.ch, 'npr_g%d' % g)
            if cover is None:
                print('NPR missing AOV for group', g); continue
            if job.get('assemblyStroke') and key == 'root':
                continue                                    # the assembly stroke is the root outline
            self.stroke('bold', np.clip(cover, 0, 1), job['boldPx'] * PX * LINE_ART_WIDTH, depth)
            n += 1
        if job.get('assemblyStroke'):
            # outside only (never covers parts); a setting of W puts W/2 outside, like the outer half of a Line Art line
            self.stroke('assembly', self.obj, job['assemblyPx'] * PX * 0.5, centered=False)
        return n

    def stroke(self, name, cover, width_px, depth=None, centered=True):
        """Line of total width width_px CENTERED on the edge of `cover` (like Line Art strokes): half
        on the part itself (always on top), half outside it. The outside half is hidden where a part
        in front of the group covers it (depth). Not centered: all of it outside.
        The outside half goes BEHIND the group, like a Photoshop outside stroke: it fills the empty
        share of anti-aliased edge pixels and replaces only what isn't the group. Painting it over the
        pixel (and keeping the edge pixel's partial alpha) left a see-through seam along the edge."""
        ink = hex_srgb(job.get(name + 'Color'))
        op = max(0.0, min(1.0, float(job.get(name + 'Opacity', 1.0))))
        w = max(1.0, width_px)
        r_out, r_in = (int(math.ceil(w / 2)), int(math.floor(w / 2))) if centered else (int(round(w)), 0)
        disk = dilate(cover, r_out)                               # edge included
        zg = None if depth is None else dilate(np.where(cover > 0.5, depth, np.inf), r_out + 1, np.minimum)
        self.rgb, self.a, mask = _stroked(self.rgb, self.a, cover, disk, depth, zg, ink, op)
        if r_in > 0:                                              # inner half: on top of the group
            inner = cover * dilate(1 - cover, r_in)
            mask = mask + inner
            self.lay(ink, (inner * op)[..., None])
        self._add_fill(name, ink, mask)

    def finish(self):
        """The final image, RGBA 8-bit."""
        if job.get('background', 'white') == 'white':
            return to8(over_white(self.rgb, self.a), np.ones_like(self.a))
        return to8(self.rgb, self.a)


@by_rows
def _highlight_cover(spec, obj, lo, hi):
    nh = np.clip(spec / np.maximum(obj, 1e-4), -1, 1)            # AOV is coverage-weighted at edges
    return smoothstep((nh - lo) / max(hi - lo, 1e-6)) * obj


@by_rows
def _glow_over(rgb, a, gc, gm, strength):
    """The blurred emissive (colour x mask gc, mask gm) over the image: (rgb, a, glow colour, glow alpha).
    On a transparent background the glow keeps its own alpha."""
    glow = np.clip(gm * strength, 0, 1)
    gcol = gc / np.maximum(gm, 1e-6)
    P = rgb * a * (1 - glow) + gcol * glow                       # premultiplied 'over'
    a = np.clip(a + glow * (1 - a), 0, 1)
    return np.where(a > 1e-6, P / np.maximum(a, 1e-6), rgb), a, np.clip(gcol, 0, 1), glow


@by_rows
def _inked(rgb, a, toon, toon_opacity, toon_color, bold, bold_opacity, bold_color):
    wt, wb = (toon * toon_opacity)[..., None], (bold * bold_opacity)[..., None]
    cover = np.clip(wt + wb, 0, 1)
    return rgb * (1 - cover) + toon_color * wt + bold_color * wb, np.maximum(a, cover)


@by_rows
def _stroked(rgb, a, cover, disk, depth, group_depth, ink, op):
    """The outside half of Picture.stroke(): (rgb, a, the whole stroke at 100% for the PSD)."""
    a0 = a[..., 0]
    empty = 1 - a0
    other = np.clip(a0 - cover, 0, 1)                         # parts behind / lines, not the group
    if depth is not None:
        # skip only what is clearly IN FRONT of the group. Edge pixels carry the group's own depth
        # (z == group_depth); requiring 'behind' left the anti-aliased ring un-inked: the white seam.
        other = other * ((a0 < 0.5) | (depth >= group_depth * 0.995))
    f = disk * other * op                                     # share of the pixel to repaint as ink
    fill = disk * empty * op                                  # empty share the stroke fills (behind)
    P = rgb * a * (1 - f / np.maximum(a0, 1e-6))[..., None] + ink * (f + fill)[..., None]
    a = (a0 + fill)[..., None]
    return P / np.maximum(a, 1e-6), a, disk * (other + empty)


def composite(exr, group_keys, main_lines, glass_lines):
    """The finished picture from a render's EXR and line coverages, to job['out'] (and a PSD beside
    it). Returns the number of bold group outlines."""
    pic = Picture(read_exr(exr))
    if job.get('ground'):
        pic.clean_ground()
    pic.color()
    pic.highlight()
    pic.emissives()
    pic.line_art('lines', main_lines)
    pic.line_art('glassLines', glass_lines)
    n = pic.outlines(group_keys)
    img = pic.finish()
    png = threading.Thread(target=write_png, args=(job['out'], img))
    png.start()                                                  # beside the PSD
    if job.get('psd'):
        write_layers(pic, img)
    png.join()
    return n


# ---------------------------------------------------------------- PSD output
def psd_stack():
    """(name, layer, blend mode, opacity %), bottom to top. modules/psdread.py maps the names back to
    settings. The three shadow layers are the same tinted shadow image at the blend mix strengths.
    Photoshop STACKS them (each applies to the result below) where we mix them side by side, so the
    two match closely, not exactly; and it stops at 100%, where our strengths go to 200."""
    pct = lambda k, d=1.0: 100.0 * float(job.get(k, d))
    w = job.get('blendMix') or {}
    mix = lambda k: 100.0 * float(w.get(k, 0))
    return [('Color', 'color', 'NORMAL', 100),
            ('Fusion shading', 'fusion', 'NORMAL', 100),              # these two instead of Color
            ('Flat color', 'flat', 'NORMAL', pct('flatMix', 0)),      # with the Fusion source
            ('Shadow - Multiply', 'shadow', 'MULTIPLY', mix('multiply')),
            ('Shadow - Linear Burn', 'shadow', 'LINEARBURN', mix('linearBurn')),
            ('Shadow - Color Burn', 'shadow', 'COLORBURN', mix('colorBurn')),
            ('Highlight', 'highlight', 'NORMAL', pct('highlightOpacity', 0.85)),
            ('Emissive glow', 'glow', 'NORMAL', 100),
            ('Emissive', 'emissive', 'NORMAL', 100),
            ('Toon lines', 'lines', 'NORMAL', pct('lineOpacity')),
            ('Translucent lines', 'glassLines', 'NORMAL', pct('lineOpacity')),
            ('Bold outlines', 'bold', 'NORMAL', pct('boldOpacity')),
            ('Assembly stroke', 'assembly', 'NORMAL', pct('assemblyOpacity'))]


def write_layers(pic, img):
    """<name>.psd beside the PNG. Lines, outlines and highlight are Solid Color fill layers, so their
    colours stay live; the whole look (Inkwell's settings) goes into File Info for Pull look."""
    white = job.get('background', 'white') == 'white'
    stack = [{'name': 'Background', 'rgba': np.full((H, W, 4), 255, np.uint8)}] if white else []
    rgba = {k: to8(rgb, a) for k, (rgb, a) in pic.pixels.items()}
    for name, key, mode, opacity in psd_stack():
        layer = {'name': name, 'mode': mode, 'opacity': opacity}
        if key in pic.fills:                                   # one live colour: a Solid Color fill + mask
            color, cover = pic.fills[key]
            stack.append(dict(layer, fill=[float(c) * 255 for c in color], mask=to8(cover)))
        elif key in rgba:
            stack.append(dict(layer, rgba=rgba[key]))
    stack.append({'name': 'Inkwell composite (reference)', 'rgba': img, 'visible': False})
    path = os.path.splitext(job['out'])[0] + '.psd'
    psdwriter.write_psd(path, W, H, stack, img[..., :3] if white else img,
                        instructions='Inkwell ' + json.dumps({'v': 2, 'look': job.get('look') or {}}))
    tlog('PSD: %d layers, %s' % (len(stack), path))
