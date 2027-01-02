//! What Pillow drew with, recorded (the Go's assets/gen_assets.py): every
//! glyph of its default face as FreeType rendered it at sizes 1 to 64, and
//! the icons. Laying the glyphs out as Pillow does gives the same pixels.

use std::collections::HashMap;
use std::io::Read;
use std::sync::LazyLock;

/// A bitmap inside an asset: rows of MSB-first bits, each padded to a byte.
#[derive(Clone, Copy)]
pub(crate) struct Bits {
    data: &'static [u8],
    pub w: i32,
    pub h: i32,
}

impl Bits {
    /// The set pixels.
    pub fn pixels(self) -> impl Iterator<Item = (i32, i32)> {
        let on = move |x: i32, y: i32| self.data[(y * ((self.w + 7) / 8) + x / 8) as usize] & (0x80 >> (x % 8)) != 0;
        (0..self.h).flat_map(move |y| (0..self.w).filter(move |x| on(*x, y)).map(move |x| (x, y)))
    }
}

/// Reads the embedded assets, which are what they are: no input reaches it.
struct Reader(&'static [u8]);

impl Reader {
    fn open(gz: &'static [u8], magic: &[u8]) -> Reader {
        let mut raw = Vec::new();
        flate2::read::GzDecoder::new(gz).read_to_end(&mut raw).expect("embedded asset");
        let mut r = Reader(raw.leak());
        assert_eq!(r.next(8), magic, "embedded asset");
        r
    }
    fn next(&mut self, n: usize) -> &'static [u8] {
        let (head, rest) = self.0.split_at(n);
        self.0 = rest;
        head
    }
    fn u16(&mut self) -> usize {
        let b = self.next(2);
        usize::from(u16::from_le_bytes([b[0], b[1]]))
    }
    fn i16(&mut self) -> i32 {
        i32::from(self.u16() as u16 as i16)
    }
    fn char(&mut self) -> char {
        let b = self.next(4);
        char::from_u32(u32::from_le_bytes([b[0], b[1], b[2], b[3]])).expect("embedded asset")
    }
    fn bits(&mut self, w: usize, h: usize) -> Bits {
        Bits { data: self.next(w.div_ceil(8) * h), w: w as i32, h: h as i32 }
    }
}

/// A glyph's advance and pixel box (y up) in one of FreeType's modes.
#[derive(Clone, Copy)]
pub(crate) struct Metric {
    pub adv: i32,
    x_min: i32,
    y_min: i32,
    x_max: i32,
    y_max: i32,
}

pub(crate) struct Glyph {
    /// What Pillow measures with.
    measured: Metric,
    /// What it draws with on a black and white image.
    pub drawn: Metric,
    pub left: i32,
    pub top: i32,
    pub bits: Bits,
}

/// The box of a text, from the point it is drawn at.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct Extent {
    pub x: i32,
    pub y: i32,
    pub w: i32,
    pub h: i32,
}

pub(crate) struct Font {
    ascent: i32,
    glyphs: HashMap<char, Glyph>,
    notdef: Glyph,
}

static FONTS: LazyLock<Vec<Font>> = LazyLock::new(|| {
    let mut r = Reader::open(include_bytes!("../assets/font.bin.gz"), b"ASMFONT2");
    let n = r.u16();
    let chars: Vec<char> = (0..n).map(|_| r.char()).collect();
    let sizes = r.u16();
    (1..=sizes)
        .map(|size| {
            assert_eq!(r.u16(), size, "embedded asset");
            let ascent = r.i16();
            let _descent = r.i16();
            let notdef = glyph(&mut r);
            Font { ascent, notdef, glyphs: chars.iter().map(|c| (*c, glyph(&mut r))).collect() }
        })
        .collect()
});

fn glyph(r: &mut Reader) -> Glyph {
    let mut metric =
        || Metric { adv: r.i16(), x_min: r.i16(), y_min: r.i16(), x_max: r.i16(), y_max: r.i16() };
    let (measured, drawn) = (metric(), metric());
    let (left, top, w, h) = (r.i16(), r.i16(), r.u16(), r.u16());
    Glyph { measured, drawn, left, top, bits: r.bits(w, h) }
}

impl Font {
    /// The face at `size`, or the nearest there is.
    pub fn load(size: i32) -> &'static Font {
        &FONTS[size.clamp(1, FONTS.len() as i32) as usize - 1]
    }

    pub fn glyph(&self, c: char) -> &Glyph {
        self.glyphs.get(&c).unwrap_or(&self.notdef)
    }

    /// How far a text advances.
    pub fn length(&self, text: &str) -> i32 {
        text.chars().map(|c| self.glyph(c).measured.adv).sum()
    }

    fn extent(&self, text: &str, metric: fn(&Glyph) -> &Metric) -> Extent {
        let (mut pos, mut x_min, mut x_max, mut y_min, mut y_max) = (0, 0, 0, 0, 0);
        for c in text.chars() {
            let g = metric(self.glyph(c));
            x_min = x_min.min(g.x_min + pos);
            x_max = x_max.max(g.x_max + pos).max(pos + g.adv);
            y_min = y_min.min(g.y_min);
            y_max = y_max.max(g.y_max);
            pos += g.adv;
        }
        let ascent = if text.is_empty() { 0 } else { self.ascent };
        Extent { x: x_min, y: ascent - y_max, w: x_max - x_min, h: y_max - y_min }
    }

    pub fn measured(&self, text: &str) -> Extent {
        self.extent(text, |g| &g.measured)
    }

    pub fn drawn(&self, text: &str) -> Extent {
        self.extent(text, |g| &g.drawn)
    }
}

/// An icon: the pixels it sets and the ones it clears, from its (x, y).
pub(crate) struct Stamp {
    pub x: i32,
    pub y: i32,
    pub set: Bits,
    pub clear: Bits,
}

static STAMPS: LazyLock<HashMap<&'static [u8], Stamp>> = LazyLock::new(|| {
    let mut r = Reader::open(include_bytes!("../assets/stamps.bin.gz"), b"ASMSTMP1");
    (0..r.u16())
        .map(|_| {
            let len = r.u16();
            let key = r.next(len);
            let (x, y, w, h) = (r.i16(), r.i16(), r.u16(), r.u16());
            (key, Stamp { x, y, set: r.bits(w, h), clear: r.bits(w, h) })
        })
        .collect()
});

pub(crate) fn stamp(key: &str) -> Option<&'static Stamp> {
    STAMPS.get(key.as_bytes())
}
