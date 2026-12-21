"""Minimal layered PSD writer (8-bit RGB, RLE): names, blend modes, opacity, visibility, IPTC
special instructions. Spec: Adobe Photoshop File Formats Specification."""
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
    i = 0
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


def _iptc_instructions(text):
    t = text.encode('utf-8')[:2000]
    rec = b'\x1c\x02\x00' + struct.pack('>H', 2) + b'\x00\x04'           # record version 4
    rec += b'\x1c\x02\x28' + struct.pack('>H', len(t)) + t                  # 2:40 special instructions
    return rec


def _resource(rid, data):
    d = data + (b'\0' if len(data) % 2 else b'')
    return b'8BIM' + struct.pack('>H', rid) + b'\0\0' + struct.pack('>I', len(data)) + d


def write_psd(path, width, height, layers, merged, instructions=None):
    """layers: bottom first, each dict(name, rgba uint8 HxWx4, mode, opacity 0-100, visible).
    merged: HxWx3 or HxWx4 uint8, the flattened image apps without layer support show."""
    W, H = width, height
    mch = merged.shape[2]
    out = bytearray()
    out += b'8BPS' + struct.pack('>H', 1) + b'\0' * 6 + struct.pack('>HIIHH', mch, H, W, 8, 3)
    out += struct.pack('>I', 0)                                             # colour mode data
    res = _resource(1028, _iptc_instructions(instructions)) if instructions else b''
    out += struct.pack('>I', len(res)) + res
    # ---- layers
    recs, chdata = bytearray(), bytearray()
    for L in layers:
        px = L['rgba']
        enc = []
        for cid, idx in ((-1, 3), (0, 0), (1, 1), (2, 2)):
            counts, data = _rle_channel(np.ascontiguousarray(px[..., idx]))
            blob = struct.pack('>H', 1) + struct.pack('>%dH' % H, *counts) + data
            enc.append((cid, blob))
        recs += struct.pack('>iiii', 0, 0, H, W) + struct.pack('>H', 4)
        for cid, blob in enc:
            recs += struct.pack('>hI', cid, len(blob))
        flags = 0x02 if not L.get('visible', True) else 0x00               # bit 1 set = hidden
        recs += b'8BIM' + BLEND[L.get('mode', 'NORMAL')]
        recs += struct.pack('>BBBB', int(round(255 * L.get('opacity', 100) / 100.0)), 0, flags, 0)
        name = _pascal(L['name'], 4)
        uni = L['name'].encode('utf-16-be')
        luni = struct.pack('>I', len(L['name'])) + uni
        if len(luni) % 4:
            luni += b'\0' * (4 - len(luni) % 4)
        # 'iOpa' (fill opacity 100%): without it Photoshop reads the record's opacity as FILL for
        # Color Burn (a legacy rule), so a 10% Color Burn layer opened at opacity 100 / fill 10.
        iopa = b'8BIMiOpa' + struct.pack('>I', 4) + bytes([255, 0, 0, 0])
        extra = (struct.pack('>I', 0) + struct.pack('>I', 0) + name + b'8BIMluni' + struct.pack('>I', len(luni)) + luni
                 + iopa)
        recs += struct.pack('>I', len(extra)) + extra
        for cid, blob in enc:
            chdata += blob
    info = struct.pack('>h', len(layers)) + recs + chdata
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
