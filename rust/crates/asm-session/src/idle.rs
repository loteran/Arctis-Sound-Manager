//! Telling an idle headset from one in use.

use asm_base::Value;
use asm_pwlive::Dump;
use asm_streamguard::CHANNEL_SINKS;
use std::collections::{BTreeSet, HashMap};

fn channel_of(sink: &str) -> Option<&'static str> {
    CHANNEL_SINKS.iter().find(|(_, names)| names.contains(&sink)).map(|(c, _)| *c)
}

/// The channels a running application stream is linked straight into.
/// Virtual streams (ASM's own loopbacks) do not count.
pub fn active_channels(dump: &Dump) -> BTreeSet<&'static str> {
    let is = |o: &Value, kind: &str| {
        o.get("type").as_str().and_then(|t| t.strip_prefix("PipeWire:Interface:")) == Some(kind)
    };
    let mut channels: HashMap<i64, &str> = HashMap::new();
    let mut playing: BTreeSet<i64> = BTreeSet::new();
    for o in dump.iter().filter(|o| is(o, "Node")) {
        let Some(id) = o.get("id").as_i64() else { continue };
        let p = o.get("info").get("props");
        if let Some(c) = p.get("node.name").as_str().and_then(channel_of) {
            channels.insert(id, c);
        }
        if p.get("media.class").as_str() == Some("Stream/Output/Audio")
            && !p.get("node.virtual").truthy()
            && o.get("info").get("state").as_str() == Some("running")
        {
            playing.insert(id);
        }
    }
    dump.iter()
        .filter(|o| is(o, "Link"))
        .filter_map(|o| {
            let p = o.get("info").get("props");
            let end = |k: &str| p.get(k).as_f64().filter(|f| f.fract() == 0.0).map(|f| f as i64);
            let from = end("link.output.node").filter(|i| playing.contains(i));
            from.and(end("link.input.node")).and_then(|i| channels.get(&i).copied())
        })
        .collect()
}

/// What [`IdleTracker::feed`] asks for.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Transition {
    None,
    /// Nothing has played for long enough: let the headset sleep.
    Cut,
    Restore,
}

/// Decides when nothing has played for `idle_after_s`. When it changes its
/// mind too often in an hour it disarms itself: something then makes sound
/// because of the cut.
#[derive(Clone, Debug)]
pub struct IdleTracker {
    pub idle_after_s: f64,
    min_interval_s: f64,
    max_per_hour: usize,
    idle: bool,
    disarmed: bool,
    last_active: Option<f64>,
    last_transition: f64,
    recent: Vec<f64>,
}

impl Default for IdleTracker {
    fn default() -> Self {
        IdleTracker::new(600.0, 60.0, 4)
    }
}

impl IdleTracker {
    pub fn new(idle_after_s: f64, min_interval_s: f64, max_per_hour: usize) -> Self {
        IdleTracker {
            idle_after_s,
            min_interval_s,
            max_per_hour,
            idle: false,
            disarmed: false,
            last_active: None,
            last_transition: f64::NEG_INFINITY,
            recent: Vec::new(),
        }
    }

    /// Whether a cut is in force.
    pub fn is_idle(&self) -> bool {
        self.idle
    }

    pub fn is_disarmed(&self) -> bool {
        self.disarmed
    }

    pub fn feed(&mut self, now: f64, any_active: bool) -> Transition {
        if self.disarmed {
            return Transition::None;
        }
        if any_active {
            self.last_active = Some(now);
            return if self.idle { self.turn(now, Transition::Restore) } else { Transition::None };
        }
        let Some(since) = self.last_active else {
            self.last_active = Some(now);
            return Transition::None;
        };
        if !self.idle
            && now - since >= self.idle_after_s
            && now - self.last_transition >= self.min_interval_s {
            return self.turn(now, Transition::Cut);
        }
        Transition::None
    }

    /// Leaves idle because the user touched the headset, which does not
    /// count as a change of mind. True when a cut was in force.
    pub fn wake(&mut self, now: f64) -> bool {
        self.last_active = Some(now);
        if self.disarmed || !self.idle {
            return false;
        }
        self.idle = false;
        self.last_transition = now;
        true
    }

    fn turn(&mut self, now: f64, to: Transition) -> Transition {
        self.recent.retain(|t| now - t < 3600.0);
        self.recent.push(now);
        if self.recent.len() > self.max_per_hour {
            self.disarmed = true;
            self.idle = false;
            return Transition::None;
        }
        self.idle = to == Transition::Cut;
        self.last_transition = now;
        to
    }
}
