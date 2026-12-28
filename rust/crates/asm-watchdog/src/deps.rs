//! What the watchdog needs of the rest of the daemon.

use anyhow::Result;
use asm_base::Value;
use asm_loopback::{DeviceState, Manager, Spec};
use asm_pw::{Dump, LinkOutcome, Sink, Tools};
use std::sync::mpsc::{self, RecvTimeoutError};
use std::time::Duration;

/// The daemon's core.
pub trait Engine: Send + Sync {
    fn stopping(&self) -> bool;
    /// Another number each time the loopbacks were set up anew.
    fn session_id(&self) -> u64;
    /// A general setting, Null when missing.
    fn setting(&self, name: &str) -> Value;
    fn is_device_online(&self) -> bool;
    fn have_device(&self) -> bool;
    /// The headset's (vendor, product).
    fn device_ids(&self) -> Option<(i64, i64)>;
    /// Whether the device is the generic one.
    fn device_generic(&self) -> bool;

    /// The headset's outputs.
    fn device_state(&self) -> DeviceState;
    /// The headset's microphone, "" while it has none.
    fn physical_in(&self) -> String;
    /// Changes nothing else of the device state.
    fn set_physical_in(&self, node: &str);
    /// Looks once for the headset's microphone, without waiting.
    fn discover_physical_in(&self, vendor: i64, product: i64) -> Option<String>;

    /// Notes that the saved disconnect device is `node` now.
    fn remember_disconnect_node(&self, device: &str, node: &str);
    /// Starts the channels that are switched on but have no loopback; whether
    /// there were any.
    fn start_missing_channels(&self) -> bool;
    /// Whether the Sonar EQ chains are in use.
    fn eq_mode_is_sonar(&self) -> bool;

    fn queue_volume_restore(&self, channels: &[String]);
    fn mark_volume_restore(&self, channel: &str);
    fn process_volume_restore(&self);
    /// Whether the graph could be read this tick.
    fn audio_health_tick(&self, ok: bool);
    fn apply_output_balance(&self);
    fn bluetooth_tick(&self, now: f64);
    /// `asm_loopback::current_socket_signature`; None when it cannot be told.
    fn pipewire_socket_signature(&self) -> Option<String>;
    fn streamer_mode(&self) -> bool;
    fn ensure_max_channels_pass(&self, data: &Dump);
    fn reapply_routing_overrides(&self);
    fn pw_dump_or_none(&self) -> Option<Dump>;
    /// In the graph as it is now.
    fn pw_node_exists(&self, name: &str) -> Result<bool>;
    /// Aims the sinks that feed no EQ at the outputs chosen for them (#483).
    fn retarget_simple_loopbacks(&self, data: &Dump);
    /// `asm_pw::Tools::ensure_loopback_link`.
    fn ensure_loopback_link(
        &self, playback: &str, target: &str, data: &Dump,
    ) -> Result<(bool, Option<LinkOutcome>)>;
    fn apply_stream_mix(&self) -> Result<bool>;
    fn restart_service(&self, name: &str, timeout_s: f64) -> Result<()>;
    /// Runs `f` on the queue for actions on the audio server, and waits.
    fn run_audio_action(&self, f: Box<dyn FnOnce() + Send>, timeout_s: f64) -> Result<(), ActionTimeout>;
}

/// The audio server did not answer in time.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct ActionTimeout;

/// The loopback processes.
pub trait Loopbacks: Send + Sync {
    fn specs(&self) -> Vec<Spec>;
    fn restart_dead(&self, skip: &[&str]) -> Vec<String>;
    fn is_running(&self, channel: &str) -> bool;
    fn recreate(&self, spec: Spec) -> Result<()>;
    fn recreate_all(&self, specs: Vec<Spec>) -> Result<()>;
}

impl Loopbacks for Manager {
    fn specs(&self) -> Vec<Spec> {
        Manager::specs(self)
    }
    fn restart_dead(&self, skip: &[&str]) -> Vec<String> {
        Manager::restart_dead(self, skip)
    }
    fn is_running(&self, channel: &str) -> bool {
        Manager::is_running(self, channel)
    }
    fn recreate(&self, spec: Spec) -> Result<()> {
        Ok(self.start(spec)?)
    }
    fn recreate_all(&self, specs: Vec<Spec>) -> Result<()> {
        Ok(Manager::recreate_all(self, specs)?)
    }
}

/// The Sonar runtime. The `ensure_*` calls say whether every link they are
/// for is in place; `data` None is the graph now, and `skip` are targets
/// that stay unlinked.
pub trait Sonar: Send + Sync {
    fn spatial_channels(&self) -> Vec<String>;
    fn ensure_spatial_eq_links(
        &self, channels: &[String], data: Option<&Dump>, skip: &[String],
    ) -> Result<bool>;
    fn ensure_physical_output_links(&self, data: Option<&Dump>, skip: &[String]) -> Result<bool>;
    fn ensure_micro_capture_link(&self, data: &Dump) -> Result<bool>;
    fn ensure_stream_mix_links(&self, data: &Dump) -> Result<bool>;
    /// Returns how many links it cut.
    fn release_physical_output_links(&self, data: &Dump) -> Result<usize>;
    /// Asks the service manager, unless `data` shows every effect running.
    fn ensure_filter_chain_healthy(&self, data: Option<&Dump>) -> Result<()>;
    /// Whether any had to be written.
    fn ensure_sonar_eq_configs(&self) -> Result<bool>;
    fn restart_filter_chain(&self) -> Result<()>;
    /// Whether the channel was not marked before.
    fn mark_link_permission_fallback(&self, channel: &str) -> Result<bool>;
}

pub trait Pulse: Send + Sync {
    fn redirect_audio(&self, output: &str);
    fn get_default_device(&self) -> Option<Sink>;
    fn sink_list_wrapper(&self) -> Vec<Sink>;
}

impl Pulse for Tools {
    fn redirect_audio(&self, output: &str) {
        Tools::redirect_audio(self, output);
    }
    fn get_default_device(&self) -> Option<Sink> {
        Tools::get_default_device(self)
    }
    fn sink_list_wrapper(&self) -> Vec<Sink> {
        Tools::sink_list_wrapper(self)
    }
}

/// Stops a timer that has not run out.
pub type Cancel = Box<dyn FnOnce() + Send>;

pub trait Timers: Send + Sync {
    /// Runs `f` on another thread after `seconds`.
    fn after(&self, seconds: f64, f: Box<dyn FnOnce() + Send>) -> Cancel;
}

/// One sleeping thread per timer.
pub struct ThreadTimers;

impl Timers for ThreadTimers {
    fn after(&self, seconds: f64, f: Box<dyn FnOnce() + Send>) -> Cancel {
        let (cancel, cancelled) = mpsc::channel::<()>();
        std::thread::spawn(move || {
            if cancelled.recv_timeout(Duration::from_secs_f64(seconds)) == Err(RecvTimeoutError::Timeout) {
                f();
            }
        });
        Box::new(move || drop(cancel))
    }
}
