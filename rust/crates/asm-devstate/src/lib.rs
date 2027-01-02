//! What is known of the connected headset's audio side: set by the engine
//! when a device is detected, read by whoever builds the audio graph. The
//! functions of this crate act on [`DEFAULT`].

use std::sync::{Mutex, MutexGuard, PoisonError};

const DEFAULT_SPATIAL_ENGINE: &str = "hesuvi";

struct Device {
    out_game: String,
    out_chat: String,
    input: String,
    /// None: the default engine.
    spatial_engine: Option<String>,
    name: String,
    channel_label: String,
}

const NONE: Device = Device {
    out_game: String::new(),
    out_chat: String::new(),
    input: String::new(),
    spatial_engine: None,
    name: String::new(),
    channel_label: String::new(),
};

pub struct State(Mutex<Device>);

/// The process-wide state.
pub static DEFAULT: State = State::new();

impl Default for State {
    fn default() -> Self {
        State::new()
    }
}

impl State {
    pub const fn new() -> State {
        State(Mutex::new(NONE))
    }

    fn lock(&self) -> MutexGuard<'_, Device> {
        self.0.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// `out_game`, `out_chat` and `input` are PipeWire node names. Without a
    /// `channel_label` the device name labels the channels.
    pub fn set_current_device(
        &self,
        out_game: &str,
        out_chat: &str,
        input: &str,
        spatial_engine: &str,
        device_name: &str,
        channel_label: &str,
    ) {
        let name = device_name.replace("SteelSeries ", "");
        log::info!("Device state: {name} | out_game={out_game} | out_chat={out_chat} | engine={spatial_engine}");
        *self.lock() = Device {
            out_game: out_game.into(),
            out_chat: out_chat.into(),
            input: input.into(),
            spatial_engine: Some(spatial_engine.into()),
            channel_label: if channel_label.is_empty() { name.clone() } else { channel_label.into() },
            name,
        };
    }

    pub fn clear(&self) {
        *self.lock() = NONE;
    }

    pub fn is_device_set(&self) -> bool {
        !self.physical_out().is_empty()
    }

    pub fn physical_out_game(&self) -> String {
        self.lock().out_game.clone()
    }

    pub fn physical_out_chat(&self) -> String {
        self.lock().out_chat.clone()
    }

    /// The game output, else the chat one.
    pub fn physical_out(&self) -> String {
        let d = self.lock();
        if d.out_game.is_empty() { d.out_chat.clone() } else { d.out_game.clone() }
    }

    pub fn physical_in(&self) -> String {
        self.lock().input.clone()
    }

    /// The microphone, which can show up after the outputs.
    pub fn set_physical_in(&self, node: &str) {
        self.lock().input = node.into();
    }

    pub fn spatial_engine(&self) -> String {
        self.lock().spatial_engine.clone().unwrap_or_else(|| DEFAULT_SPATIAL_ENGINE.into())
    }

    /// Without the brand.
    pub fn device_name(&self) -> String {
        self.lock().name.clone()
    }

    pub fn channel_label(&self) -> String {
        self.lock().channel_label.clone()
    }
}

pub fn set_current_device(
    out_game: &str,
    out_chat: &str,
    input: &str,
    spatial_engine: &str,
    device_name: &str,
    channel_label: &str,
) {
    DEFAULT.set_current_device(out_game, out_chat, input, spatial_engine, device_name, channel_label);
}

pub fn clear() {
    DEFAULT.clear();
}

pub fn is_device_set() -> bool {
    DEFAULT.is_device_set()
}

pub fn physical_out_game() -> String {
    DEFAULT.physical_out_game()
}

pub fn physical_out_chat() -> String {
    DEFAULT.physical_out_chat()
}

pub fn physical_in() -> String {
    DEFAULT.physical_in()
}

pub fn channel_label() -> String {
    DEFAULT.channel_label()
}
