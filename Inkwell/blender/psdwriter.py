"""Minimal layered PSD writer (8-bit RGB, RLE): names, blend modes, opacity, visibility, Solid
Color fill layers with masks, and File Info instructions (XMP).
Spec: Adobe Photoshop File Formats Specification."""
import struct

import numpy as np

from parallel import by_rows, each, strips

BLEND = {'NORMAL': b'norm', 'MULTIPLY': b'mul ', 'LINEARBURN': b'lbrn', 'COLORBURN': b'idiv',
         'SCREEN': b'scrn', 'OVERLAY': b'over'}


def _packbits(ch):
    """PackBits a whole channel (HxW uint8), row by row as PSD wants it but computed all at once.
    Returns (each row's byte count, the bytes)."""
    H, W = ch.shape
    flat = np.ascontiguousarray(ch).ravel()
    # runs of equal bytes; a row's start always starts one
    new = np.empty(flat.size, bool)
    np.not_equal(flat[1:], flat[:-1], out=new[1:])
    new[::W] = True
    starts = np.flatnonzero(new)
    long = np.diff(starts, append=flat.size) >= 3         # worth a run packet; shorter ones go in literals
    # packets: each long run, and each stretch of short runs up to the next long run or the row's end
    head = long.copy()
    head[0] = True
    head[1:] |= long[:-1]
    head |= starts % W == 0
    start, is_run = starts[head], long[head]
    length = np.diff(start, append=flat.size)
    # a packet holds up to 128 bytes: split the longer ones
    n = (length + 127) // 128
    first = np.repeat(np.cumsum(n) - n, n)
    end = np.repeat(start + length, n)
    start = np.repeat(start, n) + 128 * (np.arange(first.size) - first)
    length = np.minimum(128, end - start)
    is_run = np.repeat(is_run, n) & (length > 1)
    # a run is (257 - length, value), a literal (length - 1, its bytes)
    size = np.where(is_run, 2, 1 + length)
    at = np.cumsum(size) - size
    out = np.empty(at[-1] + size[-1], np.uint8)
    literal = np.ones(out.size, bool)
    out[at] = np.where(is_run, 257 - length, length - 1)
    literal[at] = False
    out[at[is_run] + 1] = flat[start[is_run]]
    literal[at[is_run] + 1] = False
    out[literal] = flat[np.repeat(~is_run, length)]
    return np.add.reduceat(size, np.searchsorted(start, np.arange(H) * W)), out.tobytes()


class _Channels:
    """Encoded channels. Layers share images (the three shadow layers; the reference and the merged
    image), so each is encoded once: the same memory is the same channel."""

    def __init__(self, channels):
        todo = {self._key(c): c for c in channels}
        cuts = strips(channels[0].shape[0])
        parts = iter(each(_packbits, [c[s] for c in todo.values() for s in cuts]))
        self._done = {}
        for key in todo:
            counts, data = zip(*(next(parts) for _ in cuts))
            self._done[key] = np.concatenate(counts), b''.join(data)

    @staticmethod
    def _key(ch):
        return ch.__array_interface__['data'][0], ch.strides, ch.shape

    def rle(self, ch):
        """(row counts as PSD stores them, data)"""
        counts, data = self._done[self._key(ch)]
        return counts.astype('>u2').tobytes(), data


def _pascal(name, pad):
    b = name.encode('mac_roman', 'replace')[:255]
    s = bytes([len(b)]) + b
    while len(s) % pad:
        s += b'\0'
    return s


def _xmp_instructions(text):
    """XMP packet with File Info > Instructions. XMP rather than IPTC: it has no length limit, and
    the full look is ~1 KB of JSON."""
    t = (text.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;'))
    return ('<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>'
            '<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
            '<rdf:Description rdf:about="" xmlns:photoshop="http://ns.adobe.com/photoshop/1.0/">'
            '<photoshop:Instructions>' + t + '</photoshop:Instructions>'
            '</rdf:Description></rdf:RDF></x:xmpmeta><?xpacket end="w"?>').encode('utf-8')


def _solid_colour(rgb):
    """'SoCo' block: a Solid Color fill layer's colour (0-255 floats), as an action descriptor."""
    key = lambda k: struct.pack('>I', 0) + k                       # length 0 = a 4-byte ID follows
    empty = struct.pack('>IH', 1, 0)                                # unicode string: just the terminator
    d = struct.pack('>I', 16) + empty + key(b'null') + struct.pack('>I', 1)
    d += key(b'Clr ') + b'Objc' + empty + key(b'RGBC') + struct.pack('>I', 3)
    for k, v in zip((b'Rd  ', b'Grn ', b'Bl  '), rgb):
        d += key(k) + b'doub' + struct.pack('>d', float(v))
    d += b'\0' * (-len(d) % 4)
    return b'8BIMSoCo' + struct.pack('>I', len(d)) + d


def _resource(rid, data):
    d = data + (b'\0' if len(data) % 2 else b'')
    return b'8BIM' + struct.pack('>H', rid) + b'\0\0' + struct.pack('>I', len(data)) + d


@by_rows
def _matted_with_white(img):
    a = img[..., 3:4].astype(np.float32) / 255
    return np.concatenate([(img[..., :3] * a + 255 * (1 - a) + 0.5).astype(np.uint8), img[..., 3:4]], -1)


def write_psd(path, width, height, layers, merged, instructions=None):
    """layers: bottom first, each dict(name, mode, opacity 0-100, visible) plus either
    rgba (uint8 HxWx4), or fill (r, g, b 0-255) + mask (uint8 HxW): a Solid Color fill layer,
    recoloured in Photoshop by double-clicking its swatch.
    merged: HxWx3 or HxWx4 uint8 (straight alpha), the flattened image apps without layer support
    show."""
    W, H = width, height
    mch = merged.shape[2]
    if mch == 4:                                  # stored matted with white, per the spec
        merged = _matted_with_white(merged)
    planes = [m for L in layers for m in ([L['mask']] if L.get('fill') is not None else [L['rgba'][..., i] for i in range(4)])]
    channels = _Channels(planes + [merged[..., c] for c in range(mch)])

    def blob_of(ch):
        return struct.pack('>H', 1) + b''.join(channels.rle(ch))
    out = bytearray()
    out += b'8BPS' + struct.pack('>H', 1) + b'\0' * 6 + struct.pack('>HIIHH', mch, H, W, 8, 3)
    out += struct.pack('>I', 0)                                             # colour mode data
    res = _resource(1060, _xmp_instructions(instructions)) if instructions else b''
    out += struct.pack('>I', len(res)) + res
    # ---- layers
    recs, chdata = bytearray(), bytearray()
    for L in layers:
        fill = L.get('fill')
        if fill is None:
            enc = [(cid, blob_of(L['rgba'][..., idx])) for cid, idx in ((-1, 3), (0, 0), (1, 1), (2, 2))]
            rect, maskrec, extra_blocks = (0, 0, H, W), struct.pack('>I', 0), b''
        else:                                    # no pixels of its own: an empty rect, and the mask (-2)
            enc = [(cid, struct.pack('>H', 0)) for cid in (-1, 0, 1, 2)] + [(-2, blob_of(L['mask']))]
            rect = (0, 0, 0, 0)
            maskrec = struct.pack('>IiiiiBBH', 20, 0, 0, H, W, 0, 0, 0)
            extra_blocks = _solid_colour(fill)
        recs += struct.pack('>iiii', *rect) + struct.pack('>H', len(enc))
        for cid, blob in enc:
            recs += struct.pack('>hI', cid, len(blob))
        flags = 0x02 if not L.get('visible', True) else 0x00               # bit 1 set = hidden
        recs += b'8BIM' + BLEND[L.get('mode', 'NORMAL')]
        recs += struct.pack('>BBBB', max(0, min(255, int(round(255 * L.get('opacity', 100) / 100.0)))), 0, flags, 0)
        name = _pascal(L['name'], 4)
        uni = L['name'].encode('utf-16-be')
        luni = struct.pack('>I', len(L['name'])) + uni
        if len(luni) % 4:
            luni += b'\0' * (4 - len(luni) % 4)
        # 'iOpa' (fill opacity 100%): without it Photoshop reads the record's opacity as FILL for
        # Color Burn (a legacy rule), so a 10% Color Burn layer opened at opacity 100 / fill 10.
        iopa = b'8BIMiOpa' + struct.pack('>I', 4) + bytes([255, 0, 0, 0])
        extra = (maskrec + struct.pack('>I', 0) + name + b'8BIMluni' + struct.pack('>I', len(luni)) + luni
                 + iopa + extra_blocks)
        recs += struct.pack('>I', len(extra)) + extra
        for cid, blob in enc:
            chdata += blob
    # negative count: the merged image's 4th channel is its transparency, not an extra alpha channel
    info = struct.pack('>h', -len(layers) if mch == 4 else len(layers)) + recs + chdata
    if len(info) % 2:
        info += b'\0'
    lm = struct.pack('>I', len(info)) + info + struct.pack('>I', 0)        # + empty global mask info
    out += struct.pack('>I', len(lm)) + lm
    # ---- merged image: RLE, all row counts first, then the data, channel by channel
    encoded = [channels.rle(merged[..., c]) for c in range(mch)]
    out += struct.pack('>H', 1) + b''.join(counts for counts, _ in encoded) + b''.join(data for _, data in encoded)
    with open(path, 'wb') as f:
        f.write(out)
