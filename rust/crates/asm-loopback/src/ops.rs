//! What goes with (re)creating the sinks: which ones, linking them, and
//! applying Spatial Audio, streamer mode and the output balance.

use crate::{Spec, make_specs};
use anyhow::Result;
use asm_base::{Clock, assets};
use indexmap::IndexMap;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, TryLockError};

/// What [`Ops`] needs of the rest of the daemon.
pub trait Backend: Send + Sync {
    /// Links a loopback's playback node to its target; false when it is not
    /// linked yet.
    fn ensure_loopback_link(&self, playback: &str, target: &str) -> Result<bool>;
    fn node_exists(&self, name: &str) -> Result<bool>;
    /// See `asm_pw::Tools::graph_generation` and `wait_graph`.
    fn graph_generation(&self) -> u64;
    fn wait_graph(&self, seen: u64, seconds: f64);
    /// Restarts user services.
    fn restart(&self, services: &[&str], timeout_s: f64, force: bool) -> Result<()>;
    fn check_and_fix_stale_configs(&self) -> Result<StaleConfigs>;
    /// Whether anything changed (the filter-chain was then restarted).
    fn apply_spatial_audio_change(&self) -> Result<bool>;
    /// For these channels, or None for all.
    fn ensure_spatial_eq_links(&self, channels: Option<&[String]>) -> Result<()>;
    fn spatial_channels(&self) -> Result<Vec<String>>;
    fn streamer_mode_enabled(&self) -> Result<bool>;
    /// Whether the file changed.
    fn sync_stream_mix_conf(&self, enabled: bool) -> Result<bool>;
    fn restart_filter_chain(&self) -> Result<()>;
    fn ensure_physical_output_links(&self) -> Result<()>;
    fn ensure_micro_capture_link(&self) -> Result<()>;
    fn ensure_stream_mix_links(&self) -> Result<()>;
    fn apply_stream_mix(&self) -> Result<bool>;
    fn regenerate_hesuvi_if_changed(&self) -> Result<bool>;
    /// `current` is the (left, right) the sinks are thought to have.
    fn apply_output_balance(&self, sinks: &[String], current: Option<[f64; 2]>) -> Result<bool>;
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct StaleConfigs {
    pub fixed: bool,
    pub needs_pipewire_restart: bool,
}

pub const STREAM_MIX_INPUT_NODE: &str = "effect_input.sonar-stream-mix";
/// The microphone after its EQ.
pub const MICRO_CAPTURE_OUT: &str = "effect_output.sonar-micro-eq";

/// What is known of the headset; empty names without one.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct DeviceState {
    pub physical_out_game: String,
    pub physical_out_chat: String,
    pub channel_label: String,
}

impl DeviceState {
    pub fn is_set(&self) -> bool {
        !self.physical_out_game.is_empty() || !self.physical_out_chat.is_empty()
    }

    /// The headset's outputs, sorted.
    pub fn outputs(&self) -> Vec<String> {
        let mut l = vec![self.physical_out_game.clone(), self.physical_out_chat.clone()];
        l.sort();
        l.dedup();
        l.retain(|n| !n.is_empty());
        l
    }

    /// The sinks for this headset; None without one.
    pub fn specs(&self, sonar: bool, aux: bool) -> Option<Vec<Spec>> {
        let Self { physical_out_game: game, physical_out_chat: chat, channel_label } = self;
        self.is_set().then(|| make_specs(sonar, game, chat, channel_label, aux))
    }

    /// All but chat, which stays: replacing it would throw Discord out of a
    /// call.
    pub fn game_media_specs(&self, sonar: bool, aux: bool) -> Option<Vec<Spec>> {
        let mut specs = self.specs(sonar, aux)?;
        specs.retain(|s| s.channel != "chat");
        Some(specs)
    }

    /// The sink of one channel; only for a [`single_eligible`] one.
    pub fn single_spec(&self, channel: &str, sonar: bool, aux: bool) -> Option<Spec> {
        self.specs(sonar, aux)?.into_iter().find(|s| s.channel == channel)
    }
}

/// Only game and media are recreated on their own.
pub fn single_eligible(channel: &str) -> bool {
    matches!(channel, "game" | "media")
}

pub fn default_eq_mode_file() -> PathBuf {
    assets::config_dir().join(".eq_mode")
}

/// Whether the channels go through Sonar's EQs. In the filter-chain's safe
/// mode they do not.
pub fn eq_mode_is_sonar(safe_mode_armed: bool, mode_file: &Path) -> bool {
    !safe_mode_armed
        && std::fs::read_to_string(mode_file).is_ok_and(|t| asm_base::pyfmt::strip(&t) == "sonar")
}

const RECREATE_DEBOUNCE_S: f64 = 5.0;

pub struct Ops<B> {
    pub backend: B,
    clock: Arc<dyn Clock>,
    /// On `clock`, which starts far from 0.
    last_recreate: Mutex<f64>,
    spatial: Mutex<()>,
    streamer: Mutex<()>,
}

/// Runs `f` unless it is already running.
fn unless_busy(busy: &Mutex<()>, what: &str, f: impl FnOnce() -> Result<()>) {
    let _guard = match busy.try_lock() {
        Ok(g) => g,
        Err(TryLockError::Poisoned(e)) => e.into_inner(),
        Err(TryLockError::WouldBlock) => {
            log::debug!("{what}: already in flight — skipping");
            return;
        }
    };
    if let Err(e) = f() {
        log::warn!("{what} failed: {e}");
    }
}

impl<B: Backend> Ops<B> {
    pub fn new(backend: B, clock: Arc<dyn Clock>) -> Ops<B> {
        Ops {
            backend,
            clock,
            last_recreate: Mutex::default(),
            spatial: Mutex::default(),
            streamer: Mutex::default(),
        }
    }

    /// Whether the sinks may be recreated now: not twice within 5 s, by
    /// whichever way.
    pub fn may_recreate(&self) -> bool {
        let now = self.clock.monotonic();
        let mut last = self.last_recreate.lock().unwrap_or_else(|e| e.into_inner());
        let ok = now - *last >= RECREATE_DEBOUNCE_S;
        if ok {
            *last = now;
        }
        ok
    }

    /// Links the loopbacks to their targets, in up to `attempts` passes.
    /// Returns the playback nodes left for the watchdog.
    pub fn link_loopbacks(&self, specs: &[Spec], attempts: usize, delay_s: f64) -> Vec<String> {
        let mut pending: IndexMap<&str, &str> = specs
            .iter()
            .filter(|s| !s.target.is_empty())
            .map(|s| (s.playback_name.as_str(), s.target.as_str()))
            .collect();
        for _ in 0..attempts.max(1) {
            pending.retain(|pb, target| !self.backend.ensure_loopback_link(pb, target).unwrap_or(false));
            if pending.is_empty() {
                return Vec::new();
            }
            self.clock.sleep(delay_s);
        }
        let left: Vec<String> = pending.keys().map(|k| k.to_string()).collect();
        log::info!("Loopbacks not linkable yet, leaving them to the watchdog: {}", left.join(", "));
        left
    }

    /// Waits until all nodes exist; false when some do not in time.
    pub fn wait_for_nodes(&self, names: &[&str], timeout_s: f64) -> Result<bool> {
        let deadline = self.clock.monotonic() + timeout_s;
        while self.clock.monotonic() < deadline {
            let seen = self.backend.graph_generation();
            let mut all = true;
            for n in names {
                if !self.backend.node_exists(n)? {
                    all = false;
                    break;
                }
            }
            if all {
                return Ok(true);
            }
            self.backend.wait_graph(seen, 0.15);
        }
        log::warn!("Nodes still missing after {timeout_s:.0} s: {}", names.join(", "));
        Ok(false)
    }

    /// Writes the configuration only Sonar needs and restarts what reads it.
    pub fn repair_sonar_configs(&self) {
        let repair = || -> Result<()> {
            let stale = self.backend.check_and_fix_stale_configs()?;
            if !stale.fixed {
                return Ok(());
            }
            if stale.needs_pipewire_restart {
                log::info!("Sonar mode: stale PipeWire configs migrated — restarting PipeWire");
                self.backend.restart(&["pipewire", "wireplumber", "pipewire-pulse"], 20.0, false)?;
                self.backend.restart(&["filter-chain"], 20.0, true)?;
            } else {
                log::info!("Sonar mode: Sonar configs written — restarting filter-chain");
                self.backend.restart(&["filter-chain"], 15.0, true)?;
            }
            self.wait_for_nodes(&["effect_input.sonar-game-eq", "effect_input.sonar-media-eq"], 8.0)?;
            Ok(())
        };
        if let Err(e) = repair() {
            log::warn!("Sonar config repair failed: {e}");
        }
    }

    /// Whether a volume changed.
    pub fn apply_output_balance(&self, device: &DeviceState, current: Option<[f64; 2]>) -> bool {
        let sinks = device.outputs();
        !sinks.is_empty()
            && self.backend.apply_output_balance(&sinks, current).unwrap_or_else(|e| {
                log::debug!("apply_output_balance failed: {e}");
                false
            })
    }

    pub fn apply_spatial_audio(&self, device_set: bool) {
        if !device_set {
            return;
        }
        unless_busy(&self.spatial, "apply_spatial_audio", || {
            if self.backend.apply_spatial_audio_change()? {
                log::info!("Spatial Audio changed — filter-chain restarted to apply (#169)");
                return Ok(());
            }
            self.backend.ensure_spatial_eq_links(None)
        });
    }

    pub fn apply_streamer_mode(&self) {
        unless_busy(&self.streamer, "apply_streamer_mode", || {
            let enabled = self.backend.streamer_mode_enabled()?;
            if self.backend.sync_stream_mix_conf(enabled)? {
                log::info!("Streamer mode changed (enabled={enabled}) — restarting filter-chain");
                self.backend.restart_filter_chain()?;
            }
            if enabled {
                self.link_stream_mix_when_up(15.0)?;
            }
            Ok(())
        });
    }

    /// Once the stream mix exists: makes the links the restart cost, and
    /// its own.
    pub fn link_stream_mix_when_up(&self, timeout_s: f64) -> Result<bool> {
        let deadline = self.clock.monotonic() + timeout_s;
        loop {
            let seen = self.backend.graph_generation();
            if self.backend.node_exists(STREAM_MIX_INPUT_NODE)? {
                break;
            }
            if self.clock.monotonic() >= deadline {
                log::warn!(
                    "apply_streamer_mode: {STREAM_MIX_INPUT_NODE} did not appear within {timeout_s:.0} s"
                );
                return Ok(false);
            }
            self.backend.wait_graph(seen, 0.5);
        }
        let channels = self.backend.spatial_channels()?;
        self.backend.ensure_spatial_eq_links(Some(&channels))?;
        self.backend.ensure_physical_output_links()?;
        self.backend.ensure_micro_capture_link()?;
        self.backend.ensure_stream_mix_links()?;
        self.backend.apply_stream_mix()
    }

    /// Rewrites the HeSuVi configuration without a restart; whether it
    /// changed.
    pub fn regenerate_hesuvi(&self, device_set: bool) -> bool {
        device_set
            && self.backend.regenerate_hesuvi_if_changed().unwrap_or_else(|e| {
                log::warn!("regenerate_hesuvi failed: {e}");
                false
            })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn one_at_a_time() {
        let busy = Mutex::new(());
        let mut ran = 0;
        unless_busy(&busy, "outer", || {
            unless_busy(&busy, "inner", || panic!("ran twice"));
            ran += 1;
            anyhow::bail!("logged, and free again")
        });
        unless_busy(&busy, "next", || {
            ran += 1;
            Ok(())
        });
        assert_eq!(ran, 2);
    }
}
