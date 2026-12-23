use crate::engine::Engine;
use crate::{atomic_write, lock};
use asm_base::{Dict, Value, pyfmt};
use asm_hidraw::{Hid, HidError};
use std::path::PathBuf;

const BANDS: usize = 10;
/// The stored value of a flat band; one step is half a decibel.
const FLAT: i64 = 20;

/// `~/.config/arctis_manager/eq_bands.json`: the custom curve.
pub fn eq_bands_file() -> PathBuf {
    asm_base::assets::config_dir().join("eq_bands.json")
}

/// Ten band values within `range_db` of flat (a profile's
/// `hardware_eq_range_db`), or None when they are not ten numbers.
pub fn sanitise_eq_bands(range_db: i64, bands: &[Value]) -> Option<[i64; BANDS]> {
    let Ok(bands) = <&[Value; BANDS]>::try_from(bands) else {
        log::warn!("custom EQ: expected 10 bands, got {} — not sending", bands.len());
        return None;
    };
    let reach = range_db.clamp(0, 1000) * 2;
    let (lo, hi) = (FLAT - reach, FLAT + reach);
    let (mut out, mut clamped) = ([FLAT; BANDS], false);
    for (o, b) in out.iter_mut().zip(bands) {
        let Some(f) = b.as_f64().filter(|f| !f.is_nan()) else {
            log::warn!("custom EQ: band value {} is not a number — not sending", pyfmt::repr(b));
            return None;
        };
        let v = pyfmt::round_even(f) as i64;
        *o = v.clamp(lo, hi);
        clamped |= *o != v;
    }
    if clamped {
        log::warn!("custom EQ: band values outside {lo}-{hi} were clamped before reaching the headset");
    }
    Some(out)
}

impl Engine {
    /// [`sanitise_eq_bands`] for this headset.
    pub fn sanitise_eq_bands(&self, bands: &[Value]) -> Option<[i64; BANDS]> {
        sanitise_eq_bands(self.profile.hardware_eq_range_db(), bands)
    }

    /// Sonar equalises on the computer, unless the filter chain is in its
    /// safe mode.
    fn eq_mode_is_sonar(&self) -> bool {
        !self.config_dir.join("filter_chain_safe_mode.json").exists()
            && std::fs::read_to_string(self.config_dir.join(".eq_mode")).is_ok_and(|m| m.trim() == "sonar")
    }

    pub(crate) fn eq_int(&self, key: &str, default: i64) -> i64 {
        self.profile.hardware_eq.get(key).and_then(pyfmt::int_of).unwrap_or(default)
    }

    fn eq_bytes(&self, key: &str) -> Vec<i64> {
        let l = self.profile.hardware_eq.get(key).and_then(Value::as_list).unwrap_or(&[]);
        l.iter().map(|b| pyfmt::int_of(b).unwrap_or(0)).collect()
    }

    fn send_feature(&self, frame: &[u8], size: i64) -> Result<(), HidError> {
        let mut data = frame.to_vec();
        data.resize(usize::try_from(size).unwrap_or(0), 0);
        self.command(|d: &dyn Hid| d.set_feature(&data))
    }

    /// Writes a curve to the headset; false when it has no EQ to drive.
    pub fn send_eq(&self, bands: &[Value]) -> bool {
        let Some(bands) = self.sanitise_eq_bands(bands) else { return false };
        let eq = &self.profile.hardware_eq;
        let name = &self.profile.name;
        if let Some(format) = eq.get("format").and_then(Value::as_str).filter(|f| !f.is_empty()) {
            let frames = match self.eq_frames(format, bands) {
                Ok(frames) => frames,
                Err(e) => {
                    log::error!("hardware EQ of {name}: {e}");
                    return false;
                }
            };
            let size = self.eq_int("feature_report_size", 0);
            let delay = self.eq_int("frame_delay_ms", 0) as f64 / 1000.0;
            for (i, f) in frames.iter().enumerate() {
                if i > 0 && delay > 0.0 {
                    self.clock.sleep(delay);
                }
                let sent = if size > 0 { self.send_feature(f, size) } else { self.send_frame(f) };
                if let Err(e) = sent {
                    log::warn!("Error sending EQ frame: {e}");
                }
            }
        } else {
            let mut frame = self.eq_bytes("command");
            if frame.is_empty() {
                log::info!("{name} has no on-device equaliser ASM can drive — custom EQ not sent.");
                return false;
            }
            let shift = self.eq_int("zero_at", FLAT) - FLAT;
            frame.extend(bands.map(|b| b + shift));
            if let Err(e) = self.send(&frame) {
                log::warn!("Error sending EQ command: {e}");
            }
        }
        self.select_custom_preset();
        true
    }

    fn eq_frames(&self, format: &str, bands: [i64; BANDS]) -> Result<Vec<Vec<u8>>, String> {
        let eq = &self.profile.hardware_eq;
        let encode = asm_hweq::encoder(format).ok_or_else(|| format!("unknown format {format}"))?;
        let layout = eq.get("band_layout").map_or("graphic".into(), pyfmt::str);
        let gains = bands.map(|b| (b - FLAT) as f64 / 2.0);
        let bands = asm_hweq::layout(&layout, &gains).ok_or_else(|| format!("unknown band layout {layout}"))?;
        let for_encoder = |k: &str| {
            k.ends_with("_command") || matches!(k, "report_id" | "bands_carry_connection" | "gain_encoding")
        };
        let options: Dict = eq
            .iter()
            .filter(|(k, v)| for_encoder(k) && !v.is_null())
            .map(|(k, v)| (k.clone(), v.clone()))
            .collect();
        encode(&bands, &options)
    }

    fn select_preset(&self, key: &str, default: i64) -> bool {
        let mut frame = self.eq_bytes("preset_select");
        if frame.is_empty() {
            return false;
        }
        frame.push(self.eq_int(key, default));
        if let Err(e) = self.send(&frame) {
            log::warn!("Error selecting EQ preset: {e}");
        }
        true
    }

    fn select_custom_preset(&self) {
        if !self.eq_mode_is_sonar() {
            self.select_preset("custom_preset_id", 0x04);
        }
    }

    fn flatten_eq(&self) -> bool {
        self.select_preset("flat_preset_id", 0x00) || self.send_eq(&[const { Value::Int(FLAT) }; BANDS])
    }

    fn apply_stored_eq(&self) -> bool {
        let Ok(text) = std::fs::read_to_string(self.config_dir.join("eq_bands.json")) else { return false };
        match Value::loads(&text) {
            Ok(Value::List(bands)) if self.send_eq(&bands) => {
                log::info!("Custom EQ applied from eq_bands.json");
                true
            }
            Ok(Value::List(_)) => false,
            Ok(_) => {
                log::warn!("Failed to apply stored EQ: not a list");
                false
            }
            Err(e) => {
                log::warn!("Failed to apply stored EQ: {e}");
                false
            }
        }
    }

    /// Makes the next [`Engine::reconcile_eq`] write again.
    pub fn reset_eq_mode(&self) {
        *lock(&self.applied_eq_mode) = None;
    }

    /// Has the on-device EQ follow the EQ mode: flat under Sonar, the stored
    /// curve otherwise. Writes, and returns true, only on a change.
    pub fn reconcile_eq(&self) -> bool {
        if !self.profile.has_hardware_eq() {
            return false;
        }
        let sonar = self.eq_mode_is_sonar();
        let mode = if sonar { "sonar" } else { "custom" };
        if lock(&self.applied_eq_mode).replace(mode) == Some(mode) {
            return false;
        }
        let applied = if sonar { self.flatten_eq() } else { self.apply_stored_eq() };
        if applied {
            log::info!("On-device EQ set for {mode} mode");
        }
        applied
    }

    /// Writes an onboard microphone or Bluetooth preset, whole: there is no
    /// command to select one.
    pub(crate) fn send_ten_band(&self, name: &str, spec: &Value, value: i64) -> Result<(), HidError> {
        let int = |k: &str, default| pyfmt::int_of(spec.get(k)).unwrap_or(default);
        let presets = asm_hweq::onboard_presets(spec.get("presets").as_str().unwrap_or(""));
        let Some(p) = presets.iter().find(|p| i64::from(p.slot) == value) else {
            log::warn!("{name}: no onboard preset in slot {value}");
            return Ok(());
        };
        let frame = asm_hweq::encode_ten_band(int("command", 0) as u8, p, int("report_id", 0x01) as u8);
        log::info!("send_feature_report: {name}={value} ({})", p.name);
        self.send_feature(&frame, int("size", 1036))
    }

    /// The EQ wheel of the headset moved band `index`: keeps the stored
    /// curve in step.
    pub fn update_eq_band_file(&self, index: i64, raw: i64) {
        let path = self.config_dir.join("eq_bands.json");
        let bands = match std::fs::read_to_string(&path) {
            Ok(text) => Value::loads(&text).map_err(|e| e.to_string()),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(vec![FLAT; BANDS].into()),
            Err(e) => Err(e.to_string()),
        };
        let Ok(index) = usize::try_from(index) else { return };
        let written = bands.and_then(|bands| {
            let Value::List(mut bands) = bands else { return Err("not a list".into()) };
            *bands.get_mut(index).ok_or("band index out of range")? = raw.into();
            atomic_write(&path, Value::List(bands).dumps().as_bytes()).map_err(|e| e.to_string())
        });
        match written {
            Ok(()) => log::info!("EQ band {index} updated to raw={raw} ({:+.1} dB)", (raw - FLAT) as f64 * 0.5),
            Err(e) => log::warn!("Failed to update EQ band file: {e}"),
        }
    }
}
