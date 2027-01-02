use crate::font::{Font, stamp};

/// A black and white image that draws like Pillow's.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct Canvas {
    pub w: i32,
    pub h: i32,
    pixels: Vec<bool>,
}

impl Canvas {
    pub fn new(w: i32, h: i32) -> Canvas {
        let (w, h) = (w.max(0), h.max(0));
        Canvas { w, h, pixels: vec![false; w as usize * h as usize] }
    }

    fn index(&self, x: i32, y: i32) -> Option<usize> {
        ((0..self.w).contains(&x) && (0..self.h).contains(&y)).then(|| y as usize * self.w as usize + x as usize)
    }

    fn set(&mut self, x: i32, y: i32, on: bool) {
        if let Some(i) = self.index(x, y) {
            self.pixels[i] = on;
        }
    }

    /// Black outside the image.
    pub fn at(&self, x: i32, y: i32) -> bool {
        self.index(x, y).is_some_and(|i| self.pixels[i])
    }

    pub fn text(&mut self, x: i32, y: i32, text: &str, f: &Font) {
        let a = f.drawn("A");
        let spacing = a.y + a.h + 4;
        for (line, y) in text.split('\n').zip((y..).step_by(spacing.max(1) as usize)) {
            self.line(x, y, line, f);
        }
    }

    fn line(&mut self, x: i32, y: i32, text: &str, f: &Font) {
        let area = f.drawn(text);
        let (mut pos, mut left, mut top) = (0, 0, 0);
        for g in text.chars().map(|c| f.glyph(c)) {
            left = left.min(g.left + pos);
            top = top.max(g.top);
            pos += g.drawn.adv;
        }
        let mut pos = -left;
        for g in text.chars().map(|c| f.glyph(c)) {
            for (px, py) in g.bits.pixels() {
                let (mx, my) = (pos + g.left + px, top - g.top + py);
                if (0..area.w).contains(&mx) && (0..area.h).contains(&my) {
                    self.set(x + area.x + mx, y + area.y + my, true);
                }
            }
            pos += g.drawn.adv;
        }
    }

    /// The corners are included.
    pub fn fill(&mut self, x0: i32, y0: i32, x1: i32, y1: i32, on: bool) {
        for y in y0..=y1 {
            for x in x0..=x1 {
                self.set(x, y, on);
            }
        }
    }

    pub fn stamp(&mut self, key: &str, x: i32, y: i32) {
        let Some(s) = stamp(key) else { return };
        for (bits, on) in [(s.clear, false), (s.set, true)] {
            for (px, py) in bits.pixels() {
                self.set(x + s.x + px, y + s.y + py, on);
            }
        }
    }

    /// One past the last column with a lit pixel.
    pub fn lit_width(&self) -> Option<i32> {
        (0..self.w).rev().find(|x| (0..self.h).any(|y| self.at(*x, y))).map(|x| x + 1)
    }

    /// Rows MSB first, each padded to a byte.
    pub fn bytes(&self) -> Vec<u8> {
        self.view(self.w, self.h, |x, y| (x, y))
    }

    /// The bytes of a `w` x `h` image whose pixels are this one's at `from`.
    pub fn view(&self, w: i32, h: i32, from: impl Fn(i32, i32) -> (i32, i32)) -> Vec<u8> {
        let stride = (w as usize).div_ceil(8);
        let mut out = vec![0; stride * h as usize];
        for y in 0..h {
            for x in 0..w {
                let (sx, sy) = from(x, y);
                if self.at(sx, sy) {
                    out[y as usize * stride + x as usize / 8] |= 0x80 >> (x % 8);
                }
            }
        }
        out
    }
}
