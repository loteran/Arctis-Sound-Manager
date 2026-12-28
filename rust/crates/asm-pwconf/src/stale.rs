//! Finding the files that no longer fit and writing them again.

use crate::eq::{Layout, Output, SURROUND};
use crate::hesuvi::hesuvi_conf_name;
use crate::text::CONF_VERSION;
use crate::{EqParams, Env, MicroParams, files, parse};
use asm_base::pyfmt;
use std::io;
use std::path::{Path, PathBuf};

/// Pushes a change into a running chain: (channel, old text, new text).
pub type LiveApply<'a> = &'a mut dyn FnMut(&str, &str, &str) -> bool;

const LEGACY_SINKS: &str = "10-arctis-virtual-sinks.conf";

fn file_name(path: &Path) -> String {
    path.file_name().unwrap_or_default().to_string_lossy().into_owned()
}

/// The *.conf files of a directory, sorted.
fn confs(dir: &Path) -> Vec<PathBuf> {
    let entries = std::fs::read_dir(dir).into_iter().flatten().flatten().map(|e| e.path());
    let mut out: Vec<_> = entries.filter(|p| file_name(p).ends_with(".conf")).collect();
    out.sort();
    out
}

/// Copies a file to `<file>.bak` before it is written again.
fn backup(path: &Path) -> Option<PathBuf> {
    if !path.exists() {
        return None;
    }
    let mut bak = path.as_os_str().to_owned();
    bak.push(".bak");
    std::fs::copy(path, &bak)
        .inspect_err(|e| log::warn!("Could not back up {} before regenerating: {e}", path.display()))
        .ok()
        .map(|_| bak.into())
}

/// Logs how a repair went; true when it worked.
fn repaired<T>(path: &Path, from: &str, reason: &str, result: io::Result<T>) -> bool {
    let name = file_name(path);
    match &result {
        Ok(_) => log::warn!("{name}: {reason} — regenerated {from}"),
        Err(e) => log::warn!("{name}: {reason} — could not regenerate it: {e}"),
    }
    result.is_ok()
}

impl Env {
    /// Removes the static loopbacks earlier versions installed.
    pub fn generate_virtual_sinks_conf(&self) {
        let path = self.sinks_conf_dir().join(LEGACY_SINKS);
        if path.exists()
            && let Err(e) = std::fs::remove_file(&path)
        {
            log::warn!("Could not remove legacy static loopback config {}: {e}", path.display());
        }
    }

    /// Writes an EQ file again from the saved settings, else from the curve
    /// in the old file, else flat. True when it was written.
    fn regenerate_eq_conf(&self, path: &Path, out: &Output, reason: &str) -> bool {
        // Before it is overwritten: without saved settings it is all there is.
        let old = files::read_text(path).unwrap_or_default();
        backup(path);
        let saved = self.load_eq_state(out.channel);
        let recover = saved.is_none();
        if let Some(s) = saved.or_else(|| parse::recover_eq(&old)) {
            let params = EqParams {
                bands: s.bands,
                basses_db: s.basses_db,
                voix_db: s.voix_db,
                aigus_db: s.aigus_db,
                boost_db: s.boost_db,
                smart_volume: s.smart_volume,
                target: Some(out.target.into()),
                output_path: Some(path.into()),
            };
            let result = self.write_eq_conf(out.channel, &params, true);
            let from = if recover { "from the curve in the file itself" } else { "from the last saved EQ state" };
            if recover && result.is_ok() {
                self.save_eq_state(out.channel, &params);
            }
            return repaired(path, from, reason, result);
        }
        let result = files::write_conf(path, &self.bypass_conf(out));
        if result.is_ok() && out.channel == "output" && !out.target.is_empty() {
            self.sync_output_setting_snapshot();
        }
        repaired(path, "as a flat bypass (no saved state)", reason, result)
    }

    /// Writes the Output channel's file for `wanted`, else for the external
    /// output configured now. ASM makes its links, so filter-chain need not be restarted.
    /// Returns the output, None when there is no suitable one.
    pub fn regenerate_output_conf(&self, wanted: Option<&str>, reason: &str) -> Option<String> {
        let (target, channels, position) = self.resolve_external_output(wanted);
        let out = Output {
            channel: "output",
            target: target.as_deref().unwrap_or_default(),
            layout: Layout::new(channels, &position),
            owns_link: true,
        };
        self.regenerate_eq_conf(&self.eq_conf_path("output"), &out, reason);
        target
    }

    fn regenerate_micro_conf(&self, path: &Path, reason: &str) -> bool {
        backup(path);
        if let Some(s) = self.load_micro_state() {
            let result = self.generate_sonar_micro_conf(&MicroParams {
                bands: s.bands,
                basses_db: s.basses_db,
                voix_db: s.voix_db,
                aigus_db: s.aigus_db,
                boost_db: s.boost_db,
                noise_canceling: s.noise_canceling.into(),
                noise_reduction: s.noise_reduction.into(),
                output_path: Some(path.into()),
            });
            return repaired(path, "from the last saved micro state", reason, result);
        }
        let result = files::write_conf(path, &self.bypass_micro_conf());
        repaired(path, "as a flat bypass (no saved state)", reason, result)
    }

    /// Writes the surround chain with its saved settings; true when written.
    fn regenerate_hesuvi_conf(&self, channel: &str, pct: (i64, i64)) -> bool {
        match self.generate_hesuvi_conf(pct.0, pct.1, None, channel) {
            Ok(text) => text.is_some(),
            Err(e) => {
                log::warn!("Could not write the HeSuVi config of {channel}: {e}");
                false
            }
        }
    }

    /// Removes our filter-chain files from PipeWire's own directory, where
    /// they would be loaded a second time; returns their names.
    fn purge_duplicate_confs(&self) -> Vec<String> {
        let ours: Vec<_> = confs(&self.conf_dir()).iter().map(|p| file_name(p)).collect();
        let mut removed = Vec::new();
        for path in confs(&self.sinks_conf_dir()) {
            let Ok(text) = files::read_text(&path) else { continue };
            let head: String = text.chars().take(512).collect();
            let name = file_name(&path);
            if !ours.contains(&name)
                && !head.contains("Auto-generated by Arctis Sound Manager")
                && !parse::has_version(&head)
            {
                if head.contains("libpipewire-module-filter-chain") {
                    log::warn!("foreign filter-chain conf in pipewire.conf.d left as is: {}", path.display());
                }
                continue;
            }
            match std::fs::remove_file(&path) {
                Ok(()) => removed.push(name),
                Err(e) => log::warn!("Could not remove duplicate conf {}: {e}", path.display()),
            }
        }
        removed
    }

    pub(crate) fn sonar_mode(&self) -> bool {
        files::read_text(&self.cfg(".eq_mode")).is_ok_and(|m| pyfmt::strip(&m) == "sonar")
    }

    /// Repairs every file that is missing, damaged or outdated. Returns
    /// whether something changed (filter-chain must be restarted) and whether
    /// PipeWire itself must be.
    pub fn check_and_fix_stale_configs(&self) -> (bool, bool) {
        if self.safe_mode_active() {
            log::info!("check_and_fix_stale_configs: safe mode active — skipping");
            return (false, false);
        }
        let (mut fixed, mut restart_pipewire) = (false, false);

        let purged = self.purge_duplicate_confs();
        if !purged.is_empty() {
            (fixed, restart_pipewire) = (true, true);
            if purged.contains(&hesuvi_conf_name("game")) && !self.hesuvi_conf_path("game").exists() {
                self.regenerate_hesuvi_conf("game", (50, 50));
                self.regenerate_hesuvi_conf("media", (50, 50));
            }
        }

        for channel in ["game", "media", "chat"] {
            let path = self.eq_conf_path(channel);
            let Ok(text) = files::read_text(&path) else { continue };
            let reason = if channel != "chat" && text.contains("audio.channels = 2") {
                "2ch, should be 8ch"
            } else if text.contains("label = gain") {
                "'label = gain'"
            } else if !parse::is_flat_bypass(&text) && self.eq_state_is_neutral(channel) {
                "identity EQ (flat bypass)"
            } else if parse::is_outdated(&text) && self.load_eq_state(channel).is_none() {
                "outdated conf, no saved state"
            } else {
                continue;
            };
            let target = if channel == "chat" { &self.physical_out_chat } else { SURROUND };
            let owns_link = self.owns_link(channel);
            let out = Output { channel, target, layout: Layout::of(channel), owns_link };
            fixed |= self.regenerate_eq_conf(&path, &out, reason);
        }

        fixed |= self.fix_micro_conf();

        let legacy = self.sinks_conf_dir().join(LEGACY_SINKS);
        if legacy.exists() {
            match std::fs::remove_file(&legacy) {
                Ok(()) => (fixed, restart_pipewire) = (true, true),
                Err(e) => log::error!("Failed to remove legacy static loopback config: {e}"),
            }
        }

        if self.sonar_mode() {
            fixed |= self.ensure_hrir_materialized("");
            fixed |= self.remove_unused_aux_confs();
            if self.device_attached() {
                for channel in self.spatial_channels() {
                    fixed |= self.fix_hesuvi_conf(channel);
                }
            }
            fixed |= self.ensure_sonar_eq_configs();
        }
        fixed |= self.sync_stream_mix_conf(None);
        for name in parse::PAUSE_ON_IDLE {
            fixed |= parse::ensure_pause_on_idle(&self.conf_dir().join(name));
        }
        (fixed, restart_pipewire)
    }

    /// Without the Aux channel its chains would run on silence (#460).
    fn remove_unused_aux_confs(&self) -> bool {
        if self.aux_enabled {
            return false;
        }
        let mut removed = false;
        for path in [self.eq_conf_path("aux"), self.hesuvi_conf_path("aux")] {
            match std::fs::remove_file(&path) {
                Ok(()) => {
                    log::info!("Aux is off: removed {} (#460)", file_name(&path));
                    removed = true;
                }
                Err(e) if e.kind() == io::ErrorKind::NotFound => {}
                Err(e) => log::warn!("Could not remove {}: {e}", path.display()),
            }
        }
        removed
    }

    fn fix_micro_conf(&self) -> bool {
        const WRONG: [&str; 5] =
            ["Audio/Source/Virtual", "Audio/Sink", "label = gain", "\"dfn:Input\"", "\"dfn:Output\""];
        const NO_TARGET: &str = "target.object  = \"\"";
        let path = self.micro_conf_path();
        if !path.exists() {
            return self.regenerate_micro_conf(&path, "conf missing");
        }
        let Ok(text) = files::read_text(&path) else { return false };
        if WRONG.iter().any(|w| text.contains(w)) {
            let reason = "wrong media.class, label=gain, or DeepFilterNet port names (#240)";
            return self.regenerate_micro_conf(&path, reason);
        }
        if self.physical_in.is_empty() || !text.contains(NO_TARGET) {
            return false;
        }
        let text = text.replace(NO_TARGET, &format!("target.object  = \"{}\"", self.physical_in));
        files::write_conf(&path, &text)
            .inspect_err(|e| log::warn!("Could not set the microphone in {}: {e}", path.display()))
            .is_ok()
    }

    fn fix_hesuvi_conf(&self, channel: &str) -> bool {
        let pct = self.load_spatial_pct(channel);
        let path = self.hesuvi_conf_path(channel);
        if path.exists() {
            let Ok(text) = files::read_text(&path) else { return false };
            let Some(reason) = self.hesuvi_stale_reason(&text, channel, pct) else { return false };
            log::warn!("HeSuVi config of {channel} stale ({reason}) — regenerating");
        }
        self.regenerate_hesuvi_conf(channel, pct)
    }

    fn hesuvi_stale_reason(&self, text: &str, channel: &str, pct: (i64, i64)) -> Option<String> {
        let dest = self.channel_destination(channel);
        Some(if !text.contains(&format!("node.target        = \"{dest}\"")) {
            "stale node.target".into()
        } else if parse::has_bare_ladspa(text) {
            "bare-name LADSPA plugin (issue #100)".into()
        } else if parse::is_outdated(text) {
            format!("predates ASM-CONF-VERSION {CONF_VERSION}")
        } else if parse::spatial_drift(text, pct.0, pct.1) {
            "Immersion/Distance changed (issue #169)".into()
        } else if parse::boost_drift(text, self.hesuvi_boost_db(channel)) {
            "Volume Boost changed (issue #237)".into()
        } else if parse::gain_drift(text, &self.load_channel_gains(channel)) {
            "per-channel gain changed".into()
        } else if self.speakers_drift(text, channel) {
            "speakers mode changed".into()
        } else if self.off_drift(text, channel) {
            "Spatial Audio off/on changed (#460)".into()
        } else {
            return None;
        })
    }

    /// Writes the missing and outdated EQ files of every channel; true when
    /// it wrote one.
    pub fn ensure_sonar_eq_configs(&self) -> bool {
        if self.safe_mode_active() {
            return false;
        }
        let channels = self.spatial_channels().iter().chain(&["chat", "output"]);
        // Every one of them, not only up to the first change.
        channels.filter(|channel| self.ensure_eq_conf(channel)).count() > 0
    }

    fn ensure_eq_conf(&self, channel: &str) -> bool {
        let path = self.eq_conf_path(channel);
        let (target, layout) = match channel {
            "chat" => (self.physical_out_chat.clone(), Layout::of(channel)),
            "output" => {
                let (sink, channels, position) = self.resolve_external_output(None);
                // Absent for now: the file keeps naming it, so expect that.
                let kept = if sink.is_none() && !self.external_output.is_empty() {
                    parse::written_target(&path).zip(parse::written_layout(&path))
                } else {
                    None
                };
                kept.unwrap_or_else(|| (sink.unwrap_or_default(), Layout { channels, position }))
            }
            _ => (SURROUND.into(), Layout::of(channel)),
        };
        let reason = if !path.exists() {
            "conf missing"
        } else {
            let Ok(text) = files::read_text(&path) else { return false };
            if !text.contains(&format!("audio.channels = {}", layout.channels)) {
                "wrong channel count"
            } else if !target.is_empty() && !text.contains(&format!("node.target         = \"{target}\"")) {
                if let Some(text) = parse::restore_target(&text, channel, &target) {
                    if let Err(e) = files::write_conf(&path, &text) {
                        log::warn!("Could not set the output in {}: {e}", path.display());
                        return false;
                    }
                    if channel == "output" {
                        self.sync_output_setting_snapshot();
                    }
                    return true;
                }
                "wrong target"
            } else if parse::is_outdated(&text) {
                "outdated conf version"
            } else {
                return false;
            }
        };
        let owns_link = self.owns_link(channel);
        self.regenerate_eq_conf(&path, &Output { channel, target: &target, layout, owns_link }, reason)
    }

    /// Writes every surround chain with the current settings; true when
    /// filter-chain must be restarted for it. `live_apply` (channel, old and
    /// new text) may push a change into the running chain instead, and says
    /// whether it did.
    pub fn regenerate_hesuvi_if_changed(
        &self, mut live_apply: Option<LiveApply>,
    ) -> bool {
        if !self.device_attached() {
            return false;
        }
        self.ensure_hrir_materialized("");
        let mut changed = false;
        for channel in self.spatial_channels() {
            let (immersion, distance) = self.load_spatial_pct(channel);
            let old = files::read_text(&self.hesuvi_conf_path(channel)).ok();
            let new = match self.generate_hesuvi_conf(immersion, distance, None, channel) {
                Ok(Some(new)) if old.as_ref() != Some(&new) => new,
                Ok(_) => continue,
                Err(e) => {
                    log::warn!("Could not write the HeSuVi config of {channel}: {e}");
                    continue;
                }
            };
            let applied = match (&old, &mut live_apply) {
                (Some(old), Some(apply)) => apply(channel, old, &new),
                _ => false,
            };
            changed |= !applied;
        }
        changed
    }

    #[cfg(test)]
    pub(crate) fn backup_conf(&self, path: &Path) -> Option<PathBuf> {
        backup(path)
    }
}
