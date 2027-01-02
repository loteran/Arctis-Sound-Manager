//! The service loop: a pass whenever streams or sinks change, and every few
//! seconds in any case.

use crate::Router;
use asm_pw::{Dump, Live, is_asm_internal_stream};
use std::collections::HashSet;
use std::hash::{DefaultHasher, Hash, Hasher};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

const EVENT_TIMEOUT_S: f64 = 5.0;
/// Lets what belongs together arrive.
const EVENT_DEBOUNCE_S: f64 = 0.15;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Wake {
    /// Something changed, or the time is up.
    Tick,
    Disconnected,
    Stop,
}

pub trait Events {
    /// Waits for the audio server; false when told to stop.
    fn connect(&mut self) -> bool;
    /// Waits for a change, at most `timeout` seconds.
    fn listen(&mut self, timeout: f64) -> Wake;
}

impl Router {
    /// Runs until `events` says to stop.
    pub fn run(&mut self, events: &mut dyn Events) {
        log::info!("Starting routing override daemon");
        let mut connected = events.connect();
        while connected {
            match events.listen(EVENT_TIMEOUT_S) {
                Wake::Stop => return,
                Wake::Disconnected => {
                    log::warn!("PulseAudio disconnected, reconnecting...");
                    self.tools.clock.sleep(2.0);
                    connected = events.connect();
                    self.last_native_check = None;
                    self.clear_tracking();
                    self.passthrough_moved.clear();
                    self.gamepad = None;
                }
                Wake::Tick => {
                    self.tools.clock.sleep(EVENT_DEBOUNCE_S);
                    if self.restore_mic && let Err(e) = self.restore_microphone() {
                        log::debug!("The headset's microphone was not checked: {e}");
                    }
                    if let Err(e) = self.process_tick() {
                        log::error!("Error: {e}");
                        self.tools.clock.sleep(1.0);
                    }
                }
            }
        }
    }
}

/// Changes of the live graph.
pub struct LiveEvents {
    live: Arc<Live>,
    /// Set together with waking the graph's waiters.
    stop: Arc<AtomicBool>,
    generation: u64,
    routes: Option<u64>,
}

impl LiveEvents {
    pub fn new(live: Arc<Live>, stop: Arc<AtomicBool>) -> LiveEvents {
        LiveEvents { live, stop, generation: 0, routes: None }
    }

    fn stopped(&self) -> bool {
        self.stop.load(Ordering::Relaxed)
    }
}

impl Events for LiveEvents {
    fn connect(&mut self) -> bool {
        self.routes = None;
        while !self.stopped() {
            if self.live.wait_connected(Duration::from_secs(1)) {
                return true;
            }
        }
        false
    }

    fn listen(&mut self, timeout: f64) -> Wake {
        let deadline = Instant::now() + Duration::from_secs_f64(timeout);
        loop {
            let left = deadline.saturating_duration_since(Instant::now());
            let generation = self.live.wait_change(self.generation, left);
            if self.stopped() {
                return Wake::Stop;
            }
            if !self.live.wait_connected(Duration::ZERO) {
                return Wake::Disconnected;
            }
            if generation == self.generation {
                return Wake::Tick;
            }
            let (generation, dump) = self.live.snapshot();
            self.generation = generation;
            let routes = Some(routes(&dump));
            if self.routes != routes {
                self.routes = routes;
                return Wake::Tick;
            }
        }
    }
}

/// A hash of what a pass depends on: the sinks, the applications' streams
/// and where those lead. The daemon's own relinking is not in it.
pub fn routes(dump: &Dump) -> u64 {
    let mut h = DefaultHasher::new();
    let mut streams = HashSet::new();
    for o in dump {
        let props = o.get("info").get("props");
        let text = |k: &str| props.get(k).as_str().unwrap_or("");
        let class = text("media.class");
        let stream = class == "Stream/Output/Audio" && !is_asm_internal_stream(text("node.name"));
        if stream || class == "Audio/Sink" {
            let id = o.get("id").as_i64();
            (id, class).hash(&mut h);
            for k in ["node.name", "application.name", "target.object", "node.target"] {
                text(k).hash(&mut h);
            }
            if stream {
                streams.insert(id);
            }
        }
    }
    for o in dump {
        let end = |k: &str| o.get("info").get(k).as_i64();
        let from = end("output-node-id");
        if from.is_some() && streams.contains(&from) {
            (from, end("input-node-id")).hash(&mut h);
        }
    }
    h.finish()
}
