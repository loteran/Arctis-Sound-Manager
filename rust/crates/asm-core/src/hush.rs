//! Mutes the outputs while the channels are rebuilt: a chain that starts
//! crackles. What is muted is on disk, so that whoever comes next unmutes it
//! should the daemon die in between.

use crate::lock;
use asm_base::{Cmd, RunError, Runner, Value};
use asm_svc::Which;
use asm_watchdog::{Cancel, Timers};
use std::collections::BTreeSet;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};

const REBUILD_S: f64 = 3.0;
const COMMAND_TIMEOUT: f64 = 2.0;

/// `$XDG_STATE_HOME/arctis_manager/hush.json`.
pub fn state_file(home: &Path) -> PathBuf {
    let base = std::env::var_os("XDG_STATE_HOME").filter(|d| !d.is_empty());
    base.map_or_else(|| home.join(".local/state"), PathBuf::from).join("arctis_manager/hush.json")
}

type Outputs = BTreeSet<String>;

#[derive(Default)]
struct State {
    hushed: Outputs,
    /// Cancels the unmute that is due.
    unmute: Option<Cancel>,
    warned: bool,
    shut_down: bool,
}

pub struct Hush {
    runner: Arc<dyn Runner>,
    which: Which,
    timers: Arc<dyn Timers>,
    state_file: PathBuf,
    /// Held over a whole mute or unmute: one started meanwhile has to see
    /// what this one leaves behind.
    state: Mutex<State>,
}

fn json(outputs: &Outputs) -> String {
    Value::from(outputs.iter().collect::<Vec<_>>()).dumps()
}

fn list(outputs: &Outputs) -> String {
    outputs.iter().map(String::as_str).collect::<Vec<_>>().join(", ")
}

/// `shlex.quote`.
fn quoted(s: &str) -> String {
    let plain = |c: char| c.is_ascii_alphanumeric() || "@%+=:,./-_".contains(c);
    if !s.is_empty() && s.chars().all(plain) { s.into() } else { format!("'{}'", s.replace('\'', r#"'"'"'"#)) }
}

impl Hush {
    pub fn new(
        runner: Arc<dyn Runner>, which: Which, timers: Arc<dyn Timers>, state_file: PathBuf,
    ) -> Arc<Hush> {
        Arc::new(Hush { runner, which, timers, state_file, state: Mutex::default() })
    }

    fn tool(&self, st: &mut State, name: &str) -> Option<String> {
        let path = (self.which)(name);
        if path.is_none() && !std::mem::replace(&mut st.warned, true) {
            log::warn!("{name} not found — output hush while rebuilding disabled");
        }
        path
    }

    fn pactl(&self, bin: &str, args: &[&str]) -> Result<String, RunError> {
        let argv = [&[bin], args].concat();
        Ok(self.runner.run(&Cmd::new(&argv).timeout(COMMAND_TIMEOUT))?.out())
    }

    fn unmute(&self, bin: &str, output: &str) -> Result<String, RunError> {
        self.pactl(bin, &["set-sink-mute", output, "0"])
    }

    fn record(&self, outputs: &Outputs) {
        let write = || {
            if outputs.is_empty() {
                return match std::fs::remove_file(&self.state_file) {
                    Err(e) if e.kind() != std::io::ErrorKind::NotFound => Err(e),
                    _ => Ok(()),
                };
            }
            std::fs::create_dir_all(self.state_file.parent().unwrap_or(Path::new("/")))?;
            std::fs::write(&self.state_file, json(outputs))
        };
        if let Err(e) = write() {
            log::debug!("hush state file update failed: {e}");
        }
    }

    fn schedule(self: &Arc<Self>) {
        let this = self.clone();
        let cancel = self.timers.after(REBUILD_S, Box::new(move || this.unhush()));
        let before = lock(&self.state).unmute.replace(cancel);
        if let Some(cancel) = before {
            cancel();
        }
    }

    /// At start: unmutes what a daemon that died left muted.
    pub fn recover(self: &Arc<Self>) {
        let retry = {
            let mut st = lock(&self.state);
            let Ok(text) = std::fs::read_to_string(&self.state_file) else { return };
            let Some(bin) = self.tool(&mut st, "pactl") else { return };
            let saved = Value::loads(&text).unwrap_or_default();
            let saved = saved.as_list().unwrap_or(&[]).iter().filter_map(Value::as_str);
            let (done, pending): (Outputs, Outputs) =
                saved.filter(|o| !o.is_empty()).map(str::to_string).partition(|o| {
                    let unmuted = self.unmute(&bin, o).is_ok();
                    let state = self.pactl(&bin, &["get-sink-mute", o]);
                    unmuted && state.is_ok_and(|s| !s.contains("yes") && s.contains("no"))
                });
            for o in &pending {
                log::warn!("could not unmute {o} left muted by a previous run; will retry");
            }
            if !done.is_empty() {
                log::info!("recovered outputs left muted by a previous run: {}", list(&done));
            }
            let retry = !pending.is_empty();
            st.hushed.extend(pending);
            self.record(&st.hushed);
            retry
        };
        if retry {
            self.schedule();
        }
    }

    /// Mutes `outputs` until the channels had time to come up.
    pub fn while_rebuilding(self: &Arc<Self>, outputs: Outputs) {
        let muted = {
            let mut st = lock(&self.state);
            // Nobody would be left to unmute them.
            if st.shut_down {
                return;
            }
            self.mute(&mut st, outputs)
        };
        if muted {
            self.schedule();
        }
    }

    /// Written once [`Hush::mute`] has dealt with what 1.7.14 left muted.
    fn healed_marker(&self) -> PathBuf {
        self.state_file.with_file_name("legacy-mute-healed")
    }

    /// Mutes what is not muted yet; whether anything is now.
    ///
    /// 1.7.14, stopped in the middle of a rebuild, left an output muted
    /// without a record, and WirePlumber restores that mute at every start.
    /// So the first time ever, an output that is muted gets unmuted as well.
    fn mute(&self, st: &mut State, mut outputs: Outputs) -> bool {
        outputs.remove("");
        if outputs.is_empty() {
            return false;
        }
        let Some(bin) = self.tool(st, "pactl") else { return false };
        let marker = self.healed_marker();
        let heal = !marker.exists();
        let mut healed = false;
        for o in outputs {
            if st.hushed.contains(&o) {
                continue;
            }
            let Ok(muted) = self.pactl(&bin, &["get-sink-mute", &o]) else { continue };
            healed |= muted.contains("yes") || muted.contains("no");
            if muted.contains("yes") {
                // From then on it is the user's own mute, and stays.
                if heal {
                    log::info!("{o} found muted, maybe left so by 1.7.14 — unmuting it once after the rebuild");
                    st.hushed.insert(o);
                    self.record(&st.hushed);
                }
                continue;
            }
            // On disk first: dying right after the mute must not lose it.
            st.hushed.insert(o.clone());
            self.record(&st.hushed);
            if self.pactl(&bin, &["set-sink-mute", &o, "1"]).is_err() {
                st.hushed.remove(&o);
                self.record(&st.hushed);
            }
        }
        if heal && healed {
            let dir = marker.parent().unwrap_or(Path::new("/"));
            if let Err(e) = std::fs::create_dir_all(dir).and_then(|()| std::fs::write(&marker, "")) {
                log::debug!("{} not written: {e}", marker.display());
            }
        }
        !st.hushed.is_empty()
    }

    fn unhush(&self) {
        let mut st = lock(&self.state);
        st.unmute = None;
        let hushed = std::mem::take(&mut st.hushed);
        if hushed.is_empty() {
            return;
        }
        let bin = self.tool(&mut st, "pactl");
        self.unmute_all(bin.as_deref(), &hushed);
        log::info!("chain rebuilt — outputs unmuted: {}", list(&hushed));
    }

    /// Unmutes `outputs`; what fails stays on disk.
    fn unmute_all(&self, bin: Option<&str>, outputs: &Outputs) {
        let mut failed = outputs.clone();
        failed.retain(|o| bin.is_none_or(|bin| self.unmute(bin, o).is_err()));
        for o in &failed {
            log::warn!("could not unmute {o} after the rebuild");
        }
        self.record(&failed);
    }

    /// Mutes the outputs before the channels go, and leaves it to systemd to
    /// unmute them: this process will not live that long.
    pub fn for_shutdown(&self, outputs: Outputs) {
        let mut st = lock(&self.state);
        if std::mem::replace(&mut st.shut_down, true) {
            return;
        }
        let due = st.unmute.take();
        if let Some(cancel) = due {
            cancel();
        }
        let pactl = self.tool(&mut st, "pactl");
        let systemd_run = self.tool(&mut st, "systemd-run");
        if let (Some(_), Some(_)) = (&pactl, &systemd_run) {
            self.mute(&mut st, outputs);
        }
        let hushed = std::mem::take(&mut st.hushed);
        if hushed.is_empty() {
            return;
        }
        if let (Some(pactl), Some(systemd_run)) = (&pactl, &systemd_run)
            && self.unmute_later(pactl, systemd_run, &hushed)
        {
            return;
        }
        log::warn!("could not schedule the unmute of {}; unmuting now", list(&hushed));
        self.unmute_all(pactl.as_deref(), &hushed);
    }

    fn unmute_later(&self, pactl: &str, systemd_run: &str, outputs: &Outputs) -> bool {
        let sh = (self.which)("sh").unwrap_or_else(|| "/bin/sh".into());
        let file = quoted(&self.state_file.to_string_lossy());
        let unmutes: Vec<String> =
            outputs.iter().map(|o| format!("{} set-sink-mute {} 0", quoted(pactl), quoted(o))).collect();
        // The file may be the next daemon's by then.
        let script = format!(
            r#"{}; [ "$(cat {file} 2>/dev/null)" = {} ] && rm -f {file}; true"#,
            unmutes.join("; "),
            quoted(&json(outputs)),
        );
        let delay = format!("--on-active={REBUILD_S}");
        let argv = [
            systemd_run, "--user", "--quiet", "--collect", "--timer-property=AccuracySec=100ms", &delay, &sh, "-c",
            &script,
        ];
        self.runner.run(&Cmd::new(&argv).timeout(COMMAND_TIMEOUT)).is_ok_and(|r| r.ok())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use asm_base::Output;
    use std::collections::{BTreeMap, HashSet};

    #[derive(Default)]
    struct Pactl {
        muted: Mutex<BTreeMap<String, bool>>,
        fail: HashSet<String>,
        calls: Mutex<Vec<Vec<String>>>,
    }

    impl Runner for Pactl {
        fn run(&self, cmd: &Cmd) -> Result<Output, RunError> {
            let a = &cmd.argv;
            lock(&self.calls).push(a.clone());
            let mut muted = lock(&self.muted);
            let output = a.get(2).cloned().unwrap_or_default();
            let said = match (a[1].as_str(), muted.get_mut(&output)) {
                ("get-sink-mute", None) => return Ok(Output { code: 1, ..Output::default() }),
                ("get-sink-mute", Some(true)) => "Mute: yes\n",
                ("get-sink-mute", _) => "Mute: no\n",
                ("set-sink-mute", _) if self.fail.contains(&output) => {
                    return Err(RunError::Timeout("pactl".into()));
                }
                ("set-sink-mute", Some(m)) => {
                    *m = a[3] == "1";
                    ""
                }
                _ => "",
            };
            Ok(Output { stdout: said.into(), ..Output::default() })
        }
    }

    /// Runs out at once, or never.
    struct FakeTimers(bool);
    impl Timers for FakeTimers {
        fn after(&self, _: f64, f: Box<dyn FnOnce() + Send>) -> Cancel {
            if self.0 {
                f();
            }
            Box::new(|| {})
        }
    }

    fn hush(pactl: &Arc<Pactl>, dir: &Path, at_once: bool, tools: &'static [&str]) -> Arc<Hush> {
        let which: Which = Arc::new(|n| tools.contains(&n).then(|| format!("/usr/bin/{n}")));
        Hush::new(pactl.clone(), which, Arc::new(FakeTimers(at_once)), dir.join("state/hush.json"))
    }
    const ALL: &[&str] = &["pactl", "systemd-run", "sh"];

    fn strings(v: &Value) -> Vec<String> {
        v.as_list().unwrap().iter().map(|s| s.as_str().unwrap().to_string()).collect()
    }
    fn muted(p: &Pactl) -> Vec<String> {
        lock(&p.muted).iter().filter(|(_, m)| **m).map(|(o, _)| o.clone()).collect()
    }

    #[test]
    fn parity() {
        for (i, c) in crate::tests::recorded("hush").iter().enumerate() {
            let pactl = Arc::new(Pactl {
                muted: Mutex::new(
                    c.get("muted").as_dict().unwrap().iter().map(|(k, v)| (k.clone(), v.truthy())).collect(),
                ),
                fail: strings(c.get("fail")).into_iter().collect(),
                ..Pactl::default()
            });
            let dir = tempfile::tempdir().unwrap();
            // The recording is of a version without the one-time repair.
            std::fs::create_dir(dir.path().join("state")).unwrap();
            std::fs::write(dir.path().join("state/legacy-mute-healed"), "").unwrap();
            let outputs = c.get("outputs").as_dict().unwrap().values().filter_map(Value::as_str);
            let all = strings(c.get("devs")).into_iter().chain(outputs.map(str::to_string)).collect();
            hush(&pactl, dir.path(), true, ALL).while_rebuilding(all);
            let mut calls = lock(&pactl.calls).clone();
            calls.sort();
            let mut want: Vec<Vec<String>> = c.get("calls").as_list().unwrap().iter().map(strings).collect();
            want.sort();
            assert_eq!(calls, want, "case {i}");
            let state = std::fs::read_to_string(dir.path().join("state/hush.json")).ok();
            assert_eq!(state.as_deref(), c.get("state").as_str(), "case {i}");
        }
    }

    /// 1.7.14 could leave an output muted for good; the user may mute one.
    #[test]
    fn a_forgotten_mute_is_lifted_once() {
        let dir = tempfile::tempdir().unwrap();
        let pactl = Arc::new(Pactl { muted: Mutex::new([("a".into(), true)].into()), ..Pactl::default() });
        // Nothing could be read yet.
        hush(&pactl, dir.path(), true, ALL).while_rebuilding(["away".into()].into());
        hush(&pactl, dir.path(), true, ALL).while_rebuilding(["a".into()].into());
        assert_eq!(muted(&pactl), [""; 0]);
        lock(&pactl.muted).insert("a".into(), true);
        hush(&pactl, dir.path(), true, ALL).while_rebuilding(["a".into()].into());
        assert_eq!(muted(&pactl), ["a"], "that one is the user's");
    }

    #[test]
    fn a_crashed_run_is_recovered() {
        let dir = tempfile::tempdir().unwrap();
        let pactl = Arc::new(Pactl { muted: Mutex::new([("a".into(), false)].into()), ..Pactl::default() });
        hush(&pactl, dir.path(), false, ALL).while_rebuilding(["a".into()].into());
        assert_eq!(muted(&pactl), ["a"]);
        let file = dir.path().join("state/hush.json");
        assert_eq!(std::fs::read_to_string(&file).unwrap(), r#"["a"]"#);
        // The next daemon.
        hush(&pactl, dir.path(), false, ALL).recover();
        assert_eq!(muted(&pactl), [""; 0]);
        assert!(!file.exists());
    }

    #[test]
    fn an_output_that_is_away_is_retried() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::create_dir(dir.path().join("state")).unwrap();
        let file = dir.path().join("state/hush.json");
        std::fs::write(&file, r#"["gone", "", 3]"#).unwrap();
        let pactl = Arc::new(Pactl::default());
        hush(&pactl, dir.path(), false, ALL).recover();
        assert_eq!(std::fs::read_to_string(&file).unwrap(), r#"["gone"]"#);
    }

    #[test]
    fn systemd_unmutes_after_a_shutdown() {
        let dir = tempfile::tempdir().unwrap();
        let pactl = Arc::new(Pactl { muted: Mutex::new([("it's".into(), false)].into()), ..Pactl::default() });
        let h = hush(&pactl, dir.path(), false, ALL);
        h.for_shutdown(["it's".into()].into());
        h.for_shutdown(["it's".into()].into());
        // A rebuild still under way must not mute for good.
        h.while_rebuilding(["other".into()].into());
        let calls = lock(&pactl.calls).clone();
        assert_eq!(calls.len(), 3, "{calls:?}");
        let file = dir.path().join("state/hush.json").display().to_string();
        let script = format!(
            r#"/usr/bin/pactl set-sink-mute 'it'"'"'s' 0; [ "$(cat {file} 2>/dev/null)" = '["it'"'"'s"]' ] && rm -f {file}; true"#
        );
        let want = [
            "/usr/bin/systemd-run", "--user", "--quiet", "--collect", "--timer-property=AccuracySec=100ms",
            "--on-active=3", "/usr/bin/sh", "-c", &script,
        ];
        assert_eq!(calls[2], want);
    }

    /// Without systemd nothing is muted at a shutdown, and what a rebuild
    /// muted before is unmuted at once.
    #[test]
    fn a_shutdown_without_systemd_leaves_nothing_muted() {
        let dir = tempfile::tempdir().unwrap();
        let pactl = Arc::new(Pactl { muted: Mutex::new([("a".into(), false)].into()), ..Pactl::default() });
        let h = hush(&pactl, dir.path(), false, &["pactl"]);
        h.while_rebuilding(["a".into()].into());
        h.for_shutdown(["b".into()].into());
        assert_eq!(muted(&pactl), [""; 0]);
        assert!(!dir.path().join("state/hush.json").exists());
    }
}
