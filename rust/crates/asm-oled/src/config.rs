use asm_base::Value;
use asm_profile::Profile;

/// A device profile's `oled:` block.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Config {
    pub interface: i64,
    /// 0: the device takes unnumbered reports.
    pub report_id: u8,
    /// Frames go as feature reports, not output ones.
    pub feature: bool,
    pub width: i32,
    pub height: i32,
    pub frame_report_size: usize,
    pub control_report_size: usize,
    /// Above 0 the panel cannot be switched off by its brightness.
    pub min_brightness: i64,
    pub y_offset: u8,
    pub reload_on_exit: bool,
    pub transpose: bool,
    pub protocol: String,
    pub packing: String,
    /// The firmware takes the panel back unless it keeps being written to.
    pub keepalive: bool,
}

impl Default for Config {
    /// The Nova Pro Wireless.
    fn default() -> Self {
        Config {
            interface: 4,
            report_id: 6,
            feature: true,
            width: 128,
            height: 64,
            frame_report_size: 1024,
            control_report_size: 64,
            min_brightness: 0,
            y_offset: 0,
            reload_on_exit: false,
            transpose: false,
            protocol: "nova".into(),
            packing: "column_msb".into(),
            keepalive: true,
        }
    }
}

/// `block[key]` within `min..=max`, else `default` when it is not there.
fn int<T: TryFrom<i64>>(block: &Value, key: &str, default: T, min: i64, max: i64) -> Result<T, String> {
    let v = match block.get(key) {
        Value::Null => return Ok(default),
        Value::Bool(b) => Some(i64::from(*b)),
        v => v.as_i64(),
    };
    v.filter(|v| (min..=max).contains(v))
        .and_then(|v| T::try_from(v).ok())
        .ok_or_else(|| format!("oled.{key}: not a number from {min} to {max}"))
}

fn flag(block: &Value, key: &str, default: bool) -> bool {
    match block.get(key) {
        Value::Null => default,
        v => v.truthy(),
    }
}

fn text(block: &Value, key: &str, default: String) -> Result<String, String> {
    match block.get(key) {
        Value::Null => Ok(default),
        v => v.as_str().map(str::to_string).ok_or_else(|| format!("oled.{key}: not a string")),
    }
}

impl Config {
    /// The screen a profile's YAML describes; None without one, or when its
    /// pixel layout is not confirmed.
    pub fn parse(yaml: &str) -> Result<Option<Config>, String> {
        let doc = asm_yaml::load(yaml).map_err(|e| e.to_string())?;
        let o = doc.get("device").get("oled");
        if o.is_null() {
            return Ok(None);
        }
        if o.as_dict().is_none() {
            return Err("oled: not a mapping".into());
        }
        if !flag(o, "verified", true) {
            return Ok(None);
        }
        let d = Config::default();
        Ok(Some(Config {
            interface: int(o, "interface", d.interface, 0, 255)?,
            report_id: int(o, "report_id", d.report_id, 0, 255)?,
            // The high byte is the SET_REPORT type.
            feature: int(o, "wvalue", 0x0300, 0, 0xFFFF)? >> 8 == 3,
            width: int(o, "width", d.width, 1, 1024)?,
            height: int(o, "height", d.height, 1, 1024)?,
            frame_report_size: int(o, "frame_report_size", d.frame_report_size, 1, 0xFFFF)?,
            control_report_size: int(o, "control_report_size", d.control_report_size, 1, 0xFFFF)?,
            min_brightness: int(o, "min_brightness", d.min_brightness, 0, 10)?,
            y_offset: int(o, "y_offset", d.y_offset, 0, 255)?,
            reload_on_exit: flag(o, "reload_on_exit", d.reload_on_exit),
            transpose: flag(o, "transpose", d.transpose),
            protocol: text(o, "protocol", d.protocol)?,
            packing: text(o, "packing", d.packing)?,
            keepalive: flag(o, "keepalive", d.keepalive),
        }))
    }
}

/// The screen ASM may draw on: None for a headset without one, or whose
/// pixel layout is not confirmed. Reads the profile's file.
pub fn for_profile(p: &Profile) -> Result<Option<Config>, String> {
    if !p.status.as_ref().is_some_and(|s| s.representation.iter().any(|(category, _)| category == "gamedac")) {
        return Ok(None);
    }
    let file = std::fs::read_to_string(&p.file).map_err(|e| format!("{}: {e}", p.file.display()))?;
    Config::parse(&file).map_err(|e| format!("{}: {e}", p.file.display()))
}
