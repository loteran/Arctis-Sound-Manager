//! Frames of the equaliser inside the headset: encoding a curve to write,
//! decoding the one it holds.

use asm_base::{Dict, Value, pyfmt};

const FILTER_PEAK: u8 = 0x01;
const FILTER_LOW_SHELF: u8 = 0x04;
const FILTER_HIGH_SHELF: u8 = 0x05;

const CONNECTION_WIRELESS: u8 = 0x00;
const PRESET_CUSTOM: u8 = 0x01;

/// The name written with a curve.
const PRESET_NAME: &str = "Custom";

const BANDS: usize = 10;
/// Bytes per band.
const BAND_SIZE: usize = 6;

/// One parametric band.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Band {
    pub frequency: u16,
    pub gain_db: f64,
    pub q: f64,
    pub filter_type: u8,
}

/// How a band's gain is spelled in its byte.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum GainEncoding {
    /// Tenths of a decibel, signed.
    #[default]
    DecibelSigned,
    /// Half decibels above -10 dB.
    OffsetBinary,
}

impl GainEncoding {
    /// The encoding a profile names; an empty name is the default.
    pub fn parse(name: &str) -> Result<Self, String> {
        match name {
            "" | "decibel_signed" => Ok(Self::DecibelSigned),
            "offset_binary" => Ok(Self::OffsetBinary),
            _ => Err(format!("unknown gain encoding {}", pyfmt::repr_str(name))),
        }
    }
}

/// A float as an integer within `lo..=hi`, halves to even.
fn rounded(x: f64, lo: i64, hi: i64) -> i64 {
    (pyfmt::round_even(x) as i64).clamp(lo, hi)
}

/// Frequency (LE16), filter type, gain, Q in thousandths (LE16).
fn encode_band(b: &Band, gain: GainEncoding) -> [u8; BAND_SIZE] {
    let [f0, f1] = b.frequency.clamp(20, 20000).to_le_bytes();
    let gain = match gain {
        GainEncoding::OffsetBinary => ((2.0 * (10.0 + b.gain_db)) as i64).clamp(0, 40) as u8,
        GainEncoding::DecibelSigned => rounded(b.gain_db * 10.0, -128, 127) as u8,
    };
    let [q0, q1] = (rounded(b.q * 1000.0, 200, 10000) as u16).to_le_bytes();
    [f0, f1, b.filter_type, gain, q0, q1]
}

fn decode_band(d: &[u8; BAND_SIZE], gain: GainEncoding) -> Band {
    let [f0, f1, filter_type, g, q0, q1] = *d;
    Band {
        frequency: u16::from_le_bytes([f0, f1]),
        gain_db: match gain {
            GainEncoding::OffsetBinary => f64::from(g) / 2.0 - 10.0,
            GainEncoding::DecibelSigned => f64::from(g as i8) / 10.0,
        },
        q: f64::from(u16::from_le_bytes([q0, q1])) / 1000.0,
        filter_type,
    }
}

/// The ten bands standing for `gains` (dB), as the profile's band_layout
/// says; None for a layout this version does not know.
pub fn layout(name: &str, gains: &[f64; BANDS]) -> Option<[Band; BANDS]> {
    let (low, q, shelves) = match name {
        "graphic" => ([31, 62], 1.41, false),
        "shelving" => ([32, 64], 1.414, true),
        _ => return None,
    };
    let frequencies = [low[0], low[1], 125, 250, 500, 1000, 2000, 4000, 8000, 16000];
    Some(std::array::from_fn(|i| Band {
        frequency: frequencies[i],
        gain_db: gains[i],
        q,
        filter_type: match i {
            0 if shelves => FILTER_LOW_SHELF,
            9 if shelves => FILTER_HIGH_SHELF,
            _ => FILTER_PEAK,
        },
    }))
}

/// Turns ten bands into the frames to send, given the profile's options.
pub type Encoder = fn(&[Band; BANDS], &Dict) -> Result<Vec<Vec<u8>>, String>;

/// The encoder of a profile's hardware_eq format.
pub fn encoder(format: &str) -> Option<Encoder> {
    match format {
        "parametric" => Some(encode_parametric),
        "elite_parametric" => Some(encode_elite_parametric),
        _ => None,
    }
}

fn option(o: &Dict, key: &str) -> Option<u8> {
    o.get(key).and_then(Value::as_i64).map(|n| n as u8)
}

fn only(o: &Dict, format: &str, known: &[&str]) -> Result<(), String> {
    match o.keys().find(|k| !known.contains(&k.as_str())) {
        Some(k) => Err(format!("{format} EQ: unexpected option {}", pyfmt::repr_str(k))),
        None => Ok(()),
    }
}

/// Nova 7 Gen 2, Nova 5, GameBuds: a name frame, a band frame and, where the
/// profile has one, a commit frame.
fn encode_parametric(bands: &[Band; BANDS], o: &Dict) -> Result<Vec<Vec<u8>>, String> {
    let known = ["name_command", "band_command", "commit_command", "bands_carry_connection", "gain_encoding"];
    only(o, "parametric", &known)?;
    let gain = GainEncoding::parse(o.get("gain_encoding").and_then(Value::as_str).unwrap_or(""))?;
    let mut name = vec![option(o, "name_command").unwrap_or(0xA7), CONNECTION_WIRELESS, PRESET_CUSTOM];
    name.extend(PRESET_NAME.bytes());
    let mut curve = vec![option(o, "band_command").unwrap_or(0x33)];
    if o.get("bands_carry_connection").and_then(Value::as_bool).unwrap_or(true) {
        curve.push(CONNECTION_WIRELESS);
    }
    curve.extend(bands.iter().flat_map(|b| encode_band(b, gain)));
    let mut frames = vec![name, curve];
    frames.extend(option(o, "commit_command").map(|c| vec![c]));
    Ok(frames)
}

const ELITE_CUSTOM_SLOT: u8 = 4;
const ELITE_ALIAS_LENGTH: usize = 6;
const ELITE_NAME_LENGTH: usize = 61;
/// First byte of the reply holding the current curve.
const ELITE_SETTINGS: u8 = 0x1A;

/// Report id, command, slot, alias and name: how every Elite EQ frame starts.
fn elite_header(report_id: u8, command: u8, slot: u8, alias: &str, name: &str) -> Vec<u8> {
    let mut f = vec![report_id, command, slot];
    f.extend(alias.bytes().chain(std::iter::repeat(0)).take(ELITE_ALIAS_LENGTH));
    f.extend(name.bytes().chain(std::iter::repeat(0)).take(ELITE_NAME_LENGTH));
    f
}

/// Nova Elite, Nova Pro Omni: one feature report.
fn encode_elite_parametric(bands: &[Band; BANDS], o: &Dict) -> Result<Vec<Vec<u8>>, String> {
    only(o, "elite_parametric", &["report_id", "eq_command"])?;
    let (id, command) = (option(o, "report_id").unwrap_or(0x01), option(o, "eq_command").unwrap_or(0x1B));
    let mut f = elite_header(id, command, ELITE_CUSTOM_SLOT, PRESET_NAME, PRESET_NAME);
    f.extend(bands.iter().flat_map(|b| encode_band(b, GainEncoding::DecibelSigned)));
    Ok(vec![f])
}

/// A microphone or Bluetooth preset the firmware has no select command for.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct OnboardPreset {
    pub slot: u8,
    pub name: &'static str,
    alias: &'static str,
    gains: [f64; BANDS],
}

const fn preset(slot: u8, name: &'static str, alias: &'static str, gains: [f64; BANDS]) -> OnboardPreset {
    OnboardPreset { slot, name, alias, gains }
}

const FLAT: OnboardPreset = preset(0, "Flat", "FLAT", [0.0; BANDS]);

const MICROPHONE: &[OnboardPreset] = &[
    FLAT,
    preset(1, "Balanced", "BAL", [-12.0, 0.0, 0.0, -3.0, -2.0, 0.0, 2.0, 3.0, 1.0, 0.0]),
    preset(2, "Broadcast High Pitch", "BC HI", [-12.0, -12.0, -3.0, 6.0, 3.0, -2.5, 0.0, 3.0, 4.0, 4.0]),
    preset(3, "Broadcast Low Pitch", "BC LO", [-12.0, 2.0, 5.0, 2.0, -3.0, -2.0, 0.0, 3.0, 4.0, 4.0]),
    preset(4, "Clarity Low Pitch", "CT LO", [-12.0, -3.0, -2.5, 0.0, 0.0, 0.0, 3.0, 4.0, 4.0, 4.0]),
    preset(5, "Clarity High Pitch", "CT HI", [-12.0, -12.0, -4.0, -4.0, 0.0, 0.0, 3.0, 4.0, 4.0, 4.0]),
    preset(6, "Deep Voice", "DEEP", [-12.0, 4.0, 4.0, 3.0, 0.0, -3.0, -1.0, 0.0, 0.0, 0.0]),
    preset(7, "Less Nasal", "NASAL-", [-12.0, 0.0, 0.0, 0.0, -2.0, -4.0, -2.0, 2.0, 4.0, 0.0]),
    preset(9, "Walkie Talkie", "WKTK", [-12.0, -12.0, -12.0, -12.0, 5.0, 6.0, 6.0, 5.0, -12.0, -12.0]),
];

const BLUETOOTH: &[OnboardPreset] = &[
    FLAT,
    preset(1, "Bass Boost", "BASS", [3.5, 5.5, 4.0, 1.0, -1.5, -1.5, -1.0, -1.0, -1.0, -1.0]),
    preset(2, "Focus", "FOCUS", [-5.0, -3.5, -1.0, -3.5, -2.5, 4.0, 6.0, 3.5, -3.5, 0.0]),
    preset(3, "Smiley", "SMILEY", [3.0, 3.5, 1.5, -1.5, -4.0, -4.0, -2.5, 1.5, 3.0, 4.0]),
];

/// The presets a profile's ten_band_eq names; empty for an unknown name.
pub fn onboard_presets(kind: &str) -> &'static [OnboardPreset] {
    match kind {
        "microphone" => MICROPHONE,
        "bluetooth" => BLUETOOTH,
        _ => &[],
    }
}

/// The feature report writing an onboard preset.
pub fn encode_ten_band(command: u8, p: &OnboardPreset, report_id: u8) -> Vec<u8> {
    let mut f = elite_header(report_id, command, p.slot, p.alias, p.name);
    f.extend(p.gains.iter().map(|g| rounded(g * 10.0, -120, 120) as u8));
    f
}

/// Ten bands from the start of `d`.
fn decode_bands(d: &[u8], gain: GainEncoding) -> Option<[Band; BANDS]> {
    let (bands, _) = d.as_chunks::<BAND_SIZE>();
    let bands: &[[u8; BAND_SIZE]; BANDS] = bands.first_chunk()?;
    Some(bands.map(|b| decode_band(&b, gain)))
}

/// The curve in a get_eq_preset_data reply.
pub fn decode_preset_data(resp: &[u8], band_start: usize, gain: GainEncoding) -> Result<[Band; BANDS], String> {
    resp.get(band_start..).and_then(|d| decode_bands(d, gain)).ok_or_else(|| {
        let need = band_start.saturating_add(BANDS * BAND_SIZE);
        format!("get_eq_preset_data reply too short: got {} bytes, need {need}.", resp.len())
    })
}

fn c_string(b: &[u8]) -> String {
    let end = b.iter().position(|c| *c == 0).unwrap_or(b.len());
    String::from_utf8_lossy(&b[..end]).into_owned()
}

/// Name and preset type in a read_eq_preset_name reply.
pub fn decode_preset_name(resp: &[u8]) -> Result<(String, u8), String> {
    match resp {
        [_, _, kind, name @ ..] if name.len() >= ELITE_NAME_LENGTH => {
            Ok((c_string(&name[..ELITE_NAME_LENGTH]), *kind))
        }
        _ => Err(format!("read_eq_preset_name reply too short: got {} bytes, need 64.", resp.len())),
    }
}

/// Slot, name and curve in the Elite's settings reply, with or without its
/// report id in front.
pub fn decode_elite_settings(resp: &[u8]) -> Result<(u8, String, [Band; BANDS]), String> {
    let rest = match resp {
        [ELITE_SETTINGS, rest @ ..] | [_, ELITE_SETTINGS, rest @ ..] => rest,
        _ => return Err("no 0x1A echo at offset 0 or 1".into()),
    };
    let short = || format!("0x1A reply too short: {} bytes", resp.len());
    let (slot, rest) = rest.split_first().ok_or_else(short)?;
    let (_, rest) = rest.split_at_checked(ELITE_ALIAS_LENGTH).ok_or_else(short)?;
    let (name, rest) = rest.split_at_checked(ELITE_NAME_LENGTH).ok_or_else(short)?;
    let bands = decode_bands(rest, GainEncoding::DecibelSigned).ok_or_else(short)?;
    Ok((*slot, c_string(name), bands))
}
