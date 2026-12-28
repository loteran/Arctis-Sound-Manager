//! The Sonar runtime as the rest of the daemon uses it.

use crate::lock;
use anyhow::Result;
use asm_devstate::State as DeviceState;
use asm_general::Settings;
use asm_loopback::StaleConfigs;
use asm_pw::{Dump, Tools, external_destinations};
use asm_sonarrt::Runtime;
use std::sync::{Arc, Mutex};

/// What [`crate::Core`] needs besides what the watchdog does.
pub trait Sonar: asm_watchdog::Sonar {
    fn safe_mode_armed(&self) -> bool;
    fn maybe_recover_from_safe_mode(&self);
    fn reset_filter_chain_safe_mode(&self);
    /// The microphone feeding the EQ; None when nothing does.
    fn resolve_micro_input_source(&self) -> Option<String>;
    /// The output a channel plays to: the chosen one while it is there, else
    /// the headset. `data` None is the graph now.
    fn channel_destination(&self, channel: &str, data: Option<&Dump>) -> String;
    /// [`Runtime::remembered_output`].
    fn remembered_output(&self) -> (String, String);
    /// The setting only names the Output channel's device differently: its
    /// file stays.
    fn output_renamed(&self);
    /// [`Runtime::restore_automatic_output`].
    fn restore_automatic_output(&self, device: &str);
    fn ensure_max_channels_pass(&self, data: &Dump);
    fn check_and_fix_stale_configs(&self) -> StaleConfigs;
    /// Whether filter-chain was restarted for it.
    fn apply_spatial_audio_change(&self) -> bool;
    fn sync_stream_mix_conf(&self, enabled: bool) -> bool;
    fn apply_stream_mix(&self) -> bool;
    fn regenerate_hesuvi_if_changed(&self) -> bool;
}

pub struct SonarRuntime {
    /// Held over a whole call: the runtime does one thing at a time.
    runtime: Mutex<Runtime>,
    tools: Arc<Tools>,
    general: Arc<Settings>,
    device: &'static DeviceState,
}

impl SonarRuntime {
    pub fn new(runtime: Runtime, general: Arc<Settings>, device: &'static DeviceState) -> Self {
        SonarRuntime { tools: runtime.tools.clone(), runtime: Mutex::new(runtime), general, device }
    }

    /// Runs `f` on the runtime, which knows the headset and settings of now.
    fn with<T>(&self, f: impl FnOnce(&mut Runtime) -> T) -> T {
        let mut rt = lock(&self.runtime);
        rt.env.physical_out_game = self.device.physical_out_game();
        rt.env.physical_out_chat = self.device.physical_out_chat();
        rt.env.physical_in = self.device.physical_in();
        rt.env.device_name = self.device.device_name();
        rt.env.channel_label = self.device.channel_label();
        rt.env.aux_enabled = self.general.get_bool("aux_enabled");
        rt.env.streamer_mode = self.general.get_bool("streamer_mode");
        rt.env.external_output = self.general.get_str("external_output_device");
        rt.env.hrir_id = self.general.get_str("hrir_id");
        rt.micro_input_source = self.general.get_str("micro_input_source");
        f(&mut rt)
    }

    /// The external outputs got other names: writes the chains that play
    /// there again once the old ones are gone.
    fn follow_sink_rename(&self, old: &[String]) {
        let deadline = self.tools.clock.monotonic() + 6.0;
        while self.tools.clock.monotonic() < deadline {
            let seen = self.tools.graph_generation();
            if !self.tools.sink_list_wrapper().iter().any(|s| old.contains(&s.name)) {
                break;
            }
            self.tools.wait_graph(seen, 0.5);
        }
        self.tools.clock.sleep(0.5);
        self.with(|rt| {
            if rt.env.ensure_sonar_eq_configs() {
                log::info!("Output conf regenerated for the new profile; reloading the filter-chain");
                rt.restart_filter_chain();
            }
        });
    }
}

impl asm_watchdog::Sonar for SonarRuntime {
    fn spatial_channels(&self) -> Vec<String> {
        self.with(|rt| rt.env.spatial_channels().iter().map(|c| c.to_string()).collect())
    }
    fn ensure_spatial_eq_links(&self, channels: &[String], data: Option<&Dump>, skip: &[String]) -> Result<bool> {
        Ok(self.with(|rt| rt.ensure_spatial_eq_links(Some(channels), data, skip).values().all(|ok| *ok)))
    }
    fn ensure_physical_output_links(&self, data: Option<&Dump>, skip: &[String]) -> Result<bool> {
        Ok(self.with(|rt| rt.ensure_physical_output_links(data, skip).values().all(|ok| *ok)))
    }
    fn ensure_micro_capture_link(&self, data: &Dump) -> Result<bool> {
        Ok(self.with(|rt| rt.ensure_micro_capture_link(Some(data))))
    }
    fn ensure_stream_mix_links(&self, data: &Dump) -> Result<bool> {
        Ok(self.with(|rt| rt.ensure_stream_mix_links(Some(data))))
    }
    fn release_physical_output_links(&self, data: &Dump) -> Result<usize> {
        Ok(self.with(|rt| rt.release_physical_output_links(Some(data))))
    }
    fn ensure_filter_chain_healthy(&self, data: Option<&Dump>) -> Result<()> {
        self.with(|rt| data.is_some_and(|d| rt.effects_loaded(d)) || rt.ensure_filter_chain_healthy());
        Ok(())
    }
    fn ensure_sonar_eq_configs(&self) -> Result<bool> {
        Ok(self.with(|rt| rt.env.ensure_sonar_eq_configs()))
    }
    fn restart_filter_chain(&self) -> Result<()> {
        self.with(Runtime::restart_filter_chain);
        Ok(())
    }
    fn mark_link_permission_fallback(&self, channel: &str) -> Result<bool> {
        Ok(self.with(|rt| rt.env.mark_link_permission_fallback(channel)))
    }
}

impl Sonar for SonarRuntime {
    fn safe_mode_armed(&self) -> bool {
        self.with(|rt| rt.is_filter_chain_safe_mode_armed())
    }
    fn maybe_recover_from_safe_mode(&self) {
        self.with(Runtime::maybe_recover_from_safe_mode);
    }
    fn reset_filter_chain_safe_mode(&self) {
        self.with(Runtime::reset_filter_chain_safe_mode);
    }
    fn resolve_micro_input_source(&self) -> Option<String> {
        self.with(|rt| rt.resolve_micro_input_source().map(str::to_string))
    }
    fn channel_destination(&self, channel: &str, data: Option<&Dump>) -> String {
        self.with(|rt| rt.channel_destination(channel, data))
    }
    fn remembered_output(&self) -> (String, String) {
        self.with(|rt| rt.remembered_output())
    }
    fn output_renamed(&self) {
        self.with(|rt| rt.env.sync_output_setting_snapshot());
    }
    fn restore_automatic_output(&self, device: &str) {
        self.with(|rt| rt.restore_automatic_output(device));
    }
    fn ensure_max_channels_pass(&self, data: &Dump) {
        let widest = self.general.get("external_max_channels").as_bool().unwrap_or(true);
        let destinations = || {
            self.with(|rt| {
                let channels = rt.env.spatial_channels();
                let channels: Vec<String> =
                    channels.iter().map(|c| rt.channel_destination(c, Some(data))).collect();
                let output = rt.get_configured_external_output();
                external_destinations(&rt.env.physical_out_game, &rt.env.physical_out_chat, &output, &channels)
            })
        };
        self.tools
            .ensure_max_channels_pass(Some(data), widest, destinations, |old| self.follow_sink_rename(old));
    }
    fn check_and_fix_stale_configs(&self) -> StaleConfigs {
        let (fixed, needs_pipewire_restart) = self.with(|rt| rt.env.check_and_fix_stale_configs());
        StaleConfigs { fixed, needs_pipewire_restart }
    }
    fn apply_spatial_audio_change(&self) -> bool {
        self.with(Runtime::apply_spatial_audio_change)
    }
    fn sync_stream_mix_conf(&self, enabled: bool) -> bool {
        self.with(|rt| rt.env.sync_stream_mix_conf(Some(enabled)))
    }
    fn apply_stream_mix(&self) -> bool {
        self.with(|rt| rt.apply_stream_mix())
    }
    fn regenerate_hesuvi_if_changed(&self) -> bool {
        self.with(|rt| rt.regenerate_hesuvi_if_changed(false))
    }
}
