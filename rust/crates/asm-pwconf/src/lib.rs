//! The PipeWire filter-chain configuration ASM writes: the Sonar EQ chains,
//! the microphone chain, the HeSuVi surround chains and the Streamer mode mix.
//! Also their state files, and the parsing that decides when a file must be
//! written again. The generated text is compared byte for byte with what
//! earlier versions wrote, so its layout is part of the contract.
//!
//! Nothing here runs a command: what depends on the running system comes in
//! through [`Env`] and its [`Host`].

// 0.7071 is what the files say, not an attempt at 1/√2.
#![allow(clippy::approx_constant)]

mod eq;
mod files;
mod hesuvi;
mod micro;
mod parse;
mod stale;
mod state;
mod stream_mix;
mod text;

pub use eq::{CompressorParams, EqBand, EqParams, MACROS, active, headroom_db, smart_volume};
pub use files::{replace_file, write_conf};
pub use hesuvi::{
    DEFAULT_HRIR_ID, Gains, HESUVI_CHANNELS, downmix_input_node, downmix_output_node,
    hesuvi_conf_name, hesuvi_input_node, hesuvi_output_node, levels_input_node, levels_output_node,
};
pub use micro::MicroParams;
pub use stale::LiveApply;
pub use state::{EqState, MicroState};
pub use stream_mix::{
    STREAM_CHANNELS, STREAM_MIX_INPUT_NODE, STREAM_MIX_OUTPUT_NODE, StreamChannelState, stream_gain,
    stream_mix_controls,
};

use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::{Arc, Mutex};

/// What the generators ask the running system. The defaults find nothing.
pub trait Host: Send + Sync {
    /// The value to write after `plugin =` for a LADSPA library such as
    /// "sc4m_1916.so"; None when it is not installed.
    fn ladspa(&self, _library: &str) -> Option<String> {
        None
    }
    fn deep_filter(&self) -> Option<String> {
        None
    }
    /// node.name and channel count of the sink for the external output
    /// `wanted` ("" picks one).
    fn external_sink(&self, _wanted: &str) -> Option<(String, u32)> {
        None
    }
    /// The node now standing for a saved output device: itself, or its name
    /// under another card profile.
    fn output_node(&self, _name: &str) -> Option<String> {
        None
    }
    /// The bundled WAV of a valid HRIR id.
    fn hrir_wav(&self, _id: &str) -> Option<PathBuf> {
        None
    }
}

struct NoHost;
impl Host for NoHost {}

/// Everything the generators depend on. Empty strings mean "not set".
#[derive(Clone)]
pub struct Env {
    pub home: PathBuf,

    /// The headset's nodes; it counts as attached when it has an output.
    pub physical_out_game: String,
    pub physical_out_chat: String,
    pub physical_in: String,
    /// Without the "SteelSeries " prefix.
    pub device_name: String,
    /// What names the channels, `device_name` when empty.
    pub channel_label: String,

    pub aux_enabled: bool,
    pub streamer_mode: bool,
    /// The `external_output_device` setting.
    pub external_output: String,
    pub hrir_id: String,

    /// Set while filter-chain runs without our files; the marker file on
    /// disk counts too.
    pub safe_mode: bool,

    pub host: Arc<dyn Host>,
    /// The absent output last logged per channel. Clones share it.
    absent: Arc<Mutex<HashMap<String, String>>>,
}

impl Env {
    pub fn new(home: impl Into<PathBuf>) -> Self {
        Env {
            home: home.into(),
            physical_out_game: String::new(),
            physical_out_chat: String::new(),
            physical_in: String::new(),
            device_name: String::new(),
            channel_label: String::new(),
            aux_enabled: false,
            streamer_mode: false,
            external_output: String::new(),
            hrir_id: String::new(),
            safe_mode: false,
            host: Arc::new(NoHost),
            absent: Arc::default(),
        }
    }

    pub fn device_attached(&self) -> bool {
        !self.physical_out_game.is_empty() || !self.physical_out_chat.is_empty()
    }

    /// The channels with a surround chain of their own.
    pub fn spatial_channels(&self) -> &'static [&'static str] {
        if self.aux_enabled { &["game", "media", "aux"] } else { &["game", "media"] }
    }

    /// Whether ASM itself links the output of this channel's EQ.
    pub(crate) fn owns_link(&self, channel: &str) -> bool {
        channel == "chat" || self.spatial_channels().contains(&channel)
    }

    /// Remembers what is missing for `channel` (its saved output, "" = it is
    /// present again); true when that is news.
    pub fn note_absent(&self, channel: &str, saved: &str) -> bool {
        let mut last = self.absent.lock().unwrap_or_else(|e| e.into_inner());
        last.insert(channel.into(), saved.into()).unwrap_or_default() != saved
    }

    // ── paths ───────────────────────────────────────────────────────────────

    pub(crate) fn cfg(&self, name: &str) -> PathBuf {
        self.home.join(".config/arctis_manager").join(name)
    }

    /// Where filter-chain reads our chains from.
    pub fn conf_dir(&self) -> PathBuf {
        self.home.join(".config/pipewire/filter-chain.conf.d")
    }

    /// PipeWire's own directory, where older versions left files.
    pub(crate) fn sinks_conf_dir(&self) -> PathBuf {
        self.home.join(".config/pipewire/pipewire.conf.d")
    }

    /// The WAV every surround convolver loads.
    pub fn hrir_dest(&self) -> PathBuf {
        self.home.join(".local/share/pipewire/hrir_hesuvi/hrir.wav")
    }

    pub fn safe_mode_marker(&self) -> PathBuf {
        self.cfg("filter_chain_safe_mode.json")
    }

    pub(crate) fn safe_mode_active(&self) -> bool {
        self.safe_mode || self.safe_mode_marker().exists()
    }

    pub fn eq_conf_path(&self, channel: &str) -> PathBuf {
        self.conf_dir().join(format!("sonar-{channel}-eq.conf"))
    }

    pub fn micro_conf_path(&self) -> PathBuf {
        self.eq_conf_path("micro")
    }

    pub fn hesuvi_conf_path(&self, channel: &str) -> PathBuf {
        self.conf_dir().join(hesuvi_conf_name(channel))
    }

    pub fn stream_mix_conf_path(&self) -> PathBuf {
        self.conf_dir().join("sonar-stream-mix.conf")
    }
}

#[cfg(test)]
mod tests;
