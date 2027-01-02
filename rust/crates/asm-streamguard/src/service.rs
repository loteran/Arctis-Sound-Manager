//! The service loop: wait for the graph to change, let it settle, cut.

use crate::{GuardConfig, capture_node_present, describe_cut, link_ports, links_to_cut};
use asm_base::pyfmt;
use asm_pwlive::{Dump, Live};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant, SystemTime};

/// Quiet period before acting: an application's link into its channel may
/// come just after its link into the capture node.
pub const DEBOUNCE: Duration = Duration::from_millis(80);
/// A graph that never goes quiet is acted on after this long anyway.
pub const DEBOUNCE_MAX: Duration = Duration::from_millis(400);
/// Re-check (config file included) while a capture node exists, and not.
pub const SAFETY_ACTIVE: Duration = Duration::from_secs(5);
pub const SAFETY_IDLE: Duration = Duration::from_secs(60);

/// The graph as the guard needs it; [`Live`] in production.
pub trait Graph {
    /// The generation and the objects, as last heard of.
    fn snapshot(&self) -> (u64, Dump);
    /// Blocks until the generation leaves `seen` or `timeout` passes.
    fn wait_change(&self, seen: u64, timeout: Duration) -> u64;
    fn unlink(&self, out_port: u32, in_port: u32) -> bool;
}

impl Graph for Live {
    fn snapshot(&self) -> (u64, Dump) {
        Live::snapshot(self)
    }
    fn wait_change(&self, seen: u64, timeout: Duration) -> u64 {
        Live::wait_change(self, seen, timeout)
    }
    fn unlink(&self, out_port: u32, in_port: u32) -> bool {
        Live::unlink(self, out_port, in_port)
    }
}

pub struct Guard<G> {
    pub graph: G,
    config_path: PathBuf,
    config: Option<(Option<SystemTime>, GuardConfig)>,
}

impl<G: Graph> Guard<G> {
    pub fn new(graph: G, config_path: PathBuf) -> Self {
        Guard { graph, config_path, config: None }
    }

    /// The config, re-read when the file's mtime changes.
    pub fn config(&mut self) -> &GuardConfig {
        let mtime = self.config_path.metadata().and_then(|m| m.modified()).ok();
        if self.config.as_ref().is_none_or(|(m, _)| *m != mtime) {
            let cfg = GuardConfig::load(&self.config_path);
            let chans =
                if cfg.channels.is_empty() { "(none)".into() } else { cfg.channels.join(",") };
            log::info!("Config: enabled={} channels={chans}", pyfmt::bool_str(cfg.enabled));
            self.config = Some((mtime, cfg));
        }
        &self.config.as_ref().unwrap().1
    }

    /// One check of the graph: (links cut, a capture node is present).
    pub fn check(&mut self, dump: &Dump) -> (usize, bool) {
        let cfg = self.config().clone();
        let active = capture_node_present(dump);
        if !cfg.enabled || !active {
            return (0, active);
        }
        let doomed = links_to_cut(dump, &cfg.allowed_sinks());
        for label in describe_cut(dump, &doomed) {
            log::info!("Cutting from stream: {label}");
        }
        let cut = link_ports(dump, &doomed)
            .into_iter()
            .filter(|&(out, input)| {
                // Gone already is the ordinary case: Discord relinks a lot.
                let ok = self.graph.unlink(out as u32, input as u32);
                if !ok {
                    log::debug!("destroy {out}->{input} failed");
                }
                ok
            })
            .count();
        (cut, active)
    }

    /// Runs until `stop` is set (and the graph's waiters are woken).
    pub fn run(&mut self, stop: &AtomicBool) {
        log::info!("Starting screen-share stream guard");
        self.config();
        loop {
            let (mut seen, dump) = self.graph.snapshot();
            if stop.load(Ordering::Relaxed) {
                return;
            }
            let (_, active) = self.check(&dump);
            drop(dump);

            let safety = if active { SAFETY_ACTIVE } else { SAFETY_IDLE };
            let now = self.graph.wait_change(seen, safety);
            if now == seen {
                continue; // the safety re-check
            }
            // Without a capture node there is nothing to settle: only see
            // whether one appeared.
            if !active && !capture_node_present(&self.graph.snapshot().1) {
                continue;
            }
            let first = Instant::now();
            seen = now;
            while first.elapsed() < DEBOUNCE_MAX && !stop.load(Ordering::Relaxed) {
                let now = self.graph.wait_change(seen, DEBOUNCE);
                if now == seen {
                    break;
                }
                seen = now;
            }
        }
    }
}
