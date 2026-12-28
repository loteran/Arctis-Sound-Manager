//! Setting the channels up: for a headset, in generic mode, and again when
//! a setting or a request over D-Bus asks for it.

use crate::generic::{Wanted, description};
use crate::{Core, lock};
use asm_device::Engine;
use asm_loopback::{
    DeviceState, MICRO_CAPTURE_OUT, Spec, default_eq_mode_file, eq_mode_is_sonar, single_eligible,
};
use asm_profile::Profile;
use asm_pw::{
    DEFAULT_RECONFIG_WINDOW_S, Dump, Sink, migrate_unstable_sink_ids, resolve_device_name, sink_candidates,
};
use asm_svc::Opts;
use indexmap::IndexMap;
use std::collections::HashMap;
use std::sync::Arc;

/// The settings that name an output.
const SINK_ID_SETTINGS: [&str; 3] =
    ["external_output_device", "redirect_audio_on_disconnect_device", "generic_output_device"];

/// How long the sound card of a new headset may take to show up.
const SINK_WAIT_S: f64 = 3.5;
const LINK_ATTEMPTS: usize = 6;
const LINK_DELAY_S: f64 = 0.2;
const STREAMS_WAIT_S: f64 = 4.0;
/// Between two looks for devices the settings name.
const RECHECK_S: f64 = 10.0;

impl Core {
    pub(crate) fn device_state(&self) -> DeviceState {
        let d = self.parts.device;
        DeviceState {
            physical_out_game: d.physical_out_game(),
            physical_out_chat: d.physical_out_chat(),
            channel_label: d.channel_label(),
        }
    }

    pub(crate) fn eq_mode_is_sonar(&self) -> bool {
        eq_mode_is_sonar(self.parts.sonar.safe_mode_armed(), &self.eq_mode_file())
    }

    fn eq_mode_file(&self) -> std::path::PathBuf {
        let name = default_eq_mode_file();
        self.parts.config_dir.join(name.file_name().unwrap_or_default())
    }

    /// Names outputs saved by an unstable nick ([`asm_pw::unstable_nicks`])
    /// by their node. Once per run, and again while one of them is not in the
    /// graph: at login an HDMI output appears after the daemon.
    fn migrate_unstable_output_ids(&self) {
        if std::mem::replace(&mut lock(&self.state).sink_ids_migrated, true) {
            return;
        }
        let general = &self.parts.general;
        let mut saved: IndexMap<String, String> =
            SINK_ID_SETTINGS.iter().map(|k| (k.to_string(), general.get_str(k))).collect();
        saved.retain(|_, v| !v.is_empty());
        if saved.is_empty() {
            return;
        }
        let sinks = match self.parts.tools.pulse_sinks() {
            Ok(sinks) => sinks,
            Err(e) => {
                // Another time: without a sound server nothing was decided.
                lock(&self.state).sink_ids_migrated = false;
                return log::debug!("output id migration put off: {e}");
            }
        };
        let (built_for, built_target) = self.parts.sonar.remembered_output();
        let noted = general.get_str("redirect_audio_on_disconnect_node_for");
        let mut remembered = HashMap::from([(noted, general.get_str("redirect_audio_on_disconnect_node"))]);
        remembered.insert(built_for.clone(), built_target.clone());
        let changes = migrate_unstable_sink_ids(&saved, &sinks, &remembered);
        let settled = |k: &String, v: &String| {
            changes.contains_key(k)
                || v.starts_with("alsa_output.")
                || v.starts_with("bluez_output.")
                || sinks.iter().any(|s| s.name == *v || s.prop("node.nick") == v)
        };
        lock(&self.state).sink_ids_migrated = saved.iter().all(|(k, v)| settled(k, v));
        for (k, node) in &changes {
            log::info!("Saved output {k}={:?} pinned to {node} (unstable nick)", saved[k]);
            if let Err(e) = general.set(k, node.as_str()) {
                log::warn!("could not save {k}: {e}");
            }
        }
        // The same output under a better name: the chain on disk is right.
        const OUTPUT: &str = "external_output_device";
        if changes.get(OUTPUT) == Some(&built_target) && saved.get(OUTPUT) == Some(&built_for) {
            self.parts.sonar.output_renamed();
        }
        self.redirect(|r| r.remember_disconnect_node());
    }

    /// The headset's (game, chat, microphone) nodes, waiting for them up to
    /// `wait_s`.
    fn discover(&self, p: &Profile, product_id: i64, wait_s: f64) -> Option<(String, String, String)> {
        let tools = &self.parts.tools;
        let mut ids = [&p.product_ids[..], &p.audio_product_ids[..]].concat();
        if ids.is_empty() && product_id != 0 {
            ids.push(product_id);
        }
        let look = |ids: Option<&[i64]>| {
            let (game, chat) = tools.get_arctis_sinks_classified(p.vendor_id, ids)?;
            let mic = tools.get_physical_source(p.vendor_id, ids);
            Some((game.name, chat.name, mic.map(|m| m.name).unwrap_or_default()))
        };
        let deadline = tools.clock.monotonic() + wait_s;
        loop {
            let seen = tools.graph_generation();
            if let Some(found) = look(Some(&ids)) {
                return Some(found);
            }
            let left = deadline - tools.clock.monotonic();
            if left <= 0.0 || self.stopping() {
                break;
            }
            tools.wait_graph(seen, left.min(0.5));
        }
        let (game, chat, mic) = look(None)?;
        log::warn!(
            "No sink matched PID 0x{product_id:04x} exactly — falling back to vendor-only match: game={game} \
             chat={chat}"
        );
        Some((game, chat, mic))
    }

    /// Once per headset: puts settings right that cannot work.
    fn check_settings(&self, p: &Profile, outputs: [&str; 2]) {
        let key = format!("{}:{}", p.vendor_id, p.name);
        if lock(&self.state).checked_for.replace(key.clone()) == Some(key) {
            return;
        }
        let mut names = vec![p.name.clone()];
        names.extend(outputs.iter().filter(|o| !o.is_empty()).map(|o| o.to_string()));
        let sinks = self.parts.tools.sink_list_wrapper();
        let own = sinks.into_iter().filter(|s| outputs.contains(&s.name.as_str()));
        names.extend(own.map(|s| s.description).filter(|d| !d.is_empty()));
        let general = &self.parts.general;
        let findings = asm_settingssanity::check(|k| general.get(k), &names);
        asm_settingssanity::apply(|k| general.get(k), &findings, |k, v| {
            if let Err(e) = general.set(k, v.clone()) {
                log::warn!("settings sanity check failed: {e}");
            }
        });
        let fixes: Vec<String> = findings.into_iter().map(|f| f.message).collect();
        let missing = self.missing_devices();
        for m in fixes.iter().chain(&missing) {
            log::warn!("settings sanity: {m}");
        }
        let mut st = lock(&self.state);
        (st.fixes, st.fixes_seen, st.missing) = (fixes, None, missing);
    }

    /// What the settings name that is not there now.
    fn missing_devices(&self) -> Vec<String> {
        let ids: Vec<String> =
            self.connected().iter().filter_map(|d| d.get("id")?.as_str().map(str::to_string)).collect();
        let sinks = sink_candidates(&self.parts.tools.sink_list_wrapper());
        let present = |output: &str| resolve_device_name(output, &sinks).is_some();
        let found = asm_settingssanity::live_findings(|k| self.parts.general.get(k), &ids, present);
        found.into_iter().map(|f| f.message).collect()
    }

    /// Looks again for what was missing: an HDMI output may show up seconds
    /// after the daemon, a headset any time.
    pub(crate) fn recheck_missing(&self) {
        let now = self.parts.tools.clock.monotonic();
        {
            let mut st = lock(&self.state);
            if st.missing.is_empty() || now - st.missing_checked < RECHECK_S {
                return;
            }
            st.missing_checked = now;
        }
        let missing = self.missing_devices();
        let before = std::mem::replace(&mut lock(&self.state).missing, missing.clone());
        for m in before.iter().filter(|m| !missing.contains(m)) {
            log::info!("settings sanity: no longer true: {m}");
        }
    }

    fn apply_quirks(&self, p: &Profile) {
        let (tools, dir) = (&self.parts.tools, &self.parts.wireplumber_dir);
        let headroom = tools.apply_alsa_headroom_quirk(dir, p.alsa_headroom);
        if tools.apply_no_suspend_quirk(dir) || headroom {
            self.parts.services.restart(Opts::timeout(20.0), &["wireplumber"]);
        }
    }

    /// Writes configuration that is out of date and restarts what reads it.
    fn repair_configs(&self) {
        let stale = self.parts.sonar.check_and_fix_stale_configs();
        if !stale.fixed {
            return;
        }
        let opts = Opts::timeout(20.0);
        if stale.needs_pipewire_restart {
            log::info!("Stale PipeWire configs migrated — restarting PipeWire");
            self.parts.services.restart(opts, &["pipewire", "wireplumber", "pipewire-pulse"]);
        } else {
            log::info!("Stale Sonar configs fixed — restarting filter-chain");
        }
        self.parts.services.restart(opts, &["filter-chain"]);
    }

    /// Sets the channels up for a headset that was attached. False when its
    /// sound card is not there (yet).
    pub fn configure(&self, e: &Arc<Engine>) -> bool {
        let _building = lock(&self.building);
        let p = &e.profile;
        self.migrate_unstable_output_ids();
        if lock(&self.state).profile.as_ref().is_some_and(|old| !Arc::ptr_eq(old, p)) {
            self.teardown();
        }
        let wait = {
            let mut st = lock(&self.state);
            st.logged_no_device = false;
            (st.profile, st.engine) = (Some(p.clone()), Some(e.clone()));
            // The caller tries again; do not hold it up each time.
            if st.logged_no_sink { 0.0 } else { SINK_WAIT_S }
        };
        self.apply_quirks(p);

        let Some((game, chat, mic)) = self.discover(p, e.product_id, wait) else {
            if !std::mem::replace(&mut lock(&self.state).logged_no_sink, true) {
                log::error!(
                    "No physical ALSA sink found for {} (0x{:04x}:0x{:04x}) after retries. Audio routing is \
                     skipped until it shows up (retrying). Check that PipeWire exposes the device: `pactl list \
                     sinks short | grep -i arctis`. If it stays missing, replug the dongle.",
                    p.name, p.vendor_id, e.product_id
                );
            }
            return false;
        };
        lock(&self.state).logged_no_sink = false;
        self.parts.device.set_current_device(&game, &chat, &mic, &p.spatial_engine, &p.name, &p.channel_label);
        self.check_settings(p, [&game, &chat]);

        self.parts.sonar.maybe_recover_from_safe_mode();
        if let Err(e) = self.parts.sonar.ensure_filter_chain_healthy(None) {
            log::warn!("Checking the filter-chain failed: {e}");
        }
        self.repair_configs();
        self.setup_loopbacks();
        self.claim_default_source();
        true
    }

    /// After the headset took its settings: its display, and the sound.
    pub fn finish(self: &Arc<Self>, e: &Arc<Engine>) {
        self.stop_screen();
        self.start_screen(e);
        self.redirect(|r| r.redirect_to_media_sink());
        lock(&self.state).ready = true;
    }

    /// What generic mode's output and microphone are called, "" for one that
    /// is not there; None outside of it.
    pub fn generic_microphone(&self) -> Option<String> {
        let st = lock(&self.state);
        st.profile.as_ref().filter(|p| p.generic)?;
        let mic = self.parts.device.physical_in();
        Some(st.descriptions.get(&mic).cloned().unwrap_or(mic))
    }

    /// The node `wanted` (a name or nick, for a sink also under another card
    /// profile) is now.
    fn resolve(&self, wanted: &str, nodes: asm_pw::Result<Vec<Sink>>) -> Option<String> {
        if wanted.is_empty() {
            return None;
        }
        let nodes = nodes.inspect_err(|e| log::debug!("could not look for {wanted:?}: {e}")).ok()?;
        let node = nodes.iter().find(|n| n.name == wanted || n.prop("node.nick") == wanted).or_else(|| {
            let renamed = resolve_device_name(wanted, &sink_candidates(&nodes))?;
            nodes.iter().find(|n| n.name == renamed)
        })?;
        lock(&self.state).descriptions.insert(node.name.clone(), description(node).into());
        Some(node.name.clone())
    }

    /// Whether generic mode waits for its output, so that a change of the
    /// graph is worth another [`Core::no_device`].
    pub fn awaits_output(&self) -> bool {
        let built = {
            let st = lock(&self.state);
            st.ready && st.profile.as_ref().is_some_and(|p| p.generic)
        };
        !built && self.parts.general.get_bool("generic_device_mode")
    }

    /// Runs on every look for a headset that found none: generic mode (#189)
    /// carries the channels on another output.
    pub fn no_device(&self) {
        self.migrate_unstable_output_ids();
        let general = &self.parts.general;
        if !general.get_bool("generic_device_mode") {
            let was_generic = {
                let mut st = lock(&self.state);
                st.generic = Default::default();
                if !std::mem::replace(&mut st.logged_no_device, true) {
                    log::warn!("No supported device connected, skipping virtual sink setup");
                }
                st.profile.as_ref().is_some_and(|p| p.generic)
            };
            if was_generic {
                self.teardown();
            }
            return;
        }

        let want: Wanted = ["generic_output_device", "generic_input_device"].map(|k| general.get_str(k));
        let graph = self.parts.tools.graph_generation();
        let profile = {
            let mut st = lock(&self.state);
            let Some(p) = st.profiles.iter().find(|p| p.generic).cloned() else {
                if !std::mem::replace(&mut st.logged_no_generic, true) {
                    log::error!(
                        "generic_device_mode is on but no profile declaring 'generic: true' was loaded — \
                         devices/generic.yaml is missing or was skipped as invalid; see the 'skipping invalid \
                         device YAML' errors above"
                    );
                }
                return;
            };
            st.logged_no_generic = false;
            let built = st.ready && st.profile.as_ref().is_some_and(|p| p.generic);
            if !st.generic.due(&want, built, self.parts.tools.clock.monotonic(), graph) {
                return;
            }
            p
        };
        let [output, microphone] = &want;
        let Some(sink) = self.resolve(output, self.parts.tools.pulse_sinks()) else {
            if !std::mem::replace(&mut lock(&self.state).logged_no_device, true) {
                let output = if output.is_empty() { "(unset)" } else { output };
                log::warn!(
                    "Generic mode: output device {output:?} is not in the graph — waiting for it. Pick another in \
                     Settings if it is gone for good."
                );
            }
            return;
        };

        let _building = lock(&self.building);
        let other = {
            let mut st = lock(&self.state);
            st.logged_no_device = false;
            st.profile.as_ref().is_some_and(|p| !Arc::ptr_eq(p, &profile))
        };
        if other {
            self.teardown();
        }
        {
            let mut st = lock(&self.state);
            (st.profile, st.engine) = (Some(profile.clone()), None);
        }
        let mic = self.resolve(microphone, self.parts.tools.pulse_sources()).unwrap_or_default();
        self.parts.device.set_current_device(
            &sink, &sink, &mic, &profile.spatial_engine, &profile.name, &profile.channel_label,
        );
        let from = if mic.is_empty() { "no microphone configured".into() } else { format!("microphone from {mic}") };
        log::info!("Generic mode: channels on {sink}, {from}");
        self.repair_configs();
        self.setup_loopbacks();
        if !mic.is_empty() {
            self.claim_default_source();
        }
        self.redirect(|r| r.redirect_to_media_sink());
        let mut st = lock(&self.state);
        st.ready = true;
        st.generic.built(want);
    }

    /// Sets the channels up again for a setting that adds or removes one.
    pub fn reconfigure_channels(&self, engine: Option<&Arc<Engine>>) {
        if let Some(e) = engine {
            self.configure(e);
            return;
        }
        let _building = lock(&self.building);
        let generic = {
            let st = lock(&self.state);
            st.ready && st.profile.as_ref().is_some_and(|p| p.generic)
        };
        if generic {
            self.repair_configs();
            self.setup_loopbacks();
        }
    }

    /// Replaces every channel. `building` is held.
    fn setup_loopbacks(&self) {
        let sonar = self.eq_mode_is_sonar();
        let device = self.device_state();
        let Some(mut specs) = device.specs(sonar, self.parts.general.get_bool("aux_enabled")) else {
            log::info!("setup_loopbacks: no device registered, skipping loopback creation");
            return;
        };
        self.aim(&mut specs);
        {
            let mut st = lock(&self.state);
            if st.stopping {
                return;
            }
            st.session += 1;
        }
        let mut outputs: std::collections::BTreeSet<String> = device.outputs().into_iter().collect();
        outputs.extend(self.channel_outputs());
        self.parts.hush.while_rebuilding(outputs);

        let tools = &self.parts.tools;
        let marker = &self.parts.reconfig_marker;
        let window = tools.reconfig_begin(marker, DEFAULT_RECONFIG_WINDOW_S);
        self.replace_all(specs, sonar, &device);
        match window {
            Ok(()) => drop(tools.reconfig_end(marker)),
            Err(e) => log::debug!("setup_loopbacks: reconfig window not opened: {e}"),
        }
    }

    fn replace_all(&self, specs: Vec<Spec>, sonar: bool, device: &DeviceState) {
        let (tools, loopbacks) = (&self.parts.tools, &self.parts.loopbacks);
        if let Err(e) = loopbacks.recreate_all(specs.clone()) {
            return log::error!("setup_loopbacks: failed to recreate loopbacks: {e}");
        }
        // Stopped meanwhile: they would outlive the daemon.
        if self.stopping() {
            return loopbacks.stop_all();
        }
        log::info!(
            "setup_loopbacks: loopbacks recreated (sonar={sonar}, game={}, chat={})",
            device.physical_out_game,
            device.physical_out_chat
        );
        self.ops.link_loopbacks(&specs, LINK_ATTEMPTS, LINK_DELAY_S);
        self.queue_volumes(specs.iter().map(|s| s.channel.clone()));
        tools.reapply_routing_overrides(STREAMS_WAIT_S);
        let streams = std::mem::take(&mut lock(&self.state).streams);
        if !streams.is_empty() {
            tools.restore_channel_streams(&streams, STREAMS_WAIT_S);
        }
    }

    /// Aux switched on while the headset was away has no loopback yet.
    pub(crate) fn start_missing_channels(&self) -> bool {
        let aux = || self.parts.general.get_bool("aux_enabled");
        let missing = || self.parts.loopbacks.specs().iter().all(|s| s.channel != "aux");
        if !aux() || !missing() {
            return false;
        }
        let _building = lock(&self.building);
        // The channels may just have been set up, or taken down.
        if !aux() || !missing() || self.stopping() {
            return false;
        }
        let device = self.device_state();
        let spec = device.is_set().then(|| device.single_spec("aux", self.eq_mode_is_sonar(), true)).flatten();
        let Some(mut spec) = spec else { return false };
        self.aim(std::slice::from_mut(&mut spec));
        log::info!("{} is enabled but missing — creating it", spec.capture_name);
        if let Err(e) = self.parts.loopbacks.start(spec.clone()) {
            log::error!("could not start {}: {e}", spec.capture_name);
            return false;
        }
        self.ops.link_loopbacks(&[spec], LINK_ATTEMPTS, LINK_DELAY_S);
        self.queue_volumes(["aux".to_string()]);
        true
    }

    /// D-Bus: every channel, not more often than every few seconds.
    pub fn recreate_loopbacks(&self) {
        if self.ops.may_recreate() {
            let _building = lock(&self.building);
            self.setup_loopbacks();
        }
    }

    /// D-Bus: all but chat, which would throw Discord out of a call.
    pub fn recreate_game_media(&self) {
        self.recreate_some("game+media", |d, sonar, aux| {
            if sonar {
                self.ops.repair_sonar_configs();
            }
            d.game_media_specs(sonar, aux)
        });
    }

    /// D-Bus: one channel.
    pub fn recreate_single(&self, channel: &str) {
        if !single_eligible(channel) {
            return log::debug!("recreate {channel:?}: no loopback that is recreated on its own, skipping");
        }
        self.recreate_some(channel, |d, sonar, aux| d.single_spec(channel, sonar, aux).map(|s| vec![s]));
    }

    fn recreate_some(&self, what: &str, specs: impl FnOnce(&DeviceState, bool, bool) -> Option<Vec<Spec>>) {
        if !self.ops.may_recreate() {
            return log::debug!("recreate {what}: debounced");
        }
        let _building = lock(&self.building);
        let device = self.device_state();
        if !device.is_set() || self.stopping() {
            return log::info!("recreate {what}: no device, skipping");
        }
        log::info!("recreate {what}: requested via D-Bus");
        let aux = self.parts.general.get_bool("aux_enabled");
        let Some(mut specs) = specs(&device, self.eq_mode_is_sonar(), aux) else {
            return log::warn!("recreate {what}: no such channel");
        };
        self.aim(&mut specs);
        let streams = self.streams_on(&specs);
        for s in &specs {
            if let Err(e) = self.parts.loopbacks.start(s.clone()) {
                return log::error!("recreate {what}: {e}");
            }
        }
        self.ops.link_loopbacks(&specs, LINK_ATTEMPTS, LINK_DELAY_S);
        self.put_back(&streams, STREAMS_WAIT_S);
        log::info!("recreate {what}: done");
    }

    /// Makes ASM's microphone the default one, if a real one feeds it.
    fn claim_default_source(&self) {
        let tools = &self.parts.tools;
        match self.parts.sonar.resolve_micro_input_source() {
            None => log::info!(
                "Leaving the default input alone: nothing is feeding {MICRO_CAPTURE_OUT} (manual routing, or no \
                 microphone attached)"
            ),
            Some(source) if !tools.has_source(&source) => log::info!(
                "Leaving the default input alone: '{source}' feeds {MICRO_CAPTURE_OUT} but is not in the graph"
            ),
            Some(_) => {
                if let Err(e) = tools.set_default_source(MICRO_CAPTURE_OUT) {
                    log::warn!("Making {MICRO_CAPTURE_OUT} the default input failed: {e}");
                }
            }
        }
    }

    /// Without an EQ below it, a sink itself goes to the output chosen for
    /// its channel (#483).
    fn aim(&self, specs: &mut [Spec]) {
        for s in specs.iter_mut().filter(|s| !s.feeds_eq()) {
            let target = self.parts.sonar.channel_destination(&s.channel, None);
            if !target.is_empty() {
                s.target = target;
            }
        }
    }

    /// [`Core::aim`] for the running sinks: another output was chosen, or one
    /// was plugged in or out. Returns those that have to be linked again.
    pub(crate) fn retarget_simple_loopbacks(&self, data: Option<&Dump>) -> Vec<Spec> {
        let mut moved = self.parts.loopbacks.specs();
        moved.retain_mut(|s| {
            if s.feeds_eq() || s.target.is_empty() {
                return false;
            }
            let target = self.parts.sonar.channel_destination(&s.channel, data);
            if target.is_empty() || !self.parts.loopbacks.retarget(&s.channel, &target) {
                return false;
            }
            log::info!("channel '{}': output {} -> {target}", s.channel, s.target);
            s.target = target;
            true
        });
        moved
    }

    pub fn apply_channel_outputs(&self) {
        let sonar = &self.parts.sonar;
        // One look at the graph: the links do not depend on each other.
        let graph = self.parts.tools.pw_dump_or_none();
        let linked = sonar
            .ensure_spatial_eq_links(&sonar.spatial_channels(), graph.as_ref(), &[])
            .and_then(|_| sonar.ensure_physical_output_links(graph.as_ref(), &[]));
        if let Err(e) = linked {
            log::warn!("Linking the channel outputs failed: {e}");
        }
        let moved = self.retarget_simple_loopbacks(graph.as_ref());
        if !moved.is_empty() {
            self.ops.link_loopbacks(&moved, LINK_ATTEMPTS, LINK_DELAY_S);
        }
    }

    pub fn apply_spatial_audio(&self) {
        self.ops.apply_spatial_audio(self.parts.device.is_device_set());
    }

    pub fn regenerate_hesuvi(&self) -> bool {
        self.ops.regenerate_hesuvi(self.parts.device.is_device_set())
    }

    pub fn apply_streamer_mode(&self) {
        let _queued = lock(&self.streamer);
        self.ops.apply_streamer_mode();
    }

    pub fn apply_balance(&self) {
        let mut applied = lock(&self.balance);
        let levels = crate::balance::levels(&self.parts.general);
        self.ops.apply_output_balance(&self.device_state(), *applied);
        *applied = Some(levels);
    }
}
