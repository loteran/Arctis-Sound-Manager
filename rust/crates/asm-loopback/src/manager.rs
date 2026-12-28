//! At most one pw-loopback per channel, and which ones there should be.

use crate::orphan::TERMINATE_TIMEOUT_S;
use crate::{Host, Process, RealHost, Spec, build_argv, find_orphans, socket_env, terminate_orphan};
use asm_base::{Clock, RealClock};
use indexmap::IndexMap;
use std::io;
use std::sync::{Arc, Mutex, MutexGuard};

pub struct Manager {
    host: Arc<dyn Host>,
    clock: Arc<dyn Clock>,
    exe: String,
    /// Held over a whole start or stop, so that a channel never has two
    /// processes. `state` is only held for a moment: asking never waits.
    changing: Mutex<()>,
    state: Mutex<State>,
}

#[derive(Default)]
struct State {
    running: IndexMap<String, Box<dyn Process>>,
    /// What to bring back when it dies.
    specs: IndexMap<String, Spec>,
}

impl Default for Manager {
    fn default() -> Self {
        let exe = asm_base::run::which("pw-loopback");
        let exe = exe.map_or("pw-loopback".into(), |p| p.to_string_lossy().into_owned());
        Manager::new(Arc::new(RealHost::default()), Arc::new(RealClock), exe)
    }
}

impl Manager {
    pub fn new(host: Arc<dyn Host>, clock: Arc<dyn Clock>, exe: impl Into<String>) -> Manager {
        Manager { host, clock, exe: exe.into(), changing: Mutex::default(), state: Mutex::default() }
    }

    fn changing(&self) -> MutexGuard<'_, ()> {
        self.changing.lock().unwrap_or_else(|e| e.into_inner())
    }

    fn state(&self) -> MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// Runs the sink, in place of the one its channel had. Without success
    /// the channel's previous spec stays the one to bring back.
    pub fn start(&self, spec: Spec) -> io::Result<()> {
        let _changing = self.changing();
        self.end(&spec.channel);
        let p = self.launch(&spec)?;
        let mut st = self.state();
        st.running.insert(spec.channel.clone(), p);
        st.specs.insert(spec.channel.clone(), spec);
        Ok(())
    }

    /// Ends the channel's sink for good.
    pub fn stop(&self, channel: &str) {
        let _changing = self.changing();
        self.end(channel);
        self.state().specs.shift_remove(channel);
    }

    pub fn stop_all(&self) {
        let _changing = self.changing();
        let channels: Vec<String> = self.state().running.keys().cloned().collect();
        for c in channels {
            self.end(&c);
        }
        self.state().specs.clear();
    }

    /// Replaces all sinks; the first that fails ends it.
    pub fn recreate_all(&self, specs: Vec<Spec>) -> io::Result<()> {
        self.stop_all();
        specs.into_iter().try_for_each(|s| self.start(s))
    }

    /// Notes where a running sink is linked to from now on; the caller links
    /// it. Whether that is a change.
    pub fn retarget(&self, channel: &str, target: &str) -> bool {
        let mut st = self.state();
        let Some(spec) = st.specs.get_mut(channel).filter(|s| s.target != target) else { return false };
        spec.target = target.into();
        true
    }

    /// The sinks there should be.
    pub fn specs(&self) -> Vec<Spec> {
        self.state().specs.values().cloned().collect()
    }

    pub fn is_running(&self, channel: &str) -> bool {
        self.state().running.get_mut(channel).is_some_and(|p| p.exit_code().is_none())
    }

    /// Starts every sink again that is not running, except the channels in
    /// `skip`. What fails is tried again next time. Returns the channels.
    pub fn restart_dead(&self, skip: &[&str]) -> Vec<String> {
        let _changing = self.changing();
        let mut restarted = Vec::new();
        for spec in self.specs() {
            let channel = &spec.channel;
            if skip.contains(&channel.as_str()) {
                continue;
            }
            let rc = match self.state().running.get_mut(channel).map(|p| p.exit_code()) {
                Some(None) => continue,
                Some(Some(rc)) => rc.to_string(),
                None => "N/A".to_string(),
            };
            log::warn!("Loopback '{channel}' died unexpectedly (rc={rc}) — restarting");
            match self.launch(&spec) {
                Ok(p) => {
                    log::info!("Loopback '{channel}' restarted (pid={})", p.pid());
                    self.state().running.insert(channel.clone(), p);
                    restarted.push(channel.clone());
                }
                Err(e) => {
                    log::error!("Failed to restart loopback '{channel}': {e} — will retry next cycle")
                }
            }
        }
        restarted
    }

    fn launch(&self, spec: &Spec) -> io::Result<Box<dyn Process>> {
        let mut exclude = vec![self.host.pid()];
        exclude.extend(self.state().running.values().map(|p| p.pid()));
        for pid in find_orphans(&*self.host, &self.exe, &spec.capture_name, &exclude) {
            log::warn!(
                "Killing orphan pw-loopback pid={pid} ({}) — survivor of a previous ASM daemon",
                spec.capture_name
            );
            terminate_orphan(&*self.host, &*self.clock, &self.exe, pid, &spec.capture_name)?;
        }
        let argv = build_argv(&self.exe, spec);
        log::info!("Starting loopback '{}': {}", spec.channel, argv.join(" "));
        self.host.spawn(&argv, &socket_env(&*self.host))
    }

    fn end(&self, channel: &str) {
        let Some(mut p) = self.state().running.shift_remove(channel) else { return };
        let pid = p.pid();
        if p.exit_code().is_some() {
            log::debug!("Loopback '{channel}' had already exited");
            return;
        }
        log::info!("Stopping loopback '{channel}' (pid={pid})");
        let mut stop = || -> io::Result<()> {
            p.terminate()?;
            if p.wait(TERMINATE_TIMEOUT_S) {
                return Ok(());
            }
            log::warn!("Loopback '{channel}' did not exit after SIGTERM — sending SIGKILL (pid={pid})");
            p.kill()?;
            if !p.wait(TERMINATE_TIMEOUT_S) {
                log::error!("Loopback '{channel}' survived SIGKILL — leaking pid={pid}");
            }
            Ok(())
        };
        if let Err(e) = stop() {
            log::warn!("Error stopping loopback '{channel}': {e}");
        }
    }
}
