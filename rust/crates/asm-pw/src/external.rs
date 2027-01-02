//! Outputs other than the headset: undecoded passthrough, sinks it left
//! stuck, and the widest profile of the card.

use crate::{
    Card, CardProfile, PassthroughState, Result, Sink, Tools, card_of, profile_family,
    resolve_device_name, sink_candidates,
};
use asm_base::{Cmd, Value};
use asm_pwlive::Dump;
use regex::Regex;
use std::collections::{BTreeSet, HashSet};
use std::sync::LazyLock;

/// The Output channel's own sink.
pub const OUTPUT_EQ_SINK: &str = "effect_input.sonar-output-eq";

const RESET_FIRST_BACKOFF_S: f64 = 15.0;
const RESET_MAX_BACKOFF_S: f64 = 300.0;
/// 100 ms of stereo s16 at 48 kHz.
const SILENCE_BYTES: usize = 19200;
const PROFILE_CHECK_INTERVAL_S: f64 = 30.0;

fn is_real_output(s: &Sink) -> bool {
    s.name.starts_with("alsa_output") || s.name.starts_with("bluez_output")
}

/// The sink of the external output setting (a nick or name, also under
/// another profile); without a setting the first one that is not
/// SteelSeries', HDMI before others.
pub fn pick_external_sink<'a>(sinks: &'a [Sink], setting: &str) -> Option<&'a Sink> {
    if !setting.is_empty() {
        return find_saved(sinks, setting);
    }
    let mut cands =
        sinks.iter().filter(|s| is_real_output(s) && s.prop("device.vendor.id") != "0x1038");
    cands.clone().find(|s| s.name.to_lowercase().contains("hdmi")).or_else(|| cands.next())
}

fn find_saved<'a>(sinks: &'a [Sink], saved: &str) -> Option<&'a Sink> {
    sinks.iter().find(|s| s.name == saved || s.prop("node.nick") == saved).or_else(|| {
        let renamed = resolve_device_name(saved, &sink_candidates(sinks))?;
        sinks.iter().find(|s| s.name == renamed)
    })
}

/// How many channels a card profile plays.
pub(crate) fn profile_channels(profile: &str) -> Option<u32> {
    static SURROUND: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"surround-?([0-9])([0-9])").unwrap());
    let out = profile.split('+').find(|p| p.starts_with("output:"))?;
    if let Some(c) = SURROUND.captures(out) {
        return Some(c[1].parse::<u32>().ok()? + c[2].parse::<u32>().ok()?);
    }
    [("surround", 6), ("stereo", 2), ("mono", 1)]
        .into_iter()
        .find_map(|(word, n)| out.contains(word).then_some(n))
}

/// The available profile with the most channels in the active one's family,
/// if any has more.
pub(crate) fn pick_wider_profile<'a>(profiles: &'a [CardProfile], active: &str) -> Option<&'a str> {
    let mut most = profile_channels(active).filter(|_| !active.contains("iec958"))?;
    let family = profile_family(active);
    let mut best = None;
    for p in profiles {
        if !p.available || p.name.contains("iec958") || profile_family(&p.name) != family {
            continue;
        }
        if let Some(n) = profile_channels(&p.name).filter(|n| *n > most) {
            (best, most) = (Some(p.name.as_str()), n);
        }
    }
    best
}

pub(crate) fn is_arctis_card(c: &Card) -> bool {
    c.name.contains("SteelSeries") || matches!(c.prop("device.vendor.id"), "0x1038" | "1038")
}

/// The configured external output and every channel destination, without
/// the headset's own outputs.
pub fn external_destinations(
    physical_game: &str, physical_chat: &str, configured: &str, channels: &[String],
) -> Vec<String> {
    let mut out: Vec<String> = Vec::new();
    for n in std::iter::once(configured).chain(channels.iter().map(String::as_str)) {
        if !n.is_empty() && n != physical_game && n != physical_chat && !out.iter().any(|o| o == n) {
            out.push(n.to_string());
        }
    }
    out
}

impl Tools {
    /// Whether the Output channel's applications bypass the EQ.
    pub fn load_output_passthrough(&self) -> bool {
        std::fs::read_to_string(self.config_dir.join("sonar_output_passthrough.json"))
            .ok()
            .and_then(|t| Value::loads(&t).ok())
            .is_some_and(|v| v.get("enabled").truthy())
    }

    /// The external_output_device setting; read again when the file changes.
    fn external_output_setting(&self) -> String {
        let path = self.config_dir.join("settings/general_settings.yaml");
        let Ok(meta) = path.metadata() else { return String::new() };
        let stamp = (meta.modified().unwrap_or(std::time::UNIX_EPOCH), meta.len());
        if let Some((s, v)) = &self.state().external_output
            && *s == stamp
        {
            return v.clone();
        }
        let settings = std::fs::read_to_string(&path).ok().and_then(|t| asm_yaml::load(&t).ok());
        let value = settings.unwrap_or_default().get("external_output_device").as_str().unwrap_or("").to_string();
        self.state().external_output = Some((stamp, value.clone()));
        value
    }

    /// The device the Output channel's applications go to directly while
    /// Passthrough is on.
    pub fn passthrough_sink_name(&self, sinks: &[Sink]) -> Option<String> {
        if !self.load_output_passthrough() {
            return None;
        }
        pick_external_sink(sinks, &self.external_output_setting()).map(|s| s.name.clone())
    }

    /// Frees each of `names` left in passthrough mode by playing a short
    /// silence on it, less and less often. Returns how many were tried.
    pub fn reset_stuck_sinks(&self, data: &Dump, names: &[&str]) -> usize {
        let names: BTreeSet<&str> = names.iter().copied().filter(|n| !n.is_empty()).collect();
        let now = self.clock.monotonic();
        let mut done = 0;
        for name in names {
            if self.passthrough_state(data, name) != PassthroughState::Stuck {
                self.state().resets.remove(name);
                continue;
            }
            {
                let mut st = self.state();
                let (last, wait) =
                    st.resets.get(name).copied().unwrap_or((f64::NEG_INFINITY, RESET_FIRST_BACKOFF_S));
                if now - last < wait {
                    continue;
                }
                st.resets.insert(name.to_string(), (now, (wait * 2.0).min(RESET_MAX_BACKOFF_S)));
            }
            let argv = ["pw-cat", "-p", "--raw", "--target", name, "--rate", "48000", "--channels", "2",
                "--format", "s16", "-"];
            let cmd = Cmd::new(&argv).timeout(3.0).stdin(vec![0; SILENCE_BYTES]);
            match self.runner.run(&cmd) {
                Ok(_) => done += 1,
                Err(e) => log::debug!("reset_stuck_sinks: {e}"),
            }
        }
        done
    }

    /// Switches the cards behind `destinations` to their widest profile,
    /// each at most once. Returns the names their sinks had before.
    pub(crate) fn widen_card_profiles(&self, destinations: &[String], data: Option<&Dump>) -> (Vec<String>, Result<()>) {
        let mut changed = Vec::new();
        let r = self.try_widen(destinations, data, &mut changed);
        (changed, r)
    }

    fn try_widen(
        &self, destinations: &[String], data: Option<&Dump>, changed: &mut Vec<String>,
    ) -> Result<()> {
        let sinks = self.pulse_sinks()?;
        let cards = self.pulse_cards()?;
        let mut seen = HashSet::new();
        for sink in destinations.iter().filter_map(|d| find_saved(&sinks, d)) {
            let Some(card) = card_of(sink, &cards) else { continue };
            if is_arctis_card(card) || !seen.insert(card.index) {
                continue;
            }
            let Some(best) = pick_wider_profile(&card.profiles, &card.active_profile) else { continue };
            let attempt = (card.name.clone(), best.to_string());
            if self.state().profile_attempts.contains(&attempt) {
                continue;
            }
            if data.is_some_and(|d| self.passthrough_state(d, &sink.name) == PassthroughState::Active) {
                continue;
            }
            self.state().profile_attempts.insert(attempt);
            self.set_card_profile(card.index, best)?;
            changed.push(sink.name.clone());
        }
        Ok(())
    }

    /// Every 30 s: opens the external outputs at their most channels.
    /// `follow` gets the names the sinks had before the switch. Returns
    /// whether anything changed.
    pub fn ensure_max_channels_pass(
        &self, data: Option<&Dump>, max_channels: bool, destinations: impl FnOnce() -> Vec<String>,
        follow: impl FnOnce(&[String]),
    ) -> bool {
        let now = self.clock.monotonic();
        {
            let mut st = self.state();
            if !max_channels || now - st.last_profile_check < PROFILE_CHECK_INTERVAL_S {
                return false;
            }
            st.last_profile_check = now;
        }
        let mut dests = destinations();
        dests.retain(|d| !d.is_empty());
        if dests.is_empty() {
            return false;
        }
        let (changed, r) = self.widen_card_profiles(&dests, data);
        if let Err(e) = r {
            log::warn!("Could not widen the external output's profile: {e}");
        }
        if !changed.is_empty() {
            follow(&changed);
        }
        !changed.is_empty()
    }
}
