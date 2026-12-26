//! What the loopback operations reach the rest of the daemon through.

use crate::{Sonar, balance};
use anyhow::Result;
use asm_general::Settings;
use asm_loopback::{Backend, StaleConfigs};
use asm_pw::{Tools, node_ports, pw_node_exists, resolve_unique_node_id};
use asm_svc::{Controller, Opts};
use std::sync::Arc;

const PORT_WAIT_S: f64 = 0.3;

pub struct Links {
    pub(crate) tools: Arc<Tools>,
    pub(crate) services: Arc<Controller>,
    pub(crate) general: Arc<Settings>,
    pub(crate) sonar: Arc<dyn Sonar>,
}

impl Backend for Links {
    fn ensure_loopback_link(&self, playback: &str, target: &str) -> Result<bool> {
        // A loopback just started gets its node and both ports a moment
        // later, one by one.
        let deadline = self.tools.clock.monotonic() + PORT_WAIT_S;
        while self.tools.clock.monotonic() < deadline {
            let seen = self.tools.graph_generation();
            let data = self.tools.pw_dump();
            let node = resolve_unique_node_id(&data, playback);
            if node.is_some_and(|id| node_ports(&data, id, "out").len() >= 2) {
                break;
            }
            self.tools.wait_graph(seen, 0.05);
        }
        Ok(self.tools.ensure_loopback_link(playback, target, None).0)
    }
    fn node_exists(&self, name: &str) -> Result<bool> {
        Ok(pw_node_exists(name, &self.tools.pw_dump()))
    }
    fn graph_generation(&self) -> u64 {
        self.tools.graph_generation()
    }
    fn wait_graph(&self, seen: u64, seconds: f64) {
        self.tools.wait_graph(seen, seconds);
    }
    fn restart(&self, services: &[&str], timeout_s: f64, force: bool) -> Result<()> {
        let opts = Opts::timeout(timeout_s);
        self.services.restart(if force { opts.force() } else { opts }, services);
        Ok(())
    }
    fn check_and_fix_stale_configs(&self) -> Result<StaleConfigs> {
        Ok(self.sonar.check_and_fix_stale_configs())
    }
    fn apply_spatial_audio_change(&self) -> Result<bool> {
        Ok(self.sonar.apply_spatial_audio_change())
    }
    fn ensure_spatial_eq_links(&self, channels: Option<&[String]>) -> Result<()> {
        let all;
        let channels = match channels {
            Some(c) => c,
            None => {
                all = self.sonar.spatial_channels();
                &all
            }
        };
        self.sonar.ensure_spatial_eq_links(channels, None, &[]).map(drop)
    }
    fn spatial_channels(&self) -> Result<Vec<String>> {
        Ok(self.sonar.spatial_channels())
    }
    fn streamer_mode_enabled(&self) -> Result<bool> {
        Ok(self.general.get_bool("streamer_mode"))
    }
    fn sync_stream_mix_conf(&self, enabled: bool) -> Result<bool> {
        Ok(self.sonar.sync_stream_mix_conf(enabled))
    }
    fn restart_filter_chain(&self) -> Result<()> {
        self.sonar.restart_filter_chain()
    }
    fn ensure_physical_output_links(&self) -> Result<()> {
        self.sonar.ensure_physical_output_links(None, &[]).map(drop)
    }
    fn ensure_micro_capture_link(&self) -> Result<()> {
        self.sonar.ensure_micro_capture_link(&self.tools.pw_dump()).map(drop)
    }
    fn ensure_stream_mix_links(&self) -> Result<()> {
        self.sonar.ensure_stream_mix_links(&self.tools.pw_dump()).map(drop)
    }
    fn apply_stream_mix(&self) -> Result<bool> {
        Ok(self.sonar.apply_stream_mix())
    }
    fn regenerate_hesuvi_if_changed(&self) -> Result<bool> {
        Ok(self.sonar.regenerate_hesuvi_if_changed())
    }
    fn apply_output_balance(&self, sinks: &[String], current: Option<[f64; 2]>) -> Result<bool> {
        Ok(balance::apply(&self.tools, sinks, balance::levels(&self.general), current)?)
    }
}
