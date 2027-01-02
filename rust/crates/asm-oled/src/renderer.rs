//! Draws the status screen exactly as the Python did with Pillow.

use crate::WeatherData;
use crate::canvas::Canvas;
use crate::font::Font;

const ICON_SIZE: i32 = 20;
const SIDE_GAP: i32 = 4;
/// City names.
const SMALL: i32 = 10;

/// The text size of each element, as set.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct FontSizes {
    pub time: i32,
    pub battery: i32,
    pub mic: i32,
    pub profile: i32,
    pub eq: i32,
    pub eq_chat: i32,
    pub media: i32,
    pub spare_battery: i32,
    pub anc: i32,
    pub sonar_mode: i32,
    pub weather_temp: i32,
}

impl FontSizes {
    /// Within what the screen can show. The microphone goes by the time's.
    fn clamped(&self) -> FontSizes {
        FontSizes {
            time: clamp(self.time),
            battery: clamp(self.battery),
            mic: self.mic,
            profile: clamp(self.profile),
            eq: clamp(self.eq),
            eq_chat: clamp(self.eq_chat),
            media: clamp(self.media),
            spare_battery: clamp(self.spare_battery),
            anc: clamp(self.anc),
            sonar_mode: clamp(self.sonar_mode),
            weather_temp: clamp(self.weather_temp),
        }
    }
}

fn clamp(size: i32) -> i32 {
    size.clamp(7, 30)
}

/// How far each marquee line has moved left.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub(crate) struct Offsets {
    pub eq: i32,
    pub profile: i32,
    pub eq_chat: i32,
    pub media: i32,
}

/// Everything the status screen shows.
#[derive(Clone, Debug, PartialEq)]
pub(crate) struct Status {
    /// Below 0: unknown.
    pub battery_percent: i32,
    pub charging: bool,
    pub time: String,
    pub active_profile: String,
    pub connected: bool,
    pub blink: bool,
    pub eq_preset: String,
    pub eq_label: String,
    pub weather: Option<WeatherData>,
    pub show_time: bool,
    pub show_battery: bool,
    pub show_profile: bool,
    pub show_eq: bool,
    pub show_mic_status: bool,
    pub show_sonar_mode: bool,
    pub show_eq_chat: bool,
    pub show_weather_city: bool,
    pub mic_status: String,
    /// Sonar plays, not the headset's own equalizer.
    pub sonar: bool,
    pub eq_chat_preset: String,
    pub show_media: bool,
    pub now_playing: String,
    pub display_order: Vec<String>,
    pub fonts: FontSizes,
    pub offsets: Offsets,
    pub show_spare_battery: bool,
    /// Below 0: none.
    pub spare_battery_percent: i32,
    pub show_anc: bool,
    pub anc_mode: String,
}

#[derive(Clone, Copy)]
enum Anc {
    On,
    Off,
    Transparency,
}

impl Anc {
    fn parse(mode: &str) -> Option<Anc> {
        match mode.trim().to_lowercase().as_str() {
            "on" => Some(Anc::On),
            "transparent" | "transparency" => Some(Anc::Transparency),
            "off" => Some(Anc::Off),
            _ => None,
        }
    }
    fn label(self) -> &'static str {
        match self {
            Anc::On => "ANC: On",
            Anc::Off => "ANC: Off",
            Anc::Transparency => "ANC: Transparency",
        }
    }
    fn short_label(self) -> &'static str {
        match self {
            Anc::On => "ANC on",
            Anc::Off => "ANC off",
            Anc::Transparency => "Transp.",
        }
    }
}

/// The station reports an empty charging slot as 0.
fn spare_text(percent: i32) -> String {
    if percent == 0 { "--".into() } else { format!("{percent}%") }
}

/// The columns a text takes, up to its last lit pixel.
fn text_width(f: &Font, text: &str) -> i32 {
    let estimate = f.length(text) + 32;
    let area = f.measured(text);
    let mut c = Canvas::new(estimate, area.y + area.h + 2);
    c.text(0, 0, text, f);
    c.lit_width().unwrap_or(estimate)
}

/// The width of a line drawn in a font of `size`.
pub(crate) fn line_width(text: &str, size: i32) -> i32 {
    text_width(Font::load(clamp(size)), text)
}

pub(crate) fn eq_line(label: &str, preset: &str) -> String {
    format!("{label}: {preset}")
}

pub(crate) fn profile_line(profile: &str) -> String {
    format!("Profile: {profile}")
}

pub(crate) fn eq_chat_line(preset: &str) -> String {
    format!("Chat: {preset}")
}

/// The spare battery, lying on its side; returns its width.
fn draw_spare_battery(c: &mut Canvas, x: i32, y: i32, height: i32, percent: i32) -> i32 {
    let h = height.max(5);
    let w = h * 2;
    c.fill(x, y, x + w - 1, y + h - 1, true);
    c.fill(x + 1, y + 1, x + w - 2, y + h - 2, false);
    c.fill(x + w, y + h / 4, x + w + 1, y + h - 1 - h / 4, true);
    let filled = (w - 4) * percent.clamp(0, 100) / 100;
    c.fill(x + 2, y + 2, x + 1 + filled, y + h - 3, true);
    w + 2
}

/// What stands to the right of the weather when there is room, instead of
/// taking a row of its own.
struct SideItem {
    spare: bool,
    text: String,
    w: i32,
    h: i32,
    top: i32,
}

fn stack_height(items: &[SideItem]) -> i32 {
    items.iter().map(|i| i.h).sum::<i32>() + SIDE_GAP * (items.len() as i32 - 1)
}

fn side_battery_height(glyph_height: i32) -> i32 {
    (glyph_height - 2).max(5)
}

/// Which elements get a row of their own, and the ones beside the weather.
struct Arrangement {
    fonts: FontSizes,
    side: Vec<SideItem>,
    spare_row: bool,
    anc_row: Option<Anc>,
}

pub(crate) struct Renderer {
    pub width: i32,
    pub height: i32,
}

impl Renderer {
    fn side_items(&self, s: &Status, fonts: &FontSizes, spare: bool, anc: Option<Anc>) -> Vec<SideItem> {
        let Some(w) = &s.weather else { return Vec::new() };
        if !s.display_order.iter().any(|e| e == "weather") || (s.show_weather_city && !w.city.is_empty()) {
            return Vec::new();
        }
        let mut items = Vec::new();
        if spare {
            let f = Font::load(fonts.spare_battery);
            let (text, digit) = (spare_text(s.spare_battery_percent), f.measured("0"));
            let icon = side_battery_height(digit.h) * 2 + 2;
            items.push(SideItem { spare: true, w: icon + 3 + text_width(f, &text), text, h: digit.h, top: digit.y });
        }
        if let Some(anc) = anc {
            let f = Font::load(fonts.anc);
            let (text, letter) = (anc.short_label().to_string(), f.measured("A"));
            items.push(SideItem { spare: false, w: text_width(f, &text), text, h: letter.h, top: letter.y });
        }
        let left = ICON_SIZE + 4 + Font::load(fonts.weather_temp).length(&w.temp_text());
        let widest = items.iter().map(|i| i.w).max().unwrap_or(0);
        if left + 4 + widest > self.width - 1 || stack_height(&items) > ICON_SIZE.max(fonts.weather_temp) {
            return Vec::new();
        }
        items
    }

    fn arrange(&self, s: &Status) -> Arrangement {
        let fonts = s.fonts.clamped();
        let spare = s.show_spare_battery && s.spare_battery_percent >= 0;
        let anc = Anc::parse(&s.anc_mode).filter(|_| s.show_anc);
        let side = self.side_items(s, &fonts, spare, anc);
        Arrangement {
            spare_row: spare && !side.iter().any(|i| i.spare),
            anc_row: anc.filter(|_| side.iter().all(|i| i.spare)),
            fonts,
            side,
        }
    }

    /// Draws everything at its natural height, which may be more than the
    /// screen's. Also returns the height of the header, which does not scroll.
    pub fn draw(&self, s: &Status) -> (Canvas, i32) {
        let a = self.arrange(s);
        let mut c = Canvas::new(self.width, self.height.max(self.natural_height(s, &a)));
        let header = if s.show_time || s.show_battery { self.draw_header(&mut c, s, &a.fonts) } else { 0 };
        let mut y = header.max(1);
        let row = |c: &mut Canvas, y: &mut i32, offset: i32, text: &str, size: i32| {
            c.text(1 - offset, *y, text, Font::load(size));
            *y += size + 3;
        };
        for element in &s.display_order {
            match element.as_str() {
                "profile" if s.show_profile => {
                    row(&mut c, &mut y, s.offsets.profile, &profile_line(&s.active_profile), a.fonts.profile);
                }
                "eq" if s.show_eq && !s.eq_preset.is_empty() => {
                    row(&mut c, &mut y, s.offsets.eq, &eq_line(&s.eq_label, &s.eq_preset), a.fonts.eq);
                }
                "eq_chat" if s.show_eq_chat && !s.eq_chat_preset.is_empty() => {
                    row(&mut c, &mut y, s.offsets.eq_chat, &eq_chat_line(&s.eq_chat_preset), a.fonts.eq_chat);
                }
                "media" if s.show_media && !s.now_playing.is_empty() => {
                    row(&mut c, &mut y, s.offsets.media, &s.now_playing, a.fonts.media);
                }
                "weather" => {
                    if let Some(w) = &s.weather {
                        self.draw_weather(&mut c, y + 2, s, w, &a);
                        y += self.weather_height(w, s.show_weather_city, a.fonts.weather_temp);
                    }
                }
                "spare_battery" if a.spare_row => {
                    let (f, size) = (Font::load(a.fonts.spare_battery), a.fonts.spare_battery);
                    let label = "Spare:";
                    let x = 1 + f.length(label) + 4;
                    c.text(1, y, label, f);
                    let icon = draw_spare_battery(&mut c, x, y + 1, size - 1, s.spare_battery_percent);
                    c.text(x + icon + 4, y, &spare_text(s.spare_battery_percent), f);
                    y += size + 3;
                }
                "anc" => {
                    if let Some(anc) = a.anc_row {
                        row(&mut c, &mut y, 0, anc.label(), a.fonts.anc);
                    }
                }
                _ => {}
            }
        }
        (c, header)
    }

    /// The time, microphone, equalizer badge and battery; returns where the
    /// rest starts.
    fn draw_header(&self, c: &mut Canvas, s: &Status, fonts: &FontSizes) -> i32 {
        let y = 1;
        let centred = |size: i32| y + ((fonts.time - size).div_euclid(2)).max(0);
        let mut right = self.width;
        if s.show_battery {
            let f = Font::load(fonts.battery);
            if s.connected {
                let label = if s.battery_percent >= 0 { format!("{}%", s.battery_percent) } else { "?%".into() };
                let icon = 10;
                right = self.width - icon - f.length(&label) - 4;
                let filled = 8 * s.battery_percent.clamp(0, 100) / 100;
                let bolt = u8::from(s.charging && s.blink);
                c.stamp(&format!("battery:{filled}:{bolt}"), right, centred(14));
                c.text(right + icon, centred(fonts.battery), &label, f);
            } else {
                right = self.width - f.length("Offline") - 2;
                c.text(right, y, "Offline", f);
            }
        }
        let height = if s.show_time {
            let f = Font::load(fonts.time);
            let time_width = f.length(&s.time);
            if s.show_mic_status && !s.mic_status.is_empty() {
                let size = fonts.mic.min(fonts.time).max(6);
                let x = right - (size * 57 / 100).max(4) - 5;
                if x >= time_width + 8 {
                    let muted = u8::from(s.mic_status == "muted");
                    c.stamp(&format!("mic:{}:{muted}", size.max(8)), x, centred(size));
                    right = x;
                }
            }
            c.text(1, y - 1, &s.time, f);
            if s.show_sonar_mode {
                let size = fonts.sonar_mode.min(fonts.time);
                let x = 1 + time_width + 10;
                if x + size + 4 <= right {
                    let letter = if s.sonar { "S" } else { "C" };
                    // Bold, by drawing it four times.
                    for (dx, dy) in [(0, 0), (1, 0), (0, 1), (1, 1)] {
                        c.text(x + dx, centred(size) - 1 + dy, letter, Font::load(size));
                    }
                }
            }
            fonts.time
        } else {
            fonts.battery
        };
        let line = y + height + 2;
        c.fill(0, line, self.width - 1, line, true);
        line + 3
    }

    fn draw_weather(&self, c: &mut Canvas, y: i32, s: &Status, w: &WeatherData, a: &Arrangement) {
        let size = a.fonts.weather_temp;
        let f = Font::load(size);
        let icon_height = ICON_SIZE.max(size);
        c.stamp(&format!("weather:{}", w.icon_id), 1, y + (icon_height - ICON_SIZE) / 2);
        let (temp, x) = (w.temp_text(), ICON_SIZE + 4);
        c.text(x, y, &temp, f);
        if s.show_weather_city && !w.city.is_empty() {
            let (cx, cy) =
                if self.city_below(w, f) { (x, y + size + 2) } else { (x + f.length(&temp) + 4, y + size - 8) };
            c.text(cx, cy, &short_city(w), Font::load(SMALL));
        }
        let mut y = y + ((icon_height - stack_height(&a.side)).div_euclid(2)).max(0);
        for item in &a.side {
            let mut x = self.width - 1 - item.w;
            let mut size = a.fonts.anc;
            if item.spare {
                let h = side_battery_height(item.h);
                x += 3 + draw_spare_battery(c, x, y + (item.h - h).div_euclid(2), h, s.spare_battery_percent);
                size = a.fonts.spare_battery;
            }
            c.text(x, y - item.top, &item.text, Font::load(size));
            y += item.h + SIDE_GAP;
        }
    }

    /// Whether the city does not fit next to the temperature.
    fn city_below(&self, w: &WeatherData, temp_font: &Font) -> bool {
        let x = ICON_SIZE + 4 + temp_font.length(&w.temp_text()) + 4;
        x + Font::load(SMALL).length(&short_city(w)) > self.width
    }

    fn weather_height(&self, w: &WeatherData, show_city: bool, size: i32) -> i32 {
        let row = ICON_SIZE.max(size);
        let city = match show_city && !w.city.is_empty() {
            false => 0,
            true if self.city_below(w, Font::load(size)) => size + 2 + SMALL + 2,
            true => size - 8 + SMALL + 2,
        };
        2 + row.max(city) + 1
    }

    fn natural_height(&self, s: &Status, a: &Arrangement) -> i32 {
        let header = match (s.show_time, s.show_battery) {
            (true, _) => a.fonts.time + 5,
            (_, true) => a.fonts.battery + 5,
            _ => 0,
        };
        let height = |element: &String| match element.as_str() {
            "profile" if s.show_profile => a.fonts.profile + 3,
            // Room is kept even without a preset to show.
            "eq" if s.show_eq => a.fonts.eq + 3,
            "eq_chat" if s.show_eq_chat && !s.eq_chat_preset.is_empty() => a.fonts.eq_chat + 3,
            "media" if s.show_media && !s.now_playing.is_empty() => a.fonts.media + 3,
            "weather" => {
                s.weather.as_ref().map_or(0, |w| self.weather_height(w, s.show_weather_city, a.fonts.weather_temp))
            }
            "spare_battery" if a.spare_row => a.fonts.spare_battery + 3,
            "anc" if a.anc_row.is_some() => a.fonts.anc + 3,
            _ => 0,
        };
        1 + header + s.display_order.iter().map(height).sum::<i32>()
    }

    /// "ASM" over "By Loteran", as frame bytes.
    pub fn splash(&self) -> Vec<u8> {
        let mut c = Canvas::new(self.width, self.height);
        let (f, by) = (Font::load(16), "By Loteran");
        let by_y = self.height - 18;
        c.text(self.width - f.length(by) - 2, by_y, by, f);
        let room = by_y - 4;
        let size = (room - 2).max(8);
        let f = Font::load(size);
        let x = (self.width - f.length("ASM")).div_euclid(2);
        let y = ((room - size).div_euclid(2) + 2).max(0);
        c.text(x, y, "ASM", f);
        c.text(x + 1, y, "ASM", f);
        c.bytes()
    }

    /// The part of `image` on the screen, as frame bytes: everything moved
    /// left by `dx`, what is below the header up by `scroll`.
    pub fn crop(&self, image: &Canvas, scroll: i32, header: i32, dx: i32) -> Vec<u8> {
        image.view(self.width, self.height, |x, y| (x + dx, if y < header { y } else { y + scroll }))
    }
}

fn short_city(w: &WeatherData) -> String {
    w.city.chars().take(10).collect()
}
