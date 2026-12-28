use crate::Config;

pub const CMD_SCREEN: u8 = 0x93;
pub const CMD_BRIGHTNESS: u8 = 0x85;
pub const CMD_RETURN_UI: u8 = 0x95;
const MAX_BRIGHTNESS: i64 = 10;
/// Columns one Nova frame report carries.
const MAX_STRIP_WIDTH: i32 = 64;

const SIBERIA_WRITE_MODE: u8 = 0xD0;
const SIBERIA_WRITE_OFFSET: u8 = 0xD1;
const SIBERIA_DISPLAY: u8 = 0xD2;
const SIBERIA_CHECK_BYTE: u8 = 0xAA;

#[derive(Clone, Copy)]
enum Layout {
    Columns,
    Rows,
    Pages,
}

#[derive(Clone, Copy)]
enum Family {
    /// Strips of columns, LSB on top.
    Nova,
    /// One frame, turned by 90 degrees.
    NovaRotated,
    /// Arctis Pro Wireless: whole frames, after a preamble.
    Siberia { layout: Layout, lsb: bool },
}

/// Builds the reports of one family of screens: the report id first, except
/// for the devices that take unnumbered ones.
pub(crate) struct Protocol {
    family: Family,
    report_id: u8,
    pub width: i32,
    pub height: i32,
    frame_size: usize,
    control_size: usize,
    min_brightness: i64,
    y_offset: u8,
}

/// Whether a pixel of a packed row-major image is lit.
fn lit(pixels: &[u8], width: i32, x: i32, y: i32) -> bool {
    let i = y as usize * (width as usize).div_ceil(8) + x as usize / 8;
    pixels.get(i).is_some_and(|b| b & (0x80 >> (x % 8)) != 0)
}

impl Protocol {
    pub fn new(c: &Config) -> Result<Protocol, String> {
        let family = if c.protocol == "siberia_840" {
            let (layout, lsb) = match c.packing.as_str() {
                "column_msb" => (Layout::Columns, false),
                "column_lsb" => (Layout::Columns, true),
                "row_msb" => (Layout::Rows, false),
                "row_lsb" => (Layout::Rows, true),
                "page_lsb" => (Layout::Pages, true),
                other => return Err(format!("Unknown OLED packing '{other}'")),
            };
            Family::Siberia { layout, lsb }
        } else if c.transpose {
            Family::NovaRotated
        } else {
            Family::Nova
        };
        Ok(Protocol {
            family,
            report_id: c.report_id,
            width: c.width,
            height: c.height,
            frame_size: c.frame_report_size,
            control_size: c.control_report_size,
            min_brightness: c.min_brightness,
            y_offset: c.y_offset,
        })
    }

    fn packet(&self, header: &[u8], body: &[u8], size: usize) -> Vec<u8> {
        let mut p = [&[self.report_id], header, body].concat();
        p.resize(size, 0);
        if self.report_id == 0 && !p.is_empty() {
            p.remove(0);
        }
        p
    }

    /// The reports that show a frame of row-major, MSB-first pixels.
    pub fn frame(&self, pixels: &[u8]) -> Vec<Vec<u8>> {
        let (width, height) = (self.width, self.height);
        let pages = (height as usize).div_ceil(8);
        let all = |x0: i32, columns: i32| {
            (0..height).flat_map(move |y| (x0..x0 + columns).map(move |x| (x, y))).filter(|(x, y)| lit(pixels, width, *x, *y))
        };
        match self.family {
            Family::Nova => (0..width)
                .step_by(MAX_STRIP_WIDTH as usize)
                .map(|x0| {
                    let columns = MAX_STRIP_WIDTH.min(width - x0);
                    let mut body = vec![0; columns as usize * pages];
                    for (x, y) in all(x0, columns) {
                        body[(x - x0) as usize * pages + y as usize / 8] |= 1 << (y % 8);
                    }
                    let header = [CMD_SCREEN, x0 as u8, self.y_offset, columns as u8, (pages * 8) as u8];
                    self.packet(&header, &body, self.frame_size)
                })
                .collect(),
            Family::NovaRotated => {
                let mut body = vec![0; width as usize * pages];
                for (x, y) in all(0, width) {
                    let from_bottom = (height - 1 - y) as usize;
                    body[x as usize * pages + from_bottom / 8] |= 1 << (from_bottom % 8);
                }
                vec![self.packet(&[CMD_SCREEN, 0, 0, height as u8, width as u8], &body, self.frame_size)]
            }
            Family::Siberia { layout, lsb } => {
                let stride = (width as usize).div_ceil(8);
                let size = if matches!(layout, Layout::Rows) { stride * height as usize } else { width as usize * pages };
                let mut body = vec![0; size];
                for (x, y) in all(0, width) {
                    let (x, y) = (x as usize, y as usize);
                    let (i, bit) = match layout {
                        Layout::Pages => (y / 8 * width as usize + x, y % 8),
                        Layout::Columns => (x * pages + y / 8, y % 8),
                        Layout::Rows => (y * stride + x / 8, x % 8),
                    };
                    body[i] |= if lsb { 1 << bit } else { 0x80 >> bit };
                }
                vec![self.packet(&[SIBERIA_DISPLAY, 0], &body, self.frame_size)]
            }
        }
    }

    pub fn blank_frame(&self) -> Vec<Vec<u8>> {
        self.frame(&[])
    }

    pub fn brightness(&self, level: i64) -> Vec<u8> {
        let level = level.min(MAX_BRIGHTNESS).max(self.min_brightness) as u8;
        match self.family {
            Family::Siberia { .. } => {
                self.packet(&[CMD_BRIGHTNESS, SIBERIA_CHECK_BYTE, level], &[], self.control_size)
            }
            _ => self.packet(&[CMD_BRIGHTNESS, level], &[], self.control_size),
        }
    }

    /// Gives the screen back to the firmware.
    pub fn return_to_ui(&self) -> Vec<u8> {
        let command = if let Family::Siberia { .. } = self.family { SIBERIA_WRITE_MODE } else { CMD_RETURN_UI };
        self.packet(&[command], &[], self.control_size)
    }

    /// What has to be sent before a frame, every so often.
    pub fn preamble(&self) -> Vec<Vec<u8>> {
        match self.family {
            Family::Siberia { .. } => [[SIBERIA_WRITE_MODE, 0x01, 0x0F], [SIBERIA_WRITE_OFFSET, 0x00, 0x10]]
                .iter()
                .map(|command| self.packet(command, &[], self.control_size))
                .collect(),
            _ => Vec::new(),
        }
    }

    /// Whether brightness 0 is dark; a blank frame has to do otherwise.
    pub fn can_go_dark(&self) -> bool {
        self.min_brightness == 0
    }
}
