//! The periodic checks.

use crate::Watchdog;
use anyhow::Result;
use asm_loopback::{STREAM_MIX_INPUT_NODE, Spec};
use asm_pw::{Dump, resolve_unique_node_id};
use asm_session::{IdleTracker, Transition, active_channels};
use std::collections::BTreeMap;
use std::sync::Arc;

pub const WATCHDOG_INTERVAL_S: f64 = 5.0;
/// Ticks a loopback may be unlinkable before something is done about it.
const ORPHAN_GRACE_TICKS: u32 = 3;
/// Ticks of refused links before the channel becomes a plain sink (#203).
const PERM_FALLBACK_TICKS: u32 = 6;
/// So many restarts of a channel within the window stop them for a while.
const FLAP_THRESHOLD: usize = 3;
const FLAP_WINDOW_S: f64 = 60.0;
const COOLDOWN_BASE_S: f64 = 60.0;
const COOLDOWN_MAX_S: f64 = 300.0;
/// Times a missing target is found missing before its configuration and the
/// filter-chain are looked at.
const TARGET_ABSENT_TICKS: u32 = 3;
/// Ticks a link pass may fail before the filter-chain is looked at.
const HOP_FAIL_TICKS: u32 = 6;

/// What is remembered of a channel between ticks.
#[derive(Default)]
struct Channel {
    unlinked_ticks: u32,
    target_absent_ticks: u32,
    /// When it was restarted lately.
    restarts: Vec<f64>,
    cooldown: Option<Cooldown>,
}

#[derive(Clone, Copy)]
struct Cooldown {
    until: f64,
    /// How long the next one is.
    next_s: f64,
    logged: bool,
}

/// Links PipeWire refuses to make for a channel.
#[derive(Default)]
struct Refused {
    ticks: u32,
    logged: bool,
}

/// What one run of the watchdog remembers between ticks.
#[derive(Default)]
pub struct Ticks {
    channels: BTreeMap<String, Channel>,
    refused: BTreeMap<String, Refused>,
    socket: Option<String>,
    session: Option<u64>,
    hop_fails: BTreeMap<&'static str, u32>,
    /// The stream mix node whose gains are set.
    stream_mix: Option<i64>,
    disarm_logged: bool,
}

impl Ticks {
    fn channel(&mut self, name: &str) -> &mut Channel {
        self.channels.entry(name.to_string()).or_default()
    }

    /// Notes that a channel was restarted; too often stops that for a while.
    fn restarted(&mut self, name: &str, now: f64) {
        let c = self.channel(name);
        c.restarts.push(now);
        c.restarts.retain(|t| *t >= now - FLAP_WINDOW_S);
        let n = c.restarts.len();
        if n >= FLAP_THRESHOLD {
            let dur = c.cooldown.map_or(COOLDOWN_BASE_S, |c| c.next_s);
            log::warn!(
                "Loopback '{name}' is flapping ({n} restarts in {FLAP_WINDOW_S} s) — leaving it alone for \
                 {dur:.0} s; its audio may be degraded but stable"
            );
            let next_s = (dur * 2.0).min(COOLDOWN_MAX_S);
            c.cooldown = Some(Cooldown { until: now + dur, next_s, logged: false });
            c.restarts.clear();
        }
    }
}

fn channels_of(specs: &[Spec]) -> Vec<String> {
    specs.iter().map(|s| s.channel.clone()).collect()
}

impl Watchdog {
    /// Checks every 5 s while there is a device, until the daemon stops.
    pub fn run(self: &Arc<Self>) {
        let mut ticks = Ticks::default();
        self.state().idle = Some(IdleTracker::default());
        while !self.engine.stopping() {
            self.clock.sleep(WATCHDOG_INTERVAL_S);
            if !self.engine.stopping() && self.engine.device_state().is_set() {
                self.tick(&mut ticks);
            }
        }
    }

    fn tick(self: &Arc<Self>, st: &mut Ticks) {
        let now = self.clock.monotonic();
        self.engine.bluetooth_tick(now);
        self.note_session(st);

        let cooling = |c: &Channel| c.cooldown.is_some_and(|c| now < c.until);
        let cooled: Vec<String> =
            st.channels.iter().filter(|(_, c)| cooling(c)).map(|(n, _)| n.clone()).collect();
        for c in st.channels.values_mut().filter_map(|c| c.cooldown.as_mut()).filter(|c| now >= c.until) {
            c.next_s = (c.next_s / 2.0).max(COOLDOWN_BASE_S);
        }
        if self.follow_socket(st) {
            return;
        }

        let restarted = self.loopbacks.restart_dead(&cooled.iter().map(String::as_str).collect::<Vec<_>>());
        // All at once is PipeWire having restarted.
        if !restarted.is_empty() && restarted.len() == self.loopbacks.specs().len() {
            self.pipewire_restarted();
        }
        for ch in &restarted {
            st.channel(ch).unlinked_ticks = 0;
            st.restarted(ch, now);
            self.engine.mark_volume_restore(ch);
        }
        let mut reroute = !restarted.is_empty();
        for ch in &cooled {
            if let Some(c) = st.channel(ch).cooldown.as_mut().filter(|c| !c.logged) {
                log::info!("Loopback '{ch}' is left alone for another {:.0} s", c.until - now);
                c.logged = true;
            }
        }
        reroute |= self.engine.start_missing_channels();
        self.engine.process_volume_restore();

        let Some(data) = self.engine.pw_dump_or_none() else {
            log::warn!("The graph is unreadable this tick — skipping, rather than taking it for empty");
            self.engine.audio_health_tick(false);
            return;
        };
        self.engine.audio_health_tick(true);
        // Before the links are checked against them: an output may have come
        // or gone.
        self.engine.retarget_simple_loopbacks(&data);
        let untouched = [cooled, restarted].concat();
        if let Err(e) = self.link_loopbacks(st, now, &data, &untouched, &mut reroute) {
            log::error!("Checking the loopbacks' links failed: {e}");
        }

        self.link_outputs(st, &data);
        self.engine.ensure_max_channels_pass(&data);
        if self.engine.setting("output_balance_enabled").truthy() {
            self.engine.apply_output_balance();
        }
        self.find_missing_microphone();
        self.enforce_hop(st, "micro capture", &data, |d| self.sonar.ensure_micro_capture_link(d));
        if let Err(e) = self.stream_mix_pass(st, &data) {
            log::error!("Stream mix pass failed: {e}");
        }
        if reroute {
            self.engine.reapply_routing_overrides();
        }
        if let Err(e) = self.idle_pass(st, now, &data) {
            log::error!("idle_detect: tick failed: {e}");
        }
    }

    /// New loopbacks do not answer for what the old ones did.
    fn note_session(&self, st: &mut Ticks) {
        let session = self.engine.session_id();
        if st.session.replace(session).is_some_and(|s| s != session) {
            if !st.channels.is_empty() {
                log::info!("New device session {session} — forgetting the previous one's restarts");
            }
            st.channels.clear();
            st.disarm_logged = false;
            self.state().idle = Some(IdleTracker::default());
        }
    }

    /// Moves the loopbacks to another PipeWire when its socket changed
    /// (#90); true when it did.
    fn follow_socket(&self, st: &mut Ticks) -> bool {
        let Some(sig) = self.engine.pipewire_socket_signature() else { return false };
        let Some(old) = st.socket.replace(sig.clone()).filter(|old| *old != sig) else { return false };
        log::warn!("PipeWire socket changed ({old} → {sig}) — recreating all loopbacks");
        let specs = self.loopbacks.specs();
        let channels = channels_of(&specs);
        match self.loopbacks.recreate_all(specs) {
            Ok(()) => {
                self.engine.queue_volume_restore(&channels);
                true
            }
            Err(e) => {
                log::error!("Recreating the loopbacks failed: {e}");
                false
            }
        }
    }

    /// Links every loopback to its target, and restarts one that cannot be.
    fn link_loopbacks(
        &self, st: &mut Ticks, now: f64, data: &Dump, untouched: &[String], reroute: &mut bool,
    ) -> Result<()> {
        for spec in self.loopbacks.specs() {
            let ch = &spec.channel;
            if untouched.contains(ch) || !self.loopbacks.is_running(ch) {
                continue;
            }
            let (linked, outcome) =
                self.engine.ensure_loopback_link(&spec.playback_name, &spec.target, data)?;
            if linked {
                let c = st.channel(ch);
                (c.unlinked_ticks, c.target_absent_ticks) = (0, 0);
                continue;
            }
            if let Some(o) = outcome.filter(|o| o.denied > 0) {
                let c = st.channel(ch);
                (c.unlinked_ticks, c.target_absent_ticks) = (0, 0);
                let r = st.refused.entry(ch.clone()).or_default();
                if !std::mem::replace(&mut r.logged, true) {
                    log::warn!(
                        "PipeWire refused {}/{} links of '{ch}' on permissions — not recreating it, that would \
                         only drop what still plays. This system starts our clients restricted (#181).",
                        o.denied, o.total
                    );
                }
                r.ticks += 1;
                if r.ticks >= PERM_FALLBACK_TICKS {
                    r.ticks = 0;
                    self.degrade_media_class(ch);
                }
                continue;
            }
            st.refused.remove(ch);

            let c = st.channel(ch);
            c.unlinked_ticks += 1;
            if c.unlinked_ticks < ORPHAN_GRACE_TICKS {
                continue;
            }
            c.unlinked_ticks = 0;
            log::warn!("Loopback '{ch}' was unlinkable for {ORPHAN_GRACE_TICKS} ticks — checking its target");
            if !spec.target.is_empty() && !self.engine.pw_node_exists(&spec.target)? {
                c.target_absent_ticks += 1;
                log::warn!(
                    "Target {} of '{ch}' is not there (filter-chain dead?) — not recreating the loopback \
                     (seen {}×)",
                    spec.target, c.target_absent_ticks
                );
                if c.target_absent_ticks >= TARGET_ABSENT_TICKS {
                    c.target_absent_ticks = 0;
                    if let Err(e) = self.bring_back(&spec.target, data) {
                        log::error!("Config regeneration / health check failed: {e}");
                    }
                }
                continue;
            }
            c.target_absent_ticks = 0;
            log::warn!("Loopback '{ch}' is unlinkable although its target is there — recreating it");
            let ch = ch.clone();
            self.loopbacks.recreate(spec)?;
            st.restarted(&ch, now);
            *reroute = true;
        }
        Ok(())
    }

    /// Does what makes a missing EQ node appear.
    fn bring_back(&self, target: &str, data: &Dump) -> Result<()> {
        if self.sonar.ensure_sonar_eq_configs()? {
            log::warn!("{target}: regenerated missing EQ config(s), restarting the filter-chain to load them");
            return self.sonar.restart_filter_chain();
        }
        log::warn!("{target}: no config to regenerate — checking the filter-chain's health");
        self.sonar.ensure_filter_chain_healthy(Some(data))
    }

    /// Links the EQs and what follows them, except into the headset while an
    /// idle cut is in force.
    fn link_outputs(&self, st: &mut Ticks, data: &Dump) {
        let cut = self.state().idle.as_ref().is_some_and(IdleTracker::is_idle);
        let skip =
            if cut && self.idle_off_minutes() > 0 { self.engine.device_state().outputs() } else { vec![] };
        // Without the Sonar chains there is nothing to link.
        if self.engine.eq_mode_is_sonar() {
            let channels = self.sonar.spatial_channels();
            self.enforce_hop(st, "spatial EQ", data, |d| {
                self.sonar.ensure_spatial_eq_links(&channels, Some(d), &skip)
            });
        } else {
            st.hop_fails.remove("spatial EQ");
        }
        self.enforce_hop(st, "physical output", data, |d| {
            self.sonar.ensure_physical_output_links(Some(d), &skip)
        });
    }

    /// Runs a link pass on `data`, and once more on the graph as it is now.
    /// Failing for too many ticks has the filter-chain looked at.
    fn enforce_hop(
        &self, st: &mut Ticks, hop: &'static str, data: &Dump, pass: impl Fn(&Dump) -> Result<bool>,
    ) {
        let mut enforce = || -> Result<()> {
            if pass(data)? {
                st.hop_fails.remove(hop);
                return Ok(());
            }
            let Some(fresh) = self.engine.pw_dump_or_none() else { return Ok(()) };
            if pass(&fresh)? {
                log::info!("Hop '{hop}' recovered on a fresh graph (the shared one was stale)");
                st.hop_fails.remove(hop);
                return Ok(());
            }
            let fails = st.hop_fails.entry(hop).or_default();
            *fails += 1;
            if *fails >= HOP_FAIL_TICKS {
                *fails = 0;
                log::warn!(
                    "Hop '{hop}' still unlinked after {HOP_FAIL_TICKS} ticks — checking the filter-chain's health"
                );
                self.sonar.ensure_filter_chain_healthy(Some(&fresh))?;
            }
            Ok(())
        };
        if let Err(e) = enforce() {
            log::error!("Enforcing hop '{hop}' failed: {e}");
        }
    }

    /// Some headsets show their microphone long after their outputs.
    fn find_missing_microphone(&self) {
        let Some((vendor, product)) = self.engine.device_ids() else { return };
        if !self.engine.physical_in().is_empty() {
            return;
        }
        if let Some(node) = self.engine.discover_physical_in(vendor, product) {
            self.engine.set_physical_in(&node);
            log::info!("Microphone node {node} appeared late — it can be linked now");
        }
    }

    /// Makes a channel's EQ a sink like any other, which this system lets us
    /// link (#203).
    fn degrade_media_class(&self, channel: &str) {
        let degrade = || -> Result<()> {
            if !self.sonar.mark_link_permission_fallback(channel)? {
                return Ok(());
            }
            self.sonar.ensure_sonar_eq_configs()?;
            self.engine.restart_service("filter-chain", 20.0)?;
            log::warn!(
                "Channel '{channel}' became a pickable sink after repeated permission refusals — it will show up \
                 in output pickers, which is the price of it carrying audio at all"
            );
            Ok(())
        };
        if let Err(e) = degrade() {
            log::error!("Could not degrade channel '{channel}': {e}");
        }
    }

    /// Links the stream mix; a new node also needs its gains.
    fn stream_mix_pass(&self, st: &mut Ticks, data: &Dump) -> Result<()> {
        let on = self.engine.streamer_mode();
        let Some(id) = resolve_unique_node_id(data, STREAM_MIX_INPUT_NODE).filter(|_| on) else {
            st.stream_mix = None;
            return Ok(());
        };
        self.enforce_hop(st, "stream mix", data, |d| self.sonar.ensure_stream_mix_links(d));
        if st.stream_mix != Some(id) && self.engine.apply_stream_mix()? {
            st.stream_mix = Some(id);
            log::info!("Stream mix node is new — gains applied");
        }
        Ok(())
    }

    /// Unlinks the headset when nothing has played for long enough, so that
    /// it can sleep, and links it again when something does (#180). Without
    /// the setting it only says what it would do.
    fn idle_pass(&self, st: &mut Ticks, now: f64, data: &Dump) -> Result<()> {
        let minutes = self.idle_off_minutes();
        let active = active_channels(data);
        let (transition, idle_after, disarmed) = {
            let mut s = self.state();
            let t = s.idle.get_or_insert_default();
            if minutes > 0 {
                t.idle_after_s = minutes as f64 * 60.0;
            }
            (t.feed(now, !active.is_empty()), t.idle_after_s, t.is_disarmed())
        };
        match transition {
            Transition::Cut if minutes > 0 => {
                let n = self.sonar.release_physical_output_links(data)?;
                log::info!(
                    "idle_detect: CUT — nothing played for {idle_after:.0} s, released {n} link(s) into the \
                     headset (#180)"
                );
            }
            Transition::Restore if minutes > 0 => {
                self.relink_output(Some(data))?;
                log::info!("idle_detect: RESTORE — {active:?} active again, relinked the headset (#180)");
            }
            Transition::Cut => log::info!(
                "idle_detect: would CUT now — nothing played for {idle_after:.0} s (#180, observation only)"
            ),
            Transition::Restore => {
                log::info!("idle_detect: would RESTORE now — {active:?} active again (#180, observation only)")
            }
            Transition::None if disarmed && !st.disarm_logged => {
                st.disarm_logged = true;
                log::warn!("idle_detect: disarmed for this session — too many transitions in an hour (#180)");
            }
            Transition::None => {}
        }
        Ok(())
    }

    pub(crate) fn relink_output(&self, data: Option<&Dump>) -> Result<()> {
        self.sonar.ensure_spatial_eq_links(&self.sonar.spatial_channels(), data, &[])?;
        self.sonar.ensure_physical_output_links(data, &[])?;
        Ok(())
    }
}
