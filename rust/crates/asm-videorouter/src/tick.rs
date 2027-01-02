//! One pass over the streams.

use crate::*;
use anyhow::Result;
use asm_base::{Dict, Value, pyfmt};
use asm_pw::{
    OUTPUT_EQ_SINK, Sink, SinkInput, SourceOutput, app_override_key, gamepad_sink, is_asm_internal_stream,
    native_streams,
    resolve_device_name, sink_candidates,
};
use std::collections::HashSet;

/// How often the native streams are looked at, at most.
const NATIVE_INTERVAL_S: f64 = 5.0;

/// How often the headset's card is checked for a microphone, at most.
const MIC_CHECK_INTERVAL_S: f64 = 30.0;

/// Where a stream can be, and what decides where it should.
struct World {
    sinks: Vec<Sink>,
    power: HeadsetPower,
    /// The channels that lead somewhere while the headset is off.
    live: HashSet<&'static str>,
    overrides: Dict,
    passthrough: Passthrough,
    arctis_is_default: bool,
}

enum Passthrough {
    Off,
    /// The device that takes the output EQ's place, if there is one.
    On(Option<String>),
}

fn index_of(sinks: &[Sink], name: &str) -> Option<i64> {
    sinks.iter().find(|s| s.name == name).map(|s| s.index)
}

fn name_of(sinks: &[Sink], index: Option<i64>) -> Option<&str> {
    sinks.iter().find(|s| Some(s.index) == index).map(|s| s.name.as_str()).filter(|n| !n.is_empty())
}

impl World {
    /// Whether a stream on `sink` would be heard.
    fn reachable(&self, sink: &str) -> bool {
        self.power != HeadsetPower::Off
            || self.live.contains(sink)
            || !(is_virtual(sink) || is_physical_arctis(sink))
    }

    /// The sink an application is pinned to; a device is found again under
    /// another card profile.
    fn pin(&self, key: &str, app: &str) -> Option<String> {
        let pin = pin_of(&self.overrides, key, app)?;
        if index_of(&self.sinks, pin).is_some() {
            return Some(pin.to_string());
        }
        Some(resolve_device_name(pin, &sink_candidates(&self.sinks)).unwrap_or_else(|| pin.to_string()))
    }
}

impl Router {
    /// Looks at all streams once and puts them where they belong.
    pub fn process_tick(&mut self) -> Result<()> {
        let mut sinks = self.tools.pulse_sinks()?;
        self.follow_gamepad(&sinks);
        let power = self.headset_power();
        if power != HeadsetPower::Unknown && self.restore_card_profile(&sinks)? {
            sinks = self.tools.pulse_sinks()?;
        }
        let default = self.tools.pulse_server_info()?.default_sink_name.unwrap_or_default();
        let live = match power {
            HeadsetPower::Off => {
                live_channels(&self.tools.config_dir.join("channel_output_devices.json"), &sinks)
            }
            _ => HashSet::new(),
        };
        // Where streams go that the headset would play.
        let away = match power {
            HeadsetPower::Off => {
                let settings = self.tools.config_dir.join("settings/general_settings.yaml");
                redirect_target(&settings, &sinks).map_or(default.clone(), |s| s.name.clone())
            }
            _ => String::new(),
        };
        if power == HeadsetPower::Off && live.is_empty() {
            return self.park_streams(&sinks, &away);
        }

        let mut overrides = self.load_overrides();
        let pruned = prune_dead_overrides(&mut overrides, &sinks);
        if !pruned.is_empty() {
            log::warn!(
                "Pruned {} routing override(s) pointing at filter-chain nodes that are not in the graph and are \
                 not ASM's: {}. Devices are never pruned — only a chain that is gone.",
                pruned.len(),
                pruned.join(", ")
            );
            self.save_overrides(&overrides)?;
        }
        let inputs = self.tools.pulse_sink_inputs()?;
        let passthrough = if self.tools.load_output_passthrough() {
            Passthrough::On(self.tools.passthrough_sink_name(&sinks))
        } else {
            Passthrough::Off
        };
        let arctis_is_default = default.contains("Arctis_") || default.contains("SteelSeries_Arctis");
        let mut w = World { sinks, power, live, overrides, passthrough, arctis_is_default };

        if power == HeadsetPower::Off {
            self.leave_dead_channels(&w, &inputs, &away)?;
        }
        self.pulse_pass(&mut w, &inputs)?;

        let now = self.tools.clock.monotonic();
        if self.last_native_check.is_some_and(|t| now - t < NATIVE_INTERVAL_S) {
            return Ok(());
        }
        self.last_native_check = Some(now);
        self.native_pass(&mut w, now)?;
        if power != HeadsetPower::Off {
            self.route_recorders(&w.overrides);
        }
        Ok(())
    }

    /// A controller that was plugged in gets its levels back. Here, as this
    /// runs with the window closed and without a headset.
    fn follow_gamepad(&mut self, sinks: &[Sink]) {
        let pad = gamepad_sink(sinks);
        let index = pad.map(|s| s.index);
        if index == self.gamepad {
            return;
        }
        if let Some(pad) = pad
            && let Err(e) = self.tools.restore_gamepad(pad)
        {
            // The next pass tries again.
            return log::warn!("Controller: levels not put back: {e}");
        }
        self.gamepad = index;
    }

    /// Brings back the profile of a headset's card that shows no sink; true
    /// when it changed.
    fn restore_card_profile(&self, sinks: &[Sink]) -> Result<bool> {
        if sinks.iter().any(|s| is_physical_arctis(&s.name)) {
            return Ok(false);
        }
        let mut cards = self.tools.pulse_cards()?;
        cards.retain(|c| c.name.contains("SteelSeries_Arctis"));
        let [card] = &cards[..] else {
            if !cards.is_empty() {
                let names: Vec<&str> = cards.iter().map(|c| c.name.as_str()).collect();
                log::warn!(
                    "Multiple Arctis cards present ({}) with no analog sink up — can't tell which one to \
                     restore, leaving profiles alone.",
                    pyfmt::repr_strs(&names)
                );
            }
            return Ok(false);
        };
        let active = if card.active_profile.is_empty() { "None" } else { &card.active_profile };
        let Some(expected) = expected_card_profile(card) else {
            let mut names: Vec<&str> = card.profiles.iter().map(|p| p.name.as_str()).collect();
            names.sort_unstable();
            log::warn!(
                "Arctis card '{}' has no analog sink (profile is '{active}') and more than one plausible profile \
                 to restore ({}) — leaving it alone.",
                card.name,
                pyfmt::repr_strs(&names)
            );
            return Ok(false);
        };
        if card.active_profile == expected {
            return Ok(false);
        }
        log::warn!(
            "Arctis card '{}' has no analog sink (profile is '{active}') — restoring '{expected}'. This usually \
             means a system sound-settings UI changed the device's profile directly.",
            card.name
        );
        self.tools.set_card_profile(card.index, expected)?;
        Ok(true)
    }

    /// Gives the headset's card its microphone back when its profile is an
    /// output-only one: nothing then feeds Sonar Micro EQ, and applications
    /// record silence (#509). Only when ASM chooses the microphone.
    pub fn restore_microphone(&mut self) -> Result<()> {
        let now = self.tools.clock.monotonic();
        if self.last_mic_check.is_some_and(|at| now - at < MIC_CHECK_INTERVAL_S)
            || self.headset_power() == HeadsetPower::Unknown
        {
            return Ok(());
        }
        self.last_mic_check = Some(now);
        let mut cards = self.tools.pulse_cards()?;
        cards.retain(|c| c.name.contains("SteelSeries_Arctis"));
        let [card] = &cards[..] else { return Ok(()) };
        let Some(wanted) = profile_with_input(card) else { return Ok(()) };
        let settings = self.tools.config_dir.join("settings/general_settings.yaml");
        let settings = std::fs::read_to_string(settings).ok().and_then(|t| asm_yaml::load(&t).ok());
        let source = settings.as_ref().and_then(|s| s.get("micro_input_source").as_str()).unwrap_or_default();
        if !(source.is_empty() || source == asm_pw::MICRO_SOURCE_AUTO)
            || !self.mic_profiles.insert((card.name.clone(), wanted.into()))
        {
            return Ok(());
        }
        log::warn!(
            "Arctis card '{}' is on '{}', which has no microphone — switching to '{wanted}'.",
            card.name,
            card.active_profile
        );
        Ok(self.tools.set_card_profile(card.index, wanted)?)
    }

    /// The headset is off and nothing else plays the channels: their streams
    /// go to `away`.
    fn park_streams(&mut self, sinks: &[Sink], away: &str) -> Result<()> {
        let to = index_of(sinks, away).filter(|_| !mentions_virtual(away) && !is_physical_arctis(away));
        if let Some(to) = to {
            for si in self.tools.pulse_sink_inputs()? {
                let app = si.prop("application.name");
                let on_channel = name_of(sinks, si.sink).is_some_and(mentions_virtual);
                if !app.is_empty() && on_channel && explicit_pin(&si.props, sinks).is_none() {
                    log::info!("Headset off: moving '{app}' -> {away}");
                    self.tools.move_sink_input(si.index, to)?;
                }
            }
        }
        self.clear_tracking();
        Ok(())
    }

    /// The headset is off but some channels play elsewhere: streams on the
    /// others go to `away`.
    fn leave_dead_channels(&self, w: &World, inputs: &[SinkInput], away: &str) -> Result<()> {
        let Some(to) = index_of(&w.sinks, away).filter(|_| w.reachable(away)) else { return Ok(()) };
        for si in inputs {
            let app = si.prop("application.name");
            let unheard = name_of(&w.sinks, si.sink).is_some_and(|s| !w.reachable(s));
            if !app.is_empty() && unheard {
                log::info!("Headset off: '{app}' -> {away} (its channel leads nowhere)");
                self.tools.move_sink_input(si.index, to)?;
            }
        }
        Ok(())
    }

    /// Swaps the output EQ for the passthrough device while that is on, and
    /// back after.
    fn apply_passthrough(
        &mut self, w: &World, key: &StreamKey, wanted: Option<String>, current: Option<&str>, sent_to_eq: bool,
    ) -> Option<String> {
        // Still where it was put. A paused one may have no link at all.
        let ours = self.passthrough_moved.get(key).is_some_and(|to| current.is_none_or(|c| c == to));
        match &w.passthrough {
            Passthrough::On(None) => wanted,
            Passthrough::On(Some(device)) => {
                // One of ours follows when another device is chosen.
                let on_eq = sent_to_eq || current == Some(OUTPUT_EQ_SINK) || ours;
                if wanted.as_deref() == Some(OUTPUT_EQ_SINK) || wanted.is_none() && on_eq {
                    self.passthrough_moved.insert(key.clone(), device.clone());
                    return Some(device.clone());
                }
                self.passthrough_moved.remove(key);
                wanted
            }
            Passthrough::Off => {
                if wanted.is_none() && ours {
                    return Some(OUTPUT_EQ_SINK.to_string());
                }
                self.passthrough_moved.remove(key);
                wanted
            }
        }
    }

    /// Whether the last move of `si` went nowhere and is worth repeating.
    /// pactl loses some: it reports success and the stream stays. That must
    /// not pass for the user moving it back.
    fn move_was_lost(&mut self, si: &SinkInput) -> bool {
        match self.sent.get(&si.index) {
            Some(m) if si.sink == m.from => m.tries < self.move_tries,
            Some(_) => {
                self.sent.remove(&si.index);
                false
            }
            None => false,
        }
    }

    /// The streams of PulseAudio applications.
    fn pulse_pass(&mut self, w: &mut World, inputs: &[SinkInput]) -> Result<()> {
        let now = self.tools.clock.monotonic();
        let there = |index: &i64| inputs.iter().any(|si| si.index == *index);
        self.sent.retain(|index, _| there(index));
        self.settled.retain(there);
        let mut live = HashSet::new();
        for si in inputs {
            let app = si.prop("application.name");
            if app.is_empty() {
                continue;
            }
            let app_key = app_override_key(app, si.prop("application.process.binary"));
            let current = name_of(&w.sinks, si.sink);

            if let Some(pinned) = explicit_pin(&si.props, &w.sinks) {
                let to = index_of(&w.sinks, pinned);
                if let Some(to) = to.filter(|_| to != si.sink && current.is_some_and(displaced_by_us)) {
                    log::info!("Pinned stream: '{app}' back -> {pinned}");
                    self.tools.move_sink_input(si.index, to)?;
                }
                continue;
            }

            let serial = si.prop("object.serial").to_string();
            let key = StreamKey { native: false, id: si.index, app: app_key.clone(), serial };
            live.insert(key.clone());
            let previous = self.last_channel.get(&app_key).cloned();
            if let Some(ch) = current.filter(|c| is_channel(c)) {
                self.last_channel.insert(app_key.clone(), ch.to_string());
            }
            let lost = self.move_was_lost(si);
            // A stream that was on no sink before cannot have been moved: a
            // game that opens its audio again lands where WirePlumber likes,
            // and gets its channel back below (#458).
            let new = si.sink.is_some() && self.settled.insert(si.index);
            match self.pulse_placed.get(&key).copied() {
                Some(_) if lost => {
                    log::debug!("The move of '{app}' did not take effect");
                    self.pending.remove(&key);
                }
                Some(placed) if placed != si.sink && !new => {
                    let settled = match current.and_then(override_target) {
                        None => true,
                        Some(sink) => match name_of(&w.sinks, placed) {
                            // Its sink went away; that was not the user.
                            None => {
                                self.pulse_placed.remove(&key);
                                self.pending.remove(&key);
                                false
                            }
                            // Back on its channel after a detour.
                            Some(from) if previous.as_deref() == Some(sink) && !is_asm_channel(from) => {
                                self.pending.remove(&key);
                                true
                            }
                            Some(_) => self.confirm_move(&key, app, sink, &mut w.overrides, now)?,
                        },
                    };
                    if settled {
                        self.pulse_placed.insert(key.clone(), si.sink);
                    }
                }
                Some(placed) => {
                    if placed != si.sink {
                        log::debug!("'{app}' opened a new stream, that is no move");
                    }
                    self.pending.remove(&key);
                }
                None => {}
            }
            if self.pending.contains_key(&key) {
                continue;
            }

            let mut wanted = self.apply_passthrough(w, &key, w.pin(&app_key, app), current, false);
            if wanted.is_none() && w.arctis_is_default {
                if let Some(auto) = auto_route(app, &si.props, &self.proc_root) {
                    log::info!("Auto-route: '{app}' -> {auto}");
                    self.pin(&mut w.overrides, &app_key, auto)?;
                    wanted = Some(auto.to_string());
                } else if let Some(current) = current.filter(|c| !is_asm_channel(c)) {
                    let channel = self.last_channel.get(&app_key).map_or(MEDIA, String::as_str);
                    if index_of(&w.sinks, channel).is_some() {
                        log::info!(
                            "Adopt: '{app}' was on '{current}' while Arctis is default — moving to {channel}"
                        );
                        wanted = Some(channel.to_string());
                    }
                }
            }

            let wanted = wanted.filter(|s| w.reachable(s));
            let to = wanted.and_then(|s| Some((index_of(&w.sinks, &s)?, s)));
            let placed = match to {
                Some((to, sink)) if si.sink != Some(to) => {
                    log::info!("Override: moving '{app}' -> {sink}");
                    self.tools.move_sink_input(si.index, to)?;
                    let same = self.sent.get(&si.index).filter(|m| m.to == to && m.from == si.sink);
                    let tries = same.map_or(0, |m| m.tries) + 1;
                    self.sent.insert(si.index, Sent { from: si.sink, to, tries });
                    Some(to)
                }
                _ => si.sink,
            };
            self.pulse_placed.insert(key, placed);
        }
        self.forget_closed(false, &live);
        Ok(())
    }

    /// The streams of applications that speak PipeWire themselves.
    fn native_pass(&mut self, w: &mut World, now: f64) -> Result<()> {
        let streams = native_streams(&self.tools.pw_dump());
        let mut live = HashSet::new();
        for s in &streams {
            let app = s.app_name.as_str();
            let current = s.sink_name.as_deref();
            let binary = s.props.get("application.process.binary").filter(|b| b.truthy());
            let app_key = app_override_key(app, &binary.map(pyfmt::str).unwrap_or_default());

            if dont_reconnect(&s.props) {
                continue;
            }
            if let Some(pinned) = explicit_pin(&s.props, &w.sinks) {
                if current.is_some_and(|c| c != pinned && displaced_by_us(c)) {
                    log::info!("Pinned native stream: '{app}' back -> {pinned}");
                    self.tools.move_native_stream(s.id, pinned, None);
                }
                continue;
            }

            let serial = s.props.get("object.serial").map(pyfmt::str).unwrap_or_default();
            let key = StreamKey { native: true, id: s.id, app: app_key.clone(), serial };
            live.insert(key.clone());
            if let Some(placed) = self.native_placed.get(&key).cloned() {
                match current.filter(|c| !c.is_empty() && placed.as_deref() != Some(*c)) {
                    None => {
                        self.pending.remove(&key);
                    }
                    Some(current) => {
                        let settled = match override_target(current) {
                            None => true,
                            Some(_) if placed.is_none_or(|p| index_of(&w.sinks, &p).is_none()) => {
                                self.native_placed.remove(&key);
                                self.pending.remove(&key);
                                false
                            }
                            Some(sink) => self.confirm_move(&key, app, sink, &mut w.overrides, now)?,
                        };
                        if settled {
                            self.native_placed.insert(key.clone(), Some(current.to_string()));
                        }
                    }
                }
            }
            if self.pending.contains_key(&key) {
                continue;
            }

            let targeted = self.native_targeted.get(&key).cloned();
            let asks_for_eq = |k: &str| s.props.get(k).and_then(Value::as_str) == Some(OUTPUT_EQ_SINK);
            let sent_to_eq = asks_for_eq("target.object")
                || asks_for_eq("node.target")
                || targeted.as_deref() == Some(OUTPUT_EQ_SINK);
            let mut wanted = self.apply_passthrough(w, &key, w.pin(&app_key, app), current, sent_to_eq);
            if wanted.is_none() && w.arctis_is_default && !app.is_empty() {
                let auto = auto_route(app, &s.props, &self.proc_root).or_else(|| {
                    let current = current.filter(|c| !c.is_empty() && !is_asm_channel(c))?;
                    log::info!(
                        "Adopt (native): '{app}' was on '{current}' while Arctis is default — moving to {MEDIA}"
                    );
                    Some(MEDIA)
                });
                if let Some(auto) = auto {
                    log::info!("Auto-route (native): '{app}' -> {auto}");
                    self.pin(&mut w.overrides, &app_key, auto)?;
                    wanted = Some(auto.to_string());
                }
            }

            let Some(wanted) = wanted else { continue };
            let placed = if !w.reachable(&wanted) {
                current.map(str::to_string)
            } else {
                // One that is not linked yet is sent there only once.
                let sent = current.is_none() && targeted.as_ref() == Some(&wanted);
                if !sent && current != Some(&wanted) {
                    log::info!("Override native: moving '{app}' -> {wanted}");
                    if self.tools.move_native_stream(s.id, &wanted, None) {
                        self.native_targeted.insert(key.clone(), wanted.clone());
                    }
                }
                Some(wanted)
            };
            self.native_placed.insert(key, placed);
        }
        self.forget_closed(true, &live);
        Ok(())
    }

    /// Recorders of a sink's monitor get the one of their channel;
    /// microphones are left alone.
    fn route_recorders(&self, overrides: &Dict) {
        let read = || Ok::<_, asm_base::RunError>((self.tools.pulse_sources()?, self.tools.pulse_source_outputs()?));
        let (sources, outputs) = match read() {
            Ok(r) => r,
            Err(e) => return log::debug!("Capture pass skipped: {e}"),
        };
        for so in &outputs {
            let app = so.prop("application.name");
            if app.is_empty() || is_asm_internal_stream(so.prop("node.name")) {
                continue;
            }
            let current = name_of(&sources, so.source).filter(|n| n.ends_with(".monitor"));
            let (Some(current), Some(target)) = (current, recorder_source(so, &sources, overrides)) else {
                continue;
            };
            if so.source == Some(target.index) {
                continue;
            }
            log::info!("Capture: '{app}' -> {} (was {current})", target.name);
            if let Err(e) = self.tools.move_source_output(so.index, target.index) {
                log::warn!("Could not move capture stream '{app}': {e}");
            }
        }
    }
}

/// The monitor a recorder should read; None leaves it.
fn recorder_source<'a>(so: &SourceOutput, sources: &'a [Sink], overrides: &Dict) -> Option<&'a Sink> {
    let app = so.prop("application.name");
    let key = app_override_key(app, so.prop("application.process.binary"));
    let channel = pin_of(overrides, &key, app).or_else(|| is_game_recorder(&so.props).then_some(GAME))?;
    let monitor = format!("{channel}.monitor");
    sources.iter().find(|s| s.name == monitor)
}
