//! What the watchdog sees of the core.

use crate::{Core, lock};
use anyhow::Result;
use asm_base::Value;
use asm_loopback::{DeviceState, current_socket_signature};
use asm_pw::{Dump, LinkOutcome, pw_node_exists};
use asm_svc::Opts;
use asm_watchdog::{ActionTimeout, Engine};

impl Engine for Core {
    fn stopping(&self) -> bool {
        Core::stopping(self)
    }
    fn session_id(&self) -> u64 {
        lock(&self.state).session
    }
    fn setting(&self, name: &str) -> Value {
        self.parts.general.get(name)
    }
    fn is_device_online(&self) -> bool {
        let engine = lock(&self.state).engine.clone();
        match engine {
            Some(e) => e.online(),
            None => {
                self.parts.general.get_bool("generic_device_mode")
                    && !self.parts.device.physical_out_game().is_empty()
            }
        }
    }
    fn have_device(&self) -> bool {
        lock(&self.state).engine.is_some()
    }
    fn device_ids(&self) -> Option<(i64, i64)> {
        lock(&self.state).engine.as_ref().map(|e| (e.profile.vendor_id, e.product_id))
    }
    fn device_generic(&self) -> bool {
        lock(&self.state).profile.as_ref().is_some_and(|p| p.generic)
    }
    fn device_state(&self) -> DeviceState {
        Core::device_state(self)
    }
    fn physical_in(&self) -> String {
        self.parts.device.physical_in()
    }
    fn set_physical_in(&self, node: &str) {
        self.parts.device.set_physical_in(node);
    }
    fn discover_physical_in(&self, vendor: i64, product: i64) -> Option<String> {
        let ids = {
            let st = lock(&self.state);
            let p = st.profile.as_ref()?;
            [&p.product_ids[..], &p.audio_product_ids[..]].concat()
        };
        let ids = if ids.is_empty() { vec![product] } else { ids };
        self.parts.tools.get_physical_source(vendor, Some(&ids)).map(|s| s.name)
    }
    fn remember_disconnect_node(&self, device: &str, node: &str) {
        const NODE: &str = "redirect_audio_on_disconnect_node";
        const NODE_FOR: &str = "redirect_audio_on_disconnect_node_for";
        let general = &self.parts.general;
        if general.get_str(NODE) == node && general.get_str(NODE_FOR) == device {
            return;
        }
        let noted = general.set(NODE, node).and_then(|()| {
            // Saving read the file, where the GUI may have put another device.
            if general.get_str("redirect_audio_on_disconnect_device") == device {
                general.set(NODE_FOR, device)
            } else {
                general.set(NODE_FOR, Value::Null)
            }
        });
        if let Err(e) = noted {
            log::debug!("could not note the disconnect device's node: {e}");
        }
    }
    fn start_missing_channels(&self) -> bool {
        Core::start_missing_channels(self)
    }
    fn eq_mode_is_sonar(&self) -> bool {
        Core::eq_mode_is_sonar(self)
    }
    fn queue_volume_restore(&self, channels: &[String]) {
        self.queue_volumes(channels.iter().cloned());
    }
    fn mark_volume_restore(&self, channel: &str) {
        self.queue_volumes([channel.to_string()]);
    }
    fn process_volume_restore(&self) {
        self.restore_volumes();
    }
    fn audio_health_tick(&self, ok: bool) {
        let auto = self.parts.general.get("auto_repair_audio").as_bool().unwrap_or(true);
        // Its nodes in the graph answer for it; asking the service manager
        // starts a program each time.
        let runs = || self.parts.tools.pw_dump_or_none().is_some_and(|d| asm_pw::has_effects(&d));
        self.parts.health.tick(ok, self.queue.timeouts(), auto, |s| runs() || self.parts.services.is_active(s));
        self.recheck_missing();
    }
    fn apply_output_balance(&self) {
        self.apply_balance();
    }
    fn bluetooth_tick(&self, now: f64) {
        self.bluetooth.tick(&self.channel_outputs(), |n| pw_node_exists(n, &self.parts.tools.pw_dump()), now);
    }
    fn pipewire_socket_signature(&self) -> Option<String> {
        Some(current_socket_signature())
    }
    fn streamer_mode(&self) -> bool {
        self.parts.general.get_bool("streamer_mode")
    }
    fn ensure_max_channels_pass(&self, data: &Dump) {
        self.parts.sonar.ensure_max_channels_pass(data);
    }
    fn reapply_routing_overrides(&self) {
        self.parts.tools.reapply_routing_overrides(6.0);
    }
    fn pw_dump_or_none(&self) -> Option<Dump> {
        self.parts.tools.pw_dump_or_none()
    }
    fn pw_node_exists(&self, name: &str) -> Result<bool> {
        Ok(pw_node_exists(name, &self.parts.tools.pw_dump()))
    }
    fn retarget_simple_loopbacks(&self, data: &Dump) {
        Core::retarget_simple_loopbacks(self, Some(data));
    }
    fn ensure_loopback_link(
        &self, playback: &str, target: &str, data: &Dump,
    ) -> Result<(bool, Option<LinkOutcome>)> {
        Ok(self.parts.tools.ensure_loopback_link(playback, target, Some(data)))
    }
    fn apply_stream_mix(&self) -> Result<bool> {
        Ok(self.parts.sonar.apply_stream_mix())
    }
    fn restart_service(&self, name: &str, timeout_s: f64) -> Result<()> {
        self.parts.services.restart(Opts::timeout(timeout_s), &[name]);
        Ok(())
    }
    fn run_audio_action(&self, f: Box<dyn FnOnce() + Send>, timeout_s: f64) -> Result<(), ActionTimeout> {
        self.queue.run(f, timeout_s)
    }
}
