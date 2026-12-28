//! The life of a headset, with a fake one on a fake bus. Everything takes
//! milliseconds here.

use super::*;
use asm_base::{assets, logging};
use asm_hidraw::Hid;
use asm_profile::Profile;
use std::collections::VecDeque;
use std::sync::atomic::AtomicUsize;
use std::thread::JoinHandle;
use tempfile::TempDir;

const MS: Duration = Duration::from_millis(1);

fn pace() -> Pace {
    Pace {
        poll: 10 * MS,
        attach_retry: 10 * MS,
        configure_retry: 40 * MS,
        replay_settle: 10 * MS,
        replay_min_interval: Duration::ZERO,
        reset_min_interval: Duration::from_secs(60),
        reset_settle: 5 * MS,
        resume_probe: 50 * MS,
        resume_configure: 500 * MS,
        wake_checks: [5 * MS, 5 * MS],
    }
}

#[derive(Default)]
struct HeadsetState {
    closed: bool,
    gone: bool,
    /// Commands run into the kernel's timeout.
    hangs: bool,
    panics: bool,
    writes: usize,
    reports: VecDeque<Vec<u8>>,
}

/// A headset that answers nothing by itself.
#[derive(Default)]
struct Headset(Mutex<HeadsetState>, Condvar);

impl Headset {
    fn set(&self, f: impl FnOnce(&mut HeadsetState)) {
        f(&mut self.0.lock().unwrap());
        self.1.notify_all();
    }
    fn is_closed(&self) -> bool {
        self.0.lock().unwrap().closed
    }
}

impl Hid for Headset {
    fn write(&self, _: &[u8]) -> Result<(), HidError> {
        let mut st = self.0.lock().unwrap();
        st.writes += 1;
        if st.closed || st.gone {
            Err(HidError::Gone)
        } else if st.hangs {
            Err(HidError::Io(io::Error::from_raw_os_error(libc::ETIMEDOUT)))
        } else {
            Ok(())
        }
    }
    fn write_output(&self, data: &[u8]) -> Result<(), HidError> {
        self.write(data)
    }
    fn set_feature(&self, data: &[u8]) -> Result<(), HidError> {
        self.write(data)
    }
    fn get_feature(&self, _: u8, _: usize) -> Result<Vec<u8>, HidError> {
        Err(HidError::Gone)
    }
    fn read(&self, timeout: f64) -> Result<Option<Vec<u8>>, HidError> {
        let wait = Duration::from_secs_f64(timeout.clamp(0.0, 1.0));
        let idle = |s: &mut HeadsetState| !s.closed && !s.gone && !s.panics && s.reports.is_empty();
        let mut st = self.1.wait_timeout_while(self.0.lock().unwrap(), wait, idle).unwrap().0;
        if std::mem::take(&mut st.panics) {
            drop(st);
            panic!("on purpose");
        }
        if st.closed || st.gone { Err(HidError::Gone) } else { Ok(st.reports.pop_front()) }
    }
    fn close(&self) {
        self.set(|s| s.closed = true);
    }
}

#[derive(Default)]
struct WorldState {
    /// The headset on the bus.
    plugged: bool,
    denied: bool,
    /// New ones hang.
    hangs: bool,
    current: Option<Arc<Headset>>,
    holders: Vec<Holder>,
    card_missing: bool,
    awaits_output: bool,
    log: Vec<&'static str>,
}

struct World {
    state: Mutex<WorldState>,
    attached: AtomicUsize,
    dir: TempDir,
}

impl World {
    fn log(&self, what: &'static str) {
        self.state.lock().unwrap().log.push(what);
    }
    fn count(&self, what: &str) -> usize {
        self.state.lock().unwrap().log.iter().filter(|l| **l == what).count()
    }
    fn set(&self, f: impl FnOnce(&mut WorldState)) {
        f(&mut self.state.lock().unwrap());
    }
    fn headset(&self) -> Arc<Headset> {
        self.state.lock().unwrap().current.clone().unwrap()
    }
}

fn profile() -> Arc<Profile> {
    // One that is polled, initialised, and says when it is on.
    let mut p = asm_profile::load_file(&assets::devices().join("nova_7_perc_battery.yaml")).unwrap();
    (p.status_poll_interval, p.init_sleep_ms, p.radio_reconnect_probe_delay_ms) = (0.001, 0, 0);
    // Waits seconds for an answer.
    p.settings_readback.clear();
    Arc::new(p)
}

impl Headsets for World {
    fn attach(&self, _: &str) -> Result<Arc<Engine>, AttachError> {
        let mut st = self.state.lock().unwrap();
        if !st.plugged {
            return Err(AttachError::NoHeadset);
        }
        if st.denied {
            return Err(AttachError::Failed(io::Error::from_raw_os_error(libc::EACCES).to_string()));
        }
        let headset = Arc::new(Headset::default());
        headset.set(|s| s.hangs = st.hangs);
        st.current = Some(headset.clone());
        self.attached.fetch_add(1, Ordering::SeqCst);
        let (p, dir) = (profile(), self.dir.path());
        let pid = p.product_ids[0];
        let parts = asm_device::Parts::new(p, pid, &dir.join("settings"), dir.into(), Arc::new(RealClock));
        Ok(Engine::new(asm_device::Parts { device: Some(headset), usb_path: "1-1".into(), ..parts }))
    }
    fn holders(&self, _: &str) -> Vec<Holder> {
        self.state.lock().unwrap().holders.clone()
    }
    fn reset(&self, _: &str) -> io::Result<()> {
        self.log("reset");
        Ok(())
    }
}

impl Audio for World {
    fn configure(&self, _: &Arc<Engine>) -> bool {
        self.log("configure");
        !self.state.lock().unwrap().card_missing
    }
    fn finish(&self, _: &Arc<Engine>) {
        self.log("finish");
    }
    fn stop_screen(&self) {
        self.log("stop screen");
    }
    fn teardown(&self) {
        self.log("teardown");
    }
    fn no_device(&self) {
        self.log("no device");
    }
    fn awaits_output(&self) -> bool {
        self.state.lock().unwrap().awaits_output
    }
    fn on_status_key(&self, _: &Engine, _: &str, _: &Value) {}
    fn reconcile_routing(&self) {
        self.log("reconcile");
    }
}

struct Rig {
    world: Arc<World>,
    daemon: Arc<Daemon>,
    thread: Option<JoinHandle<()>>,
}

impl Rig {
    fn new(pace: Pace, setup: impl FnOnce(&mut WorldState)) -> Rig {
        let dir = tempfile::tempdir().unwrap();
        let general = Arc::new(Settings::load_from(dir.path().join("general.yaml"), None));
        let config = dir.path().to_path_buf();
        let world = Arc::new(World { state: Mutex::default(), attached: AtomicUsize::new(0), dir });
        world.set(setup);
        let daemon = Daemon::new(world.clone(), world.clone(), general, pace, config);
        Rig { world, daemon, thread: None }
    }
    fn run(mut self) -> Rig {
        let d = self.daemon.clone();
        self.thread = Some(std::thread::spawn(move || d.run()));
        self
    }
    fn until(&self, what: &str, done: impl Fn(&World) -> bool) {
        let end = Instant::now() + Duration::from_secs(10);
        while !done(&self.world) {
            assert!(Instant::now() < end, "never: {what}; {:?}", self.world.state.lock().unwrap().log);
            std::thread::sleep(MS);
        }
    }
    fn stop(&mut self) {
        self.daemon.stop();
        if let Some(t) = self.thread.take() {
            t.join().unwrap();
        }
    }
}

impl Drop for Rig {
    fn drop(&mut self) {
        self.daemon.stop();
    }
}

fn finished(n: usize) -> impl Fn(&World) -> bool {
    move |w| w.count("finish") >= n
}

#[test]
fn a_headset_appears_disappears_and_comes_back() {
    let mut rig = Rig::new(pace(), |_| {}).run();
    rig.until("looks for one", |w| w.count("no device") >= 3);
    assert_eq!(rig.daemon.status_json(), "{}");
    rig.world.set(|s| s.plugged = true);
    rig.until("set up", finished(1));
    let first = rig.world.headset();

    rig.world.set(|s| s.plugged = false);
    first.set(|s| s.gone = true);
    rig.until("taken down", |w| w.count("teardown") == 1);
    assert!(first.is_closed());
    rig.until("no headset any more", |_| rig.daemon.engine().is_none());
    // Nobody is there to hand its display back to.
    assert_eq!(rig.world.count("stop screen"), 0);

    rig.world.set(|s| s.plugged = true);
    rig.until("set up again", finished(2));
    rig.stop();
    let log = rig.world.state.lock().unwrap().log.clone();
    assert_eq!(log[log.len() - 2..], ["stop screen", "teardown"]);
    assert!(rig.world.headset().is_closed());
}

#[test]
fn stops_at_once() {
    let slow = Pace { attach_retry: Duration::from_secs(60), poll: Duration::from_secs(60), ..pace() };
    for plugged in [false, true] {
        let mut rig = Rig::new(slow, |s| s.plugged = plugged).run();
        rig.until("running", |w| w.count("no device") + w.count("finish") > 0);
        let started = Instant::now();
        rig.stop();
        assert!(started.elapsed() < Duration::from_secs(2));
    }
}

/// The sound card shows up after the HID device: the graph tells.
#[test]
fn a_late_sound_card_is_picked_up_from_the_graph() {
    let slow = Pace { configure_retry: Duration::from_secs(60), ..pace() };
    let rig = Rig::new(slow, |s| (s.plugged, s.card_missing) = (true, true)).run();
    rig.until("asked once", finished(1));
    rig.world.set(|s| s.card_missing = false);
    rig.daemon.graph_changed();
    rig.until("configured", finished(2));
    rig.daemon.graph_changed();
    std::thread::sleep(20 * MS);
    assert_eq!(rig.world.count("configure"), 2, "set up already");
}

#[test]
fn generic_mode_is_told_of_new_outputs() {
    let slow = Pace { attach_retry: Duration::from_secs(60), ..pace() };
    let rig = Rig::new(slow, |s| s.awaits_output = true).run();
    rig.until("looked", |w| w.count("no device") == 1);
    rig.daemon.graph_changed();
    rig.until("looked again", |w| w.count("no device") == 2);
    // Changes come in bursts.
    let started = Instant::now();
    rig.daemon.graph_changed();
    rig.until("looked a third time", |w| w.count("no device") == 3);
    assert!(started.elapsed() >= GRAPH_GAP / 2);
}

#[test]
fn a_hanging_headset_is_reset_once_and_keeps_its_channels() {
    let short = Pace { reset_min_interval: Duration::ZERO, ..pace() };
    let mut rig = Rig::new(short, |s| (s.plugged, s.hangs) = (true, true)).run();
    rig.until("attached again after the reset", |w| w.count("reset") == 1 && w.attached.load(Ordering::SeqCst) == 2);
    rig.until("set up again", finished(2));
    // It still hangs: another reset would not help either.
    let before = rig.world.headset().0.lock().unwrap().writes;
    rig.until("polled on", |w| w.headset().0.lock().unwrap().writes > before + 10);
    assert_eq!((rig.world.count("reset"), rig.world.count("teardown")), (1, 0));
    rig.stop();
    let record = std::fs::read_to_string(rig.world.dir.path().join("usb_resume_reset_state.json")).unwrap();
    let record = Value::loads(&record).unwrap();
    assert_eq!((record.get("attempts").as_i64(), record.get("last_success").as_bool()), (Some(1), Some(true)));
}

#[test]
fn a_failure_of_ours_reattaches_without_touching_the_sound() {
    let rig = Rig::new(pace(), |s| s.plugged = true).run();
    rig.until("set up", finished(1));
    rig.world.headset().set(|s| s.panics = true);
    rig.until("set up again", finished(2));
    assert_eq!(rig.world.count("teardown"), 0);
}

#[test]
fn sleep_lets_go_of_the_headset_and_keeps_the_channels() {
    let rig = Rig::new(pace(), |s| s.plugged = true).run();
    rig.until("set up", finished(1));
    let headset = rig.world.headset();
    rig.daemon.prepare_for_sleep();
    assert!(headset.is_closed());
    rig.until("let go", |_| rig.daemon.engine().is_none());
    std::thread::sleep(30 * MS);
    assert_eq!(rig.world.attached.load(Ordering::SeqCst), 1, "not while asleep");
    rig.daemon.resume_from_sleep();
    rig.until("set up again", finished(2));
    rig.until("routing checked", |w| w.count("reconcile") == 2);
    // It does not answer after the wake.
    rig.until("reset", |w| w.count("reset") == 1);
    rig.until("set up after the reset", finished(3));
    assert_eq!(rig.world.count("teardown"), 0);
}

/// A sleep without a headset must not keep the channels of a later one.
#[test]
fn unplugging_after_a_sleep_without_a_headset() {
    let rig = Rig::new(Pace { resume_configure: MS, ..pace() }, |_| {}).run();
    rig.until("running", |w| w.count("no device") > 0);
    rig.daemon.prepare_for_sleep();
    rig.daemon.resume_from_sleep();
    std::thread::sleep(20 * MS);
    rig.world.set(|s| s.plugged = true);
    rig.until("set up", finished(1));
    rig.world.set(|s| s.plugged = false);
    rig.world.headset().set(|s| s.gone = true);
    rig.until("taken down", |w| w.count("teardown") == 1);
}

#[test]
fn the_preferred_headset_is_attached_on_demand() {
    let rig = Rig::new(pace(), |s| s.plugged = true).run();
    rig.until("set up", finished(1));
    rig.daemon.reattach();
    rig.until("set up again", finished(2));
    assert_eq!((rig.world.count("stop screen"), rig.world.count("teardown")), (1, 1));
}

#[test]
fn status_changes_are_published_once() {
    let rig = Rig::new(pace(), |s| s.plugged = true);
    let seen: Arc<Mutex<Vec<String>>> = Arc::default();
    let s = seen.clone();
    rig.daemon.on_status(move |status| s.lock().unwrap().push(status.into()));
    let rig = rig.run();
    rig.until("set up", finished(1));
    rig.until("ready", |_| rig.daemon.state().ready);
    let p = profile();
    let mapping = &p.status.as_ref().unwrap().response_mapping[0];
    let mut report = mapping.prefix.clone();
    report.resize(64, 1);
    for _ in 0..3 {
        rig.world.headset().set(|s| s.reports.push_back(report.clone()));
    }
    rig.until("published", |_| !seen.lock().unwrap().is_empty());
    std::thread::sleep(30 * MS);
    let seen = seen.lock().unwrap().clone();
    assert_eq!(seen.last().unwrap(), &rig.daemon.status_json());
    assert!(seen.windows(2).all(|w| w[0] != w[1]), "{seen:?}");
}

#[test]
fn one_reset_per_hang() {
    let rig = Rig::new(pace(), |_| {});
    let (d, reset_long_ago) = (&rig.daemon, || rig.daemon.state().last_reset = None);
    assert!(!d.claim_reset("x", &[Holder { pid: 1, name: "other".into() }]), "another program has it");
    assert!(d.claim_reset("x", &[]));
    reset_long_ago();
    assert!(!d.claim_reset("x", &[]), "the first did not help");
    d.state().wedged_reset_spent = false;
    assert!(d.claim_reset("x", &[]), "a new hang");
    d.state().wedged_reset_spent = false;
    assert!(!d.claim_reset("x", &[]), "two within a minute");
}

#[test]
fn failing_polls_are_logged_now_and_then() {
    let error = |code| Err(HidError::Io(io::Error::from_raw_os_error(code)));
    let mut polls = Polls::default();
    let (hung, log) = logging::capture(|| {
        let hung: Vec<usize> = (1..=60).filter(|_| polls.note(&error(libc::ETIMEDOUT))).collect();
        polls.note(&Ok(()));
        hung
    });
    assert_eq!(hung, [5]);
    assert_eq!(log.iter().filter(|l| l.1.contains("Status poll USB error")).count(), 3);
    assert!(log.last().unwrap().1.contains("recovered after 60"));
    assert!((0..20).all(|_| !polls.note(&error(libc::EPIPE))), "refused, not hanging");
}

#[test]
fn an_attach_error_is_logged_once() {
    let rig = Rig::new(pace(), |_| {});
    let denied = AttachError::Failed(io::Error::from_raw_os_error(libc::EACCES).to_string());
    let ((), log) = logging::capture(|| {
        for e in [None, Some(&AttachError::NoHeadset), Some(&denied), Some(&denied)] {
            rig.daemon.note_attach(e);
        }
        rig.daemon.note_attach(None);
        rig.daemon.note_attach(Some(&AttachError::Failed("busy".into())));
    });
    assert_eq!(log.len(), 2, "{log:?}");
    assert_eq!(log[0].1.contains("udev"), cfg!(target_os = "linux"));
    assert!(log[1].1.contains("busy"));
}

/// Answers the status request, and notes every command.
#[derive(Default)]
struct Radio(Mutex<Vec<u8>>, Mutex<VecDeque<Vec<u8>>>);

impl Hid for Radio {
    fn write(&self, frame: &[u8]) -> Result<(), HidError> {
        self.0.lock().unwrap().push(frame[0]);
        if frame[0] == 0xb0 {
            self.1.lock().unwrap().push_back(vec![0xb0, 0, 0, 0, 0, 0, 0]);
        }
        Ok(())
    }
    fn write_output(&self, _: &[u8]) -> Result<(), HidError> {
        Ok(())
    }
    fn set_feature(&self, _: &[u8]) -> Result<(), HidError> {
        Ok(())
    }
    fn get_feature(&self, _: u8, _: usize) -> Result<Vec<u8>, HidError> {
        Err(HidError::Gone)
    }
    fn read(&self, _: f64) -> Result<Option<Vec<u8>>, HidError> {
        std::thread::sleep(MS);
        Ok(self.1.lock().unwrap().pop_front())
    }
    fn close(&self) {}
}

/// The Nova 5 is not polled: its audio source is asked for when it comes on.
#[test]
fn the_whole_status_is_asked_for_after_power_on() {
    let mut p = asm_profile::load_file(&assets::devices().join("nova_5.yaml")).unwrap();
    assert_eq!(p.status_poll_interval, 0.0);
    p.radio_reconnect_probe_delay_ms = 20;
    let (dir, radio) = (tempfile::tempdir().unwrap(), Arc::new(Radio::default()));
    let parts = asm_device::Parts::new(Arc::new(p), 0x2232, dir.path(), dir.path().into(), Arc::new(RealClock));
    let e = Engine::new(asm_device::Parts { device: Some(radio.clone()), ..parts });
    let stop = Arc::new(AtomicBool::new(false));
    let reader = std::thread::spawn({
        let (e, stop) = (e.clone(), stop.clone());
        move || e.read_loop(&stop)
    });
    wait_for_radio(&e);
    stop.store(true, Ordering::Relaxed);
    reader.join().unwrap().unwrap();
    assert_eq!(radio.0.lock().unwrap().last(), Some(&0xab));
}
