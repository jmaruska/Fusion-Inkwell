"""PSD files: what blender/psdwriter.py writes, modules/psdread.py reads back, as settings.
Run from the repo root:  python3 -m unittest discover tests      (needs numpy)"""
import json, os, sys, tempfile, unittest

ROOT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'Inkwell')
sys.path[:0] = [os.path.join(ROOT, 'blender'), os.path.join(ROOT, 'modules')]
import numpy as np
import psdread, psdwriter

W, H = 37, 21
LOOK = {'blendMultiply': 150.0, 'blendLinearBurn': 33.0, 'lineColor': '#6a4426', 'lineOpacity': 60.0,
        'highlight': True, 'highlightOpacity': 70.0, 'highlightColor': '#fff4d0', 'glowPx': 40.0, 'glowStrength': 60.0}


def pixels(alpha=255):
    a = np.random.default_rng(1).integers(0, 255, (H, W, 4), np.uint8)
    a[..., 3] = alpha
    return a


def write(path, look=LOOK, merged=None, **change):
    layers = [{'name': 'Shadow - Multiply', 'rgba': pixels(), 'mode': 'MULTIPLY', 'opacity': look['blendMultiply']},
              {'name': 'Shadow - Linear Burn', 'rgba': pixels(), 'mode': 'LINEARBURN', 'opacity': look['blendLinearBurn']},
              {'name': 'Highlight', 'fill': (255, 244, 208), 'mask': pixels()[..., 0], 'opacity': look['highlightOpacity']},
              {'name': 'Emissive glow', 'rgba': pixels()},
              {'name': 'Toon lines', 'fill': (0x6a, 0x44, 0x26), 'mask': pixels()[..., 0], 'opacity': look['lineOpacity']}]
    for layer in layers:
        layer.update(change.get(layer['name'].replace(' ', '_'), {}))
    psdwriter.write_psd(path, W, H, layers, pixels()[..., :3] if merged is None else merged,
                        instructions='Inkwell ' + json.dumps({'v': 2, 'look': look}))


class Psd(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), 'test.psd')

    def pulled(self):
        return psdread.look_from(psdread.read(self.path), LOOK)

    def test_untouched_file_gives_the_same_look(self):
        write(self.path)                            # 150% saves as 100%, 33% as 84/255: neither is an edit
        self.assertEqual(self.pulled(), LOOK)

    def test_edits_in_photoshop_come_back(self):
        write(self.path, Toon_lines={'fill': (17, 34, 51), 'opacity': 35}, Highlight={'visible': False},
              Emissive_glow={'opacity': 50})
        self.assertEqual(self.pulled(), dict(LOOK, lineColor='#112233', lineOpacity=35.0, highlight=False, glowStrength=30.0))

    def test_unknown_settings_are_dropped(self):
        write(self.path, look=dict(LOOK, outputDir='/somewhere'))
        self.assertNotIn('outputDir', self.pulled())

    def test_other_documents_are_refused(self):
        self.assertIsNone(psdread.look_from({'layers': {'Layer 1': {}}, 'instructions': ''}, LOOK))
        with open(self.path, 'wb') as f:
            f.write(b'\x89PNG not a psd at all......')
        self.assertRaises(ValueError, psdread.read, self.path)

    def test_transparent_file(self):
        write(self.path, merged=pixels(alpha=128))
        with open(self.path, 'rb') as f:
            data = f.read()
        self.assertEqual(data[12:14], b'\x00\x04')  # four merged channels
        self.assertEqual(self.pulled(), LOOK)       # (the layer count is negative there)

    def test_packbits(self):
        def unpack(b):
            out, i = bytearray(), 0
            while i < len(b):
                n = b[i]; i += 1
                if n < 128:
                    out += b[i:i + n + 1]; i += n + 1
                elif n > 128:
                    out += bytes([b[i]]) * (257 - n); i += 1
            return bytes(out)
        rng = np.random.default_rng(2)
        for width in (1, 2, 3, 127, 128, 129, 130, 257, 3000):          # packets hold up to 128 bytes
            for longest in (2, 4, 300):
                ch = np.stack([np.resize(np.repeat(rng.integers(0, 4, width), rng.integers(1, longest, width)), width)
                               for _ in range(9)]).astype(np.uint8)
                counts, data = psdwriter._packbits(ch)
                self.assertEqual(sum(counts), len(data))
                ends = np.cumsum(counts)
                for row, n, end in zip(ch, counts, ends):
                    self.assertEqual(unpack(data[end - n:end]), row.tobytes())


if __name__ == '__main__':
    unittest.main()
