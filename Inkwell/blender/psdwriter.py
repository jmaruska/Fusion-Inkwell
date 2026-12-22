"""Minimal layered PSD writer (8-bit RGB, RLE): names, blend modes, opacity, visibility, Solid
Color fill layers with masks, and File Info instructions (XMP).
Spec: Adobe Photoshop File Formats Specification."""
import struct, numpy as np

BLEND = {'NORMAL': b'norm', 'MULTIPLY': b'mul ', 'LINEARBURN': b'lbrn', 'COLORBURN': b'idiv',
         'SCREEN': b'scrn', 'OVERLAY': b'over'}


def _packbits_row(row):
    """PackBits one row (uint8 1-D) -> bytes."""
    n = row.size
    if n == 0:
        return b''
    # run starts where the value changes
    change = np.flatnonzero(np.diff(row)) + 1
    starts = np.concatenate(([0], change))
    lens = np.diff(np.concatenate((starts, [n])))
    out = bytearray()
    lit_start = None
    rb = row.tobytes()

    def flush_lit(a, b):
        while a < b:
            k = min(128, b - a)
            out.append(k - 1); out.extend(rb[a:a + k]); a += k

    for s, l in zip(starts.tolist(), lens.tolist()):
        if l >= 3:
            if lit_start is not None:
                flush_lit(lit_start, s); lit_start = None
            v = rb[s]
            while l > 0:
                k = min(128, l)
                if k >= 2:
                    out.append(257 - k); out.append(v)
                else:
                    out.append(0); out.append(v)
                l -= k
        else:
            if lit_start is None:
                lit_start = s
    if lit_start is not None:
        flush_lit(lit_start, n)
    return bytes(out)


def _rle_channel(ch):
    """(counts: list of row byte lengths, data bytes) for one HxW uint8 channel."""
    rows = [_packbits_row(r) for r in ch]
    return [len(r) for r in rows], b''.join(rows)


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


def write_psd(path, width, height, layers, merged, instructions=None):
    """layers: bottom first, each dict(name, mode, opacity 0-100, visible) plus either
    rgba (uint8 HxWx4), or fill (r, g, b 0-255) + mask (uint8 HxW): a Solid Color fill layer,
    recoloured in Photoshop by double-clicking its swatch.
    merged: HxWx3 or HxWx4 uint8 (straight alpha), the flattened image apps without layer support
    show."""
    W, H = width, height
    mch = merged.shape[2]
    if mch == 4:                                  # stored matted with white, per the spec
        a = merged[..., 3:4].astype(np.float32) / 255
        merged = np.concatenate([(merged[..., :3] * a + 255 * (1 - a) + 0.5).astype(np.uint8), merged[..., 3:4]], -1)
    out = bytearray()
    out += b'8BPS' + struct.pack('>H', 1) + b'\0' * 6 + struct.pack('>HIIHH', mch, H, W, 8, 3)
    out += struct.pack('>I', 0)                                             # colour mode data
    res = _resource(1060, _xmp_instructions(instructions)) if instructions else b''
    out += struct.pack('>I', len(res)) + res
    # ---- layers
    recs, chdata = bytearray(), bytearray()
    for L in layers:
        def blob_of(ch):
            counts, data = _rle_channel(np.ascontiguousarray(ch))
            return struct.pack('>H', 1) + struct.pack('>%dH' % H, *counts) + data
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
    counts_all, data_all = [], bytearray()
    for c in range(mch):
        counts, data = _rle_channel(np.ascontiguousarray(merged[..., c]))
        counts_all += counts; data_all += data
    out += struct.pack('>H', 1) + struct.pack('>%dH' % len(counts_all), *counts_all) + data_all
    with open(path, 'wb') as f:
        f.write(out)
