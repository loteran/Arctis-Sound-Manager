"""Writes font.bin.gz and stamps.bin.gz: what oled_renderer.py draws with,
captured from Pillow itself so the Go renderer matches it pixel for pixel.

Run from the repo root: python3 go/internal/oled/assets/gen_assets.py

font.bin.gz: Pillow's load_default(size) face (Aileron Regular, basic
layout, no kerning) at sizes 1-64. Per size the ascent/descent; per
character (and the .notdef glyph) for FreeType's two load modes Pillow uses
-- '' (FT_LOAD_DEFAULT: getlength / getbbox) and '1' (FT_LOAD_TARGET_MONO:
draw.text on a mode-1 image) -- the hinted advance and the pixel cbox; and
the monochrome bitmap with its bitmap_left/top. These come from the
libfreetype Pillow's _imagingft has loaded (ctypes), and every value is
checked against Pillow's own getlength/getbbox. The Go side then lays text
out exactly as Pillow's font_render/bounding_box_and_anchors do.

stamps.bin.gz: the renderer's icons (ellipses, wide lines, rounded
rectangles) as drawn by Pillow, per parameter value: pixels set and pixels
cleared, relative to the icon's (x, y). Each is checked to be translation
invariant before it is written.
"""
import base64, ctypes, ctypes.util, gzip, inspect, re, struct, sys
from pathlib import Path
sys.path.insert(0, 'src')
from PIL import Image, ImageDraw, ImageFont
from arctis_sound_manager.oled_renderer import OledRenderer

OUT = Path(__file__).parent
SIZES = range(1, 65)


def ttf_bytes():
    src = inspect.getsource(ImageFont.load_default)
    return base64.b64decode(re.search(r'b64decode\(b"""(.*?)"""', src, re.S).group(1))


def cmap(d):
    """Unicode code points of the face's format-4 (3,1) cmap subtable."""
    n = struct.unpack('>H', d[4:6])[0]
    tabs = {}
    for i in range(n):
        tag, _, off, ln = struct.unpack('>4sIII', d[12 + 16 * i:28 + 16 * i])
        tabs[tag] = off
    base = tabs[b'cmap']
    nt = struct.unpack('>H', d[base + 2:base + 4])[0]
    for i in range(nt):
        p, e, o = struct.unpack('>HHI', d[base + 4 + 8 * i:base + 12 + 8 * i])
        if (p, e) == (3, 1):
            sub = base + o
            break
    segx2 = struct.unpack('>H', d[sub + 6:sub + 8])[0]
    seg = segx2 // 2
    ends = struct.unpack(f'>{seg}H', d[sub + 14:sub + 14 + segx2])
    starts = struct.unpack(f'>{seg}H', d[sub + 16 + segx2:sub + 16 + 2 * segx2])
    deltas = struct.unpack(f'>{seg}h', d[sub + 16 + 2 * segx2:sub + 16 + 3 * segx2])
    roff_at = sub + 16 + 3 * segx2
    roffs = struct.unpack(f'>{seg}H', d[roff_at:roff_at + segx2])
    cps = {}
    for s in range(seg):
        for c in range(starts[s], ends[s] + 1):
            if c == 0xFFFF:
                continue
            if roffs[s] == 0:
                g = (c + deltas[s]) & 0xFFFF
            else:
                a = roff_at + 2 * s + roffs[s] + 2 * (c - starts[s])
                g = struct.unpack('>H', d[a:a + 2])[0]
                if g:
                    g = (g + deltas[s]) & 0xFFFF
            if g:
                cps[c] = g
    return cps


def bits(rows, w):
    out = bytearray()
    for row in rows:
        b = bytearray((w + 7) // 8)
        for x, on in enumerate(row):
            if on:
                b[x // 8] |= 0x80 >> (x % 8)
        out += b
    return bytes(out)


# FreeType, through the very library Pillow's _imagingft links against, for
# what Pillow's API does not expose: the mono bitmap's own left/top (which
# font_render positions glyphs by) and the outline's pixel cbox (which
# bounding_box_and_anchors sizes the mask by). Both are checked against
# Pillow's getbbox/getlength below.
FT_LOAD_DEFAULT, FT_LOAD_RENDER, FT_LOAD_TARGET_MONO = 0, 4, 2 << 16
FT_GLYPH_BBOX_PIXELS = 3


class FT_Generic(ctypes.Structure):
    _fields_ = [('data', ctypes.c_void_p), ('finalizer', ctypes.c_void_p)]


class FT_Vector(ctypes.Structure):
    _fields_ = [('x', ctypes.c_long), ('y', ctypes.c_long)]


class FT_BBox(ctypes.Structure):
    _fields_ = [('xMin', ctypes.c_long), ('yMin', ctypes.c_long),
                ('xMax', ctypes.c_long), ('yMax', ctypes.c_long)]


class FT_Bitmap(ctypes.Structure):
    _fields_ = [('rows', ctypes.c_uint), ('width', ctypes.c_uint), ('pitch', ctypes.c_int),
                ('buffer', ctypes.POINTER(ctypes.c_ubyte)), ('num_grays', ctypes.c_ushort),
                ('pixel_mode', ctypes.c_ubyte), ('palette_mode', ctypes.c_ubyte),
                ('palette', ctypes.c_void_p)]


class FT_GlyphSlotRec(ctypes.Structure):
    _fields_ = [('library', ctypes.c_void_p), ('face', ctypes.c_void_p), ('next', ctypes.c_void_p),
                ('glyph_index', ctypes.c_uint), ('generic', FT_Generic),
                ('metrics', ctypes.c_long * 8), ('linearHoriAdvance', ctypes.c_long),
                ('linearVertAdvance', ctypes.c_long), ('advance', FT_Vector),
                ('format', ctypes.c_uint), ('bitmap', FT_Bitmap),
                ('bitmap_left', ctypes.c_int), ('bitmap_top', ctypes.c_int)]


class FT_FaceRec(ctypes.Structure):
    _fields_ = [('num_faces', ctypes.c_long), ('face_index', ctypes.c_long),
                ('face_flags', ctypes.c_long), ('style_flags', ctypes.c_long),
                ('num_glyphs', ctypes.c_long), ('family_name', ctypes.c_char_p),
                ('style_name', ctypes.c_char_p), ('num_fixed_sizes', ctypes.c_int),
                ('available_sizes', ctypes.c_void_p), ('num_charmaps', ctypes.c_int),
                ('charmaps', ctypes.c_void_p), ('generic', FT_Generic), ('bbox', FT_BBox),
                ('units_per_EM', ctypes.c_ushort), ('ascender', ctypes.c_short),
                ('descender', ctypes.c_short), ('height', ctypes.c_short),
                ('max_advance_width', ctypes.c_short), ('max_advance_height', ctypes.c_short),
                ('underline_position', ctypes.c_short), ('underline_thickness', ctypes.c_short),
                ('glyph', ctypes.POINTER(FT_GlyphSlotRec))]


class FT_Size_RequestRec(ctypes.Structure):
    _fields_ = [('type', ctypes.c_int), ('width', ctypes.c_long), ('height', ctypes.c_long),
                ('horiResolution', ctypes.c_uint), ('vertResolution', ctypes.c_uint)]


def pillow_freetype():
    import PIL._imagingft as m
    for line in open('/proc/self/maps'):
        if 'libfreetype' in line:
            return ctypes.CDLL(line.split()[-1])
    return ctypes.CDLL(ctypes.util.find_library('freetype'))


class Face:
    def __init__(self, data):
        self.ft = pillow_freetype()
        self.lib = ctypes.c_void_p()
        assert self.ft.FT_Init_FreeType(ctypes.byref(self.lib)) == 0
        self.data = ctypes.create_string_buffer(data, len(data))
        self.face = ctypes.POINTER(FT_FaceRec)()
        assert self.ft.FT_New_Memory_Face(self.lib, self.data, ctypes.c_long(len(data)), ctypes.c_long(0),
                                          ctypes.byref(self.face)) == 0

    def size(self, px):
        # Pillow: FT_Request_Size, nominal, height = size * 64.
        req = FT_Size_RequestRec(0, 0, px * 64, 0, 0)
        assert self.ft.FT_Request_Size(self.face, ctypes.byref(req)) == 0

    def load(self, gid, flags):
        assert self.ft.FT_Load_Glyph(self.face, ctypes.c_uint(gid), ctypes.c_int(flags)) == 0
        return self.face.contents.glyph.contents

    def cbox(self, gid, flags):
        self.load(gid, flags)
        g = ctypes.c_void_p()
        assert self.ft.FT_Get_Glyph(self.face.contents.glyph, ctypes.byref(g)) == 0
        b = FT_BBox()
        self.ft.FT_Glyph_Get_CBox(g, ctypes.c_uint(FT_GLYPH_BBOX_PIXELS), ctypes.byref(b))
        self.ft.FT_Done_Glyph(g)
        return b.xMin, b.yMin, b.xMax, b.yMax


def pillow_bbox(cb, adv):
    """Pillow's getbbox(ch, anchor='ls') from one glyph's cbox and advance."""
    return min(0, cb[0]), -max(0, cb[3]), max(adv, cb[2]), -min(0, cb[1])


def font():
    data = ttf_bytes()
    cm = cmap(data)
    cps = sorted(cm)
    face = Face(data)
    out = bytearray(b'ASMFONT2')
    out += struct.pack('<H', len(cps))
    for c in cps:
        out += struct.pack('<I', c)
    out += struct.pack('<H', len(SIZES))
    for size in SIZES:
        f = ImageFont.load_default(size=size)
        face.size(size)
        asc, desc = f.getmetrics()
        out += struct.pack('<Hhh', size, asc, desc)
        for c in [0x4E00] + cps:  # U+4E00 is not in the face: glyph 0
            ch, gid = chr(c), cm.get(c, 0)
            for mode, flags in (('', FT_LOAD_DEFAULT), ('1', FT_LOAD_TARGET_MONO)):
                cb = face.cbox(gid, flags)
                slot = face.load(gid, flags)
                adv = slot.advance.x
                assert adv % 64 == 0 and adv / 64 == f.getlength(ch, mode=mode), (size, c, mode)
                assert pillow_bbox(cb, adv // 64) == f.getbbox(ch, mode=mode, anchor='ls'), (size, c, mode)
                out += struct.pack('<h4h', adv // 64, *cb)
            slot = face.load(gid, FT_LOAD_TARGET_MONO | FT_LOAD_RENDER)
            bm = slot.bitmap
            assert bm.pixel_mode == 1  # FT_PIXEL_MODE_MONO
            rows = [[(bm.buffer[y * bm.pitch + x // 8] >> (7 - x % 8)) & 1 for x in range(bm.width)]
                    for y in range(bm.rows)]
            out += struct.pack('<hhHH', slot.bitmap_left, slot.bitmap_top, bm.width, bm.rows)
            out += bits(rows, bm.width)
    (OUT / 'font.bin.gz').write_bytes(gzip.compress(bytes(out), mtime=0))
    print('font:', len(cps), 'chars,', len(SIZES), 'sizes')


def capture(fn, at):
    """(set, cleared) pixel sets of fn(draw, x, y) relative to (x, y)."""
    res = []
    for bg in (0, 1):
        img = Image.new('1', (160, 160), bg)
        fn(ImageDraw.Draw(img), *at)
        px = img.load()
        res.append({(x - at[0], y - at[1]) for x in range(160) for y in range(160)
                    if (px[x, y] != 0) != bool(bg) and bool(px[x, y]) == (bg == 0)})
    return res[0], res[1]


def stamp(key, fn):
    a = capture(fn, (60, 60))
    for at in ((61, 60), (60, 63), (77, 41), (43, 80)):
        assert capture(fn, at) == a, (key, at)
    st, cl = a
    allp = st | cl
    if not allp:
        return struct.pack('<H', len(key)) + key.encode() + struct.pack('<hhHH', 0, 0, 0, 0)
    x0 = min(p[0] for p in allp); y0 = min(p[1] for p in allp)
    w = max(p[0] for p in allp) - x0 + 1; h = max(p[1] for p in allp) - y0 + 1
    grid = lambda s: [[(x + x0, y + y0) in s for x in range(w)] for y in range(h)]
    return (struct.pack('<H', len(key)) + key.encode() + struct.pack('<hhHH', x0, y0, w, h)
            + bits(grid(st), w) + bits(grid(cl), w))


def stamps():
    items = []
    for fill_h in range(9):
        pct = next(p for p in range(101) if int(8 * p / 100) == fill_h)
        for bolt in (0, 1):
            items.append(stamp(f'battery:{fill_h}:{bolt}', lambda d, x, y: OledRenderer._draw_battery_icon(
                None, d, x, y, pct, bool(bolt), True)))
    for h in range(8, 31):
        for muted in (0, 1):
            items.append(stamp(f'mic:{h}:{muted}', lambda d, x, y: OledRenderer._draw_mic_icon(
                d, x, y, h, bool(muted))))
    for icon in range(6):
        items.append(stamp(f'weather:{icon}', lambda d, x, y: OledRenderer._draw_weather_icon_id(
            OledRenderer, d, x, y, icon)))
    out = b'ASMSTMP1' + struct.pack('<H', len(items)) + b''.join(items)
    (OUT / 'stamps.bin.gz').write_bytes(gzip.compress(out, mtime=0))
    print('stamps:', len(items))


if __name__ == '__main__':
    font()
    stamps()
