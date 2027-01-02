use crate::attach::{Bus, attach_on, connected_on};
use crate::*;
use asm_base::{Clock, Dict, RealClock, Value, dict, logging::capture};
use asm_hidraw::{Hid, HidError, Node, Options};
use asm_profile::{Profile, load_all, load_str};
use std::collections::VecDeque;
use std::io;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::time::Duration;

/// Real time, fifty times faster.
struct Fast;
const SPEED: f64 = 50.0;

impl Clock for Fast {
    fn monotonic(&self) -> f64 {
        RealClock.monotonic() * SPEED
    }
    fn sleep(&self, seconds: f64) {
        RealClock.sleep(seconds / SPEED);
    }
    fn wall(&self) -> f64 {
        0.0
    }
}

#[derive(Clone, Copy, Debug, PartialEq)]
enum Kind {
    Command,
    Output,
    Feature,
}

type Answer = Box<dyn Fn(&[u8]) -> Vec<Vec<u8>> + Send + Sync>;

/// A headset that answers commands through `answer`.
#[derive(Default)]
struct Fake {
    sent: Mutex<Vec<(Kind, Vec<u8>)>>,
    incoming: Mutex<VecDeque<Vec<u8>>>,
    came: Condvar,
    closed: AtomicBool,
    /// Commands failing before one succeeds; and how.
    failing: Mutex<usize>,
    unplugged: AtomicBool,
    answer: Mutex<Option<Answer>>,
    feature_reply: Mutex<Option<Vec<u8>>>,
}

impl Fake {
    fn push(&self, frame: &[u8]) {
        self.incoming.lock().unwrap().push_back(frame.to_vec());
        self.came.notify_all();
    }
    fn answering(self: Arc<Self>, f: impl Fn(&[u8]) -> Vec<Vec<u8>> + Send + Sync + 'static) -> Arc<Self> {
        *self.answer.lock().unwrap() = Some(Box::new(f));
        self
    }
    fn alive(&self) -> Result<(), HidError> {
        let gone = self.closed.load(Ordering::SeqCst) || self.unplugged.load(Ordering::SeqCst);
        if gone { Err(HidError::Gone) } else { Ok(()) }
    }
    fn take(&self, kind: Kind, data: &[u8]) -> Result<(), HidError> {
        self.alive()?;
        let mut failing = self.failing.lock().unwrap();
        if *failing > 0 {
            *failing -= 1;
            return Err(HidError::Io(io::ErrorKind::TimedOut.into()));
        }
        drop(failing);
        self.sent.lock().unwrap().push((kind, data.to_vec()));
        if let Some(f) = &*self.answer.lock().unwrap() {
            f(data).iter().for_each(|r| self.push(r));
        }
        Ok(())
    }
    fn commands(&self) -> Vec<Vec<u8>> {
        std::mem::take(&mut *self.sent.lock().unwrap()).into_iter().map(|(_, d)| d).collect()
    }
}

impl Hid for Fake {
    fn write(&self, frame: &[u8]) -> Result<(), HidError> {
        self.take(Kind::Command, frame)
    }
    fn write_output(&self, data: &[u8]) -> Result<(), HidError> {
        self.take(Kind::Output, data)
    }
    fn set_feature(&self, data: &[u8]) -> Result<(), HidError> {
        self.take(Kind::Feature, data)
    }
    fn get_feature(&self, _: u8, _: usize) -> Result<Vec<u8>, HidError> {
        self.alive()?;
        self.feature_reply.lock().unwrap().clone().ok_or(HidError::Io(io::ErrorKind::TimedOut.into()))
    }
    fn read(&self, timeout: f64) -> Result<Option<Vec<u8>>, HidError> {
        self.alive()?;
        let mut q = self.incoming.lock().unwrap();
        if q.is_empty() {
            q = self.came.wait_timeout(q, Duration::from_secs_f64(timeout / SPEED)).unwrap().0;
        }
        Ok(q.pop_front())
    }
    fn close(&self) {
        self.closed.store(true, Ordering::SeqCst);
        self.came.notify_all();
    }
}

struct Rig {
    engine: Arc<Engine>,
    fake: Arc<Fake>,
    dir: tempfile::TempDir,
    stop: Arc<AtomicBool>,
}

impl Drop for Rig {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::SeqCst);
        self.engine.close();
    }
}

fn parts(p: &Arc<Profile>, dir: &std::path::Path) -> Parts {
    Parts::new(p.clone(), 0x22a1, &dir.join("settings"), dir.to_path_buf(), Arc::new(Fast))
}

fn rig_in(dir: tempfile::TempDir, p: &Arc<Profile>, fake: Arc<Fake>) -> Rig {
    let mut parts = parts(p, dir.path());
    parts.device = Some(fake.clone());
    let (engine, stop) = (Engine::new(parts), Arc::new(AtomicBool::new(false)));
    let (e, s) = (engine.clone(), stop.clone());
    std::thread::spawn(move || e.read_loop(&s));
    Rig { engine, fake, dir, stop }
}

fn rig(p: &Arc<Profile>, fake: Arc<Fake>) -> Rig {
    rig_in(tempfile::tempdir().unwrap(), p, fake)
}

fn profile(yaml: &str) -> Arc<Profile> {
    let head = "device:\n  name: X\n  vendor_id: 0x1038\n  product_ids: [0x22a1]\n  \
                command_interface_index: [3, 0]\n  command_padding: {length: 4}\n";
    Arc::new(load_str(&(head.to_string() + yaml)).unwrap())
}

fn bundled() -> Vec<Arc<Profile>> {
    let dir = concat!(env!("CARGO_MANIFEST_DIR"), "/../../../src/arctis_sound_manager/devices");
    load_all(&[dir]).0
}

fn named(file: &str) -> Arc<Profile> {
    bundled().into_iter().find(|p| p.file.ends_with(file)).unwrap()
}

fn eventually(f: impl Fn() -> bool) {
    for _ in 0..400 {
        if f() {
            return;
        }
        std::thread::sleep(Duration::from_millis(5));
    }
    panic!("did not happen within two seconds");
}

const SETTINGS: &str = "  settings:\n    a:\n      vol: {type: slider, min: 0, max: 9, default: 5, \
                        update_sequence: [0x37, value]}\n      led: {type: slider, default: 3, \
                        update_sequence: [0xae, value.at_least_1, value.b1]}\n";

#[test]
fn init_sends_the_profile_sequence() {
    let p = profile(&format!(
        "{SETTINGS}  status: {{request: 0x0620, response_mapping: []}}\n  device_init:\n    - [0x49, settings.vol]\n    \
         - [sleep, 20]\n    - [status.request]\n    - [0xa3, settings.led.minutes_as_seconds_hi, \
         settings.led.minutes_as_seconds_lo]\n    - [1, settings.nope.wrong]\n"
    ));
    let r = rig(&p, Arc::default());
    assert_eq!(r.engine.last_push(), f64::NEG_INFINITY);
    assert!(!r.engine.init());
    assert_eq!(r.fake.commands(), [vec![0x49, 5], vec![6, 0x20], vec![0xa3, 0, 180]]);
    assert!(r.engine.last_push() > 0.0);
}

#[test]
fn a_failed_command_is_retried_once() {
    let p = profile("  device_init: [[1], [2], [3], [4], [5]]\n");
    let r = rig(&p, Arc::default());
    *r.fake.failing.lock().unwrap() = 3;
    assert!(!r.engine.init());
    assert_eq!(r.fake.commands(), [[2], [3], [4], [5]]);
}

#[test]
fn wedged_or_just_gone() {
    let p = profile("  device_init: [[1], [2], [3]]\n");
    let r = rig(&p, Arc::default());
    *r.fake.failing.lock().unwrap() = 4;
    assert!(r.engine.init(), "two of three commands failed");
    r.fake.unplugged.store(true, Ordering::SeqCst);
    assert!(r.engine.init());
    r.engine.close();
    assert!(!r.engine.init(), "closed on purpose");
    assert!(matches!(r.engine.request_status(), Ok(())));
    assert!(matches!(r.engine.send_report(3, false, &[1]), Err(HidError::Gone)));
}

const READBACK: &str = "  settings_readback:\n    - {request: 0x20, starts_with: 0x20, mapping: {vol: 1, led: 2}}\n  \
                        device_init: [[0x49, settings.vol], [0x50, settings.led]]\n";

fn stored(yaml: &str) -> tempfile::TempDir {
    let dir = tempfile::tempdir().unwrap();
    std::fs::create_dir(dir.path().join("settings")).unwrap();
    std::fs::write(dir.path().join("settings/1038_22a1.yaml"), yaml).unwrap();
    dir
}

fn answers(request: u8, reply: &'static [u8]) -> impl Fn(&[u8]) -> Vec<Vec<u8>> {
    move |f| if f.first() == Some(&request) { vec![reply.to_vec()] } else { vec![] }
}

/// What was never chosen here is taken from the headset, the rest is not.
#[test]
fn readback_fills_in_unchosen_settings() {
    let p = profile(&format!("{SETTINGS}{READBACK}"));
    let r = rig_in(stored("vol: 2\n"), &p, Arc::<Fake>::default().answering(answers(0x20, &[0x20, 7, 9])));
    r.engine.init();
    assert_eq!(r.fake.commands(), [vec![0x20], vec![0xae, 9, 0], vec![0x49, 2], vec![0x50, 9]]);
    assert!(!r.engine.store.chosen("led") && r.engine.store.chosen("vol"));
}

#[test]
fn readback_wins_where_the_profile_says_so() {
    let p = profile(&format!("{SETTINGS}{READBACK}  settings_readback_wins: true\n"));
    let r = rig_in(stored("vol: 2\n"), &p, Arc::<Fake>::default().answering(answers(0x20, &[0x20, 7, 3])));
    r.engine.init();
    assert_eq!(r.engine.setting_value("vol"), 7);
    // Out of the profile's range: not taken over.
    r.fake.push(&[0x20, 200, 3]);
    r.engine.replay();
    assert_eq!(r.engine.setting_value("vol"), 7);
}

#[test]
fn without_a_reply_the_device_keeps_its_settings_or_gets_ours() {
    let late = |wins: &str| {
        let p = profile(&format!("{SETTINGS}{READBACK}{wins}"));
        let r = rig_in(stored("vol: 2\n"), &p, Arc::default());
        r.engine.init();
        let sent = r.fake.commands();
        r.engine.handle(&[0x20, 8, 3]);
        (sent, r.engine.setting_value("vol"))
    };
    assert_eq!(late(""), (vec![vec![0x20], vec![0x49, 2], vec![0x50, 3]], 2));
    assert_eq!(late("  settings_readback_wins: true\n"), (vec![vec![0x20]], 8), "a late reply still wins");
}

#[test]
fn feature_readback() {
    let p = profile(&format!(
        "{SETTINGS}  settings_readback:\n    - {{request: 0x20, starts_with: 0x20, reply: feature, report_id: 1, \
         size: 8, silent: true, mapping: {{vol: 1}}}}\n"
    ));
    let r = rig(&p, Arc::default());
    *r.fake.feature_reply.lock().unwrap() = Some(vec![0x20, 4]);
    r.engine.init();
    assert_eq!(r.engine.setting_value("vol"), 4);
    assert_eq!(r.fake.commands(), [[0x20]], "silent: not written back");
}

#[test]
fn set_setting_stores_sends_and_saves_once() {
    let p = profile(&format!("{SETTINGS}  save_command: 0x09\n"));
    let r = rig(&p, Arc::default());
    for v in 1..=4 {
        r.engine.set_setting("vol", v).unwrap();
    }
    assert_eq!(r.fake.commands(), [[0x37, 1], [0x37, 2], [0x37, 3], [0x37, 4]]);
    eventually(|| !r.fake.sent.lock().unwrap().is_empty());
    std::thread::sleep(Duration::from_millis(100));
    assert_eq!(r.fake.commands(), [[0x09]]);
    let file = r.dir.path().join("settings/1038_22a1.yaml");
    assert_eq!(std::fs::read_to_string(file).unwrap(), "dial_interface: -1\nled: 3\nvol: 4\n");
    assert!(r.engine.set_setting("nope", 1).is_err());
    r.engine.close();
    assert!(r.engine.set_setting("vol", 5).is_err());
    assert_eq!(r.engine.setting_value("vol"), 5, "kept for the next connect");
}

#[test]
fn commands_keep_their_distance() {
    let p = profile("  time_between_commands_ms: 500\n  device_init: [[1], [2], [3]]\n");
    let r = rig(&p, Arc::default());
    let at = Fast.monotonic();
    r.engine.init();
    assert!(Fast.monotonic() - at >= 1.0);
}

const STATUS: &str = "  status:\n    request: 0xb0\n    extra_requests: [0xb1]\n    response_mapping:\n      \
                      - {starts_with: 0xb0, power: 1, charge: 2}\n  status_parse:\n    \
                      power: {type: on_off, on: 1, off: 0}\n  online_status: {status_variable: power, online_value: online}\n";

#[test]
fn status_and_its_callbacks() {
    let r = rig(&profile(STATUS), Arc::<Fake>::default().answering(answers(0xb0, &[0xb0, 1, 50])));
    let (keys, all) = (Arc::new(Mutex::new(Vec::new())), Arc::new(Mutex::new(Vec::<Dict>::new())));
    let (k, a, e) = (keys.clone(), all.clone(), Arc::downgrade(&r.engine));
    r.engine.on_status_key(move |name, v| k.lock().unwrap().push(format!("{name}={}", v.dumps())));
    r.engine.on_status_change(move |s| {
        // The engine may be asked from inside a callback.
        assert!(e.upgrade().is_none_or(|e| e.online()));
        a.lock().unwrap().push(s.clone());
    });
    assert!(!r.engine.online());
    r.engine.request_status().unwrap();
    eventually(|| !all.lock().unwrap().is_empty());
    assert_eq!(*all.lock().unwrap(), [dict! {"charge" => 50, "power" => "on"}]);
    assert!(r.engine.handle(&[0xb0, 1, 50]));
    assert!(r.engine.handle(&[0xb0, 1, 49]) && !r.engine.handle(&[1]) && !r.engine.handle(&[]));
    assert_eq!(*keys.lock().unwrap(), ["charge=50", "power=1", "charge=49"]);
    assert_eq!(r.engine.raw_status("charge"), Value::Int(49));
    assert_eq!(r.engine.raw_status("x"), Value::Null);
    assert!(r.engine.probe_status(1.0));
    *r.fake.answer.lock().unwrap() = None;
    r.fake.incoming.lock().unwrap().clear();
    std::thread::sleep(Duration::from_millis(20));
    assert!(!r.engine.probe_status(1.0));
}

/// The Arctis Pro Wireless answers in order and without an opcode.
#[test]
fn untagged_replies_are_told_apart() {
    let p = named("arctis_pro_wireless.yaml");
    let fake = Arc::<Fake>::default().answering(|f| match f {
        [0x41, 0xaa, ..] => vec![vec![4, 2, 0]],
        [0x40, 0xaa, ..] => vec![vec![3, 9, 9]],
        [0x42, 0xaa, ..] => vec![vec![0, 9, 9]],
        _ => vec![],
    });
    let r = rig(&p, fake);
    r.engine.request_status().unwrap();
    eventually(|| !r.engine.raw_status("charge_slot_battery").is_null());
    let raw = |k| r.engine.raw_status(k).as_i64();
    assert_eq!(raw("headset_power_status"), Some(4));
    assert_eq!(raw("headset_battery_charge"), Some(3));
    assert_eq!(raw("charge_slot_battery"), Some(0));
    assert!(r.engine.online());
    r.engine.handle(&[2, 2, 2]);
    assert_eq!(raw("headset_battery_charge"), Some(3), "an unsolicited frame answers nothing");
}

/// A base whose battery is at 50% (2, also the code for "offline").
fn pro_wireless(link: Vec<Vec<u8>>) -> Rig {
    let fake = Arc::<Fake>::default().answering(move |f| match f {
        [0x41, 0xaa, ..] => link.clone(),
        [0x40, 0xaa, ..] => vec![vec![2, 0, 0]],
        [0x42, 0xaa, ..] => vec![vec![0, 0, 0]],
        _ => vec![],
    });
    let dir = tempfile::tempdir().unwrap();
    let parts = parts(&named("arctis_pro_wireless.yaml"), dir.path());
    let parts = Parts { device: Some(fake.clone()), product_id: 0x1290, ..parts };
    let (engine, stop) = (Engine::new(parts), Arc::new(AtomicBool::new(false)));
    let (e, s) = (engine.clone(), stop.clone());
    std::thread::spawn(move || e.read_loop(&s));
    Rig { engine, fake, dir, stop }
}

/// The battery's reply was read as the link state (#507).
#[test]
fn a_lost_request_does_not_shift_the_replies() {
    let r = pro_wireless(vec![]);
    let raw = |k| r.engine.raw_status(k).as_i64();
    r.engine.request_status().unwrap();
    eventually(|| !r.engine.raw_status("charge_slot_battery").is_null());
    assert_eq!(raw("headset_power_status"), None);
    assert_eq!(raw("headset_battery_charge"), Some(2));
    assert_eq!(raw("charge_slot_battery"), Some(0));
}

#[test]
fn an_unsent_request_does_not_shift_the_replies() {
    let r = pro_wireless(vec![vec![4, 2, 0]]);
    r.engine.request_status().unwrap();
    eventually(|| !r.engine.raw_status("charge_slot_battery").is_null());
    *r.fake.failing.lock().unwrap() = 1;
    // Only the battery's request fails.
    r.engine.request_extra_status().unwrap();
    std::thread::sleep(Duration::from_millis(50));
    assert_eq!(r.engine.raw_status("headset_battery_charge").as_i64(), Some(2));
    assert!(r.engine.online());
}

/// A headset the kernel driver polls as well.
fn polled(p: &Arc<Profile>, polls: fn(i64, &str) -> Option<i64>) -> Rig {
    let dir = tempfile::tempdir().unwrap();
    let fake = Arc::<Fake>::default();
    let parts = Parts { device: Some(fake.clone()), kernel_polls: polls, ..parts(p, dir.path()) };
    Rig { engine: Engine::new(parts), fake, dir, stop: Arc::default() }
}

#[test]
fn the_kernels_status_polls_are_shared() {
    let p = profile(&format!("{STATUS}  listen_interface_indexes: [3]\n"));
    let r = polled(&p, |pid, _| (pid == 0x22a1).then_some(3));
    let sent = || {
        r.engine.poll_status().unwrap();
        r.fake.commands()
    };
    assert_eq!(sent(), [[0xb0], [0xb1]], "no reply was seen yet");
    r.engine.handle(&[0xb0, 1, 50]);
    assert_eq!(sent(), [[0xb1]]);
    r.engine.request_status().unwrap();
    assert_eq!(r.fake.commands(), [[0xb0], [0xb1]], "whoever needs an answer asks");
    Fast.sleep(11.0);
    assert_eq!(sent(), [[0xb0], [0xb1]], "the driver stopped asking");

    let elsewhere: [fn(i64, &str) -> Option<i64>; 2] = [|_, _| None, |_, _| Some(5)];
    for polls in elsewhere {
        let r = polled(&p, polls);
        r.engine.handle(&[0xb0, 1, 50]);
        r.engine.poll_status().unwrap();
        assert_eq!(r.fake.commands(), [[0xb0], [0xb1]], "its replies cannot be read here");
    }
}

/// The Arctis 9 answers without an opcode: what was not asked for here
/// answers the kernel.
#[test]
fn untagged_replies_to_the_kernel_count() {
    let p = profile(
        "  listen_interface_indexes: [3]\n  status:\n    request: 0x0020\n    response_mapping:\n      \
         - {reply_to: 0x0020, charge: 1}\n",
    );
    let r = polled(&p, |_, _| Some(3));
    r.engine.handle(&[7, 40]);
    assert!(r.engine.raw_status("charge").is_null(), "the driver is not known to ask");
    r.engine.poll_status().unwrap();
    r.engine.handle(&[7, 41]);
    r.engine.handle(&[7, 42]);
    assert_eq!(r.engine.raw_status("charge"), Value::Int(42));
    r.fake.commands();
    r.engine.poll_status().unwrap();
    assert!(r.fake.commands().is_empty());
}

/// The Arctis Pro Wireless base must not be asked twice (#482).
#[test]
fn the_pro_wireless_is_left_to_the_kernel() {
    let p = named("arctis_pro_wireless.yaml");
    let polled = |polls| {
        let dir = tempfile::tempdir().unwrap();
        let fake = Arc::<Fake>::default();
        let parts = parts(&p, dir.path());
        let parts = Parts { device: Some(fake.clone()), kernel_polls: polls, product_id: 0x1290, ..parts };
        Rig { engine: Engine::new(parts), fake, dir, stop: Arc::default() }
    };
    let r = polled(|_, _| Some(0));
    let raw = |k| r.engine.raw_status(k);
    r.engine.request_status().unwrap();
    assert!(r.fake.commands().is_empty(), "the driver has just been found");
    // The link state, then the battery.
    r.engine.handle(&[4, 2, 0]);
    r.engine.handle(&[3, 0, 0]);
    r.engine.handle(&[9, 9, 0]);
    assert_eq!((raw("headset_power_status"), raw("headset_battery_charge")), (4.into(), 3.into()));
    Fast.sleep(8.0);
    r.engine.handle(&[2, 2, 0]);
    Fast.sleep(8.0);
    r.engine.poll_status().unwrap();
    assert!(r.fake.commands().is_empty());
    r.engine.set_setting("mic_side_tone", 4).unwrap();
    assert_eq!(r.fake.commands()[0][..3], [0x39, 0xaa, 4], "settings still go out");
    Fast.sleep(3.0);
    r.engine.poll_status().unwrap();
    assert_eq!(r.fake.commands().len(), 3, "the driver went quiet");

    let r = polled(|_, _| None);
    r.engine.request_status().unwrap();
    assert_eq!(r.fake.commands().len(), 3);
}

#[test]
fn a_failing_extra_request_does_not_fail_the_poll() {
    let p = profile(&STATUS.replace("[0xb1]", "[0xb1, 0xb2]"));
    let r = polled(&p, |_, _| None);
    *r.fake.failing.lock().unwrap() = 1;
    assert!(r.engine.request_status().is_err());
    *r.fake.failing.lock().unwrap() = 1;
    r.engine.request_extra_status().unwrap();
    assert_eq!(r.fake.commands(), [[0xb2]]);
    r.fake.unplugged.store(true, Ordering::SeqCst);
    assert!(matches!(r.engine.request_extra_status(), Err(HidError::Gone)));
}

/// The Nova 5's QuickSwitch button chooses its audio source, too.
#[test]
fn nova_5_audio_source() {
    let p = named("nova_5.yaml");
    let source = |r: &Rig| r.engine.status().get("audio_source").cloned().unwrap_or_default();
    let fake = Arc::<Fake>::default().answering(answers(0xab, &[0xab, 1, 0]));
    let r = rig(&p, fake);
    r.engine.init();
    assert_eq!(r.engine.setting_value("audio_source"), 1, "never chosen here");
    r.fake.commands();
    r.engine.request_status().unwrap();
    assert!(r.fake.commands().iter().any(|f| f[0] == 0xab));
    eventually(|| source(&r).as_str() == Some("audio_source_bluetooth"));
    // Behind the replies still to be read, as on the wire.
    r.fake.push(&[0xaa, 0, 3]);
    eventually(|| source(&r).as_str() == Some("audio_source_dongle"));

    r.engine.set_setting("audio_source", 1).unwrap();
    r.engine.set_setting("wireless_mode", 0).unwrap();
    let sent = r.fake.commands();
    assert!(sent.iter().any(|f| f.starts_with(&[0xaa, 1])), "{sent:?}");
    r.engine.replay();
    let sent = r.fake.commands();
    assert!(sent.iter().any(|f| f.starts_with(&[0x35, 0])), "{sent:?}");
    assert!(!sent.iter().any(|f| f[0] == 0xaa), "the button's choice stays: {sent:?}");
}

/// The Nova 5's EQ gains are encoded in a way of its own.
#[test]
fn probe_replies_say_how_gains_are_encoded() {
    let encoding = |file: &str| {
        let r = rig(&named(file), Arc::default());
        let probed = r.engine.probe_device(0.01);
        probed["replies"].as_list().unwrap()[0].get("gain_encoding").clone()
    };
    assert_eq!(encoding("nova_5.yaml").as_str(), Some("offset_binary"));
}

#[test]
fn read_loop_ends() {
    let p = profile(STATUS);
    let fake = Arc::<Fake>::default();
    let dir = tempfile::tempdir().unwrap();
    let mut parts = parts(&p, dir.path());
    parts.device = Some(fake.clone());
    let e = Engine::new(parts);
    assert!(e.read_loop(&Arc::new(AtomicBool::new(true))).is_ok());
    fake.unplugged.store(true, Ordering::SeqCst);
    assert!(matches!(e.read_loop(&Arc::default()), Err(HidError::Gone)));
    e.close();
    assert!(matches!(e.read_loop(&Arc::default()), Err(HidError::Gone)));
}

struct FakeBus(Vec<(Node, Arc<Fake>)>);

impl Bus for FakeBus {
    fn scan(&self) -> io::Result<Vec<Node>> {
        Ok(self.0.iter().map(|(n, _)| n.clone()).collect())
    }
    fn open(&self, node: &Node, _: Options) -> io::Result<Arc<dyn Hid>> {
        let (_, f) = self.0.iter().find(|(n, _)| n == node).unwrap();
        if f.unplugged.load(Ordering::SeqCst) { Err(io::ErrorKind::PermissionDenied.into()) } else { Ok(f.clone()) }
    }
}

fn node(n: i64, pid: i64, interface: i64, usb_path: &str) -> (Node, Arc<Fake>) {
    let path = format!("/dev/fake{n}").into();
    (Node { path, vendor_id: 0x1038, product_id: pid, interface, usb_path: usb_path.into() }, Arc::default())
}

#[test]
fn attaches_the_preferred_unit() {
    let bus = FakeBus(vec![
        node(0, 0x22a1, 3, "1-1"),
        node(1, 0x22a1, 4, "1-1"),
        node(2, 0x22a1, 3, "1-2"),
        node(3, 0x22a1, 4, "1-2"),
        node(4, 0x9999, 3, "1-3"),
    ]);
    let dir = tempfile::tempdir().unwrap();
    let ps = [profile(&format!("{STATUS}  listen_interface_indexes: [3]\n  dial_interface_index: 4\n"))];
    let ids: Vec<_> = connected_on(&bus, &ps).iter().map(|d| d["id"].as_str().unwrap().to_string()).collect();
    assert_eq!(ids, ["1038:22a1@1-1", "1038:22a1@1-2"]);
    let to = |preferred: &str| attach_on(&bus, &ps, preferred, |p, _| parts(p, dir.path()));
    assert_eq!(to("").unwrap().usb_path, "1-1");
    assert_eq!(to("1038:22a1@9-9").unwrap().usb_path, "1-1");
    // The only one of its model was moved to another port.
    let mut other = node(5, 0x22a1, 3, "1-4");
    other.0.product_id = 0x22a5;
    let two = FakeBus(vec![node(0, 0x22a1, 3, "1-1"), other]);
    let mut both = (*ps[0]).clone();
    both.product_ids.push(0x22a5);
    let e = attach_on(&two, &[Arc::new(both)], "1038:22a5@9-9", |p, _| parts(p, dir.path())).unwrap();
    assert_eq!(e.usb_path, "1-4");
    let e = to("1038:22a1@1-2").unwrap();
    assert_eq!(e.usb_path, "1-2");

    // The dial interface is remembered once it reported.
    let (stop, e2) = (Arc::new(AtomicBool::new(false)), e.clone());
    let s = stop.clone();
    let reader = std::thread::spawn(move || e2.read_loop(&s));
    bus.0[3].1.push(&[0xb0, 1, 1]);
    eventually(|| e.store.get("dial_interface") == Some(4));
    e.send_report(4, true, &[7]).unwrap();
    e.send_report(3, false, &[8]).unwrap();
    assert!(matches!(e.send_report(5, false, &[8]), Err(HidError::Gone)));
    assert_eq!(*bus.0[3].1.sent.lock().unwrap(), [(Kind::Feature, vec![7])]);
    assert_eq!(*bus.0[2].1.sent.lock().unwrap(), [(Kind::Output, vec![8])]);
    stop.store(true, Ordering::SeqCst);
    reader.join().unwrap().unwrap();
    e.close();
    assert!(bus.0[3].1.closed.load(Ordering::SeqCst));
}

#[test]
fn attach_failures() {
    let ps = [profile("")];
    let dir = tempfile::tempdir().unwrap();
    let on = |bus: FakeBus| attach_on(&bus, &ps, "", |p, _| parts(p, dir.path())).err().unwrap();
    assert!(matches!(on(FakeBus(vec![node(0, 0x22a1, 0, "1-1")])), AttachError::NoHeadset));
    let busy = node(0, 0x22a1, 3, "1-1");
    busy.1.unplugged.store(true, Ordering::SeqCst);
    assert!(on(FakeBus(vec![busy])).to_string().starts_with("open /dev/fake0: "));
}

/// Any profile that claims its unit first is the one used.
#[test]
fn every_bundled_headset_attaches_inits_and_survives_any_report() {
    let all = bundled();
    let mut seed = 3u64;
    let mut rnd = move |n: usize| {
        seed = seed.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
        (seed >> 33) as usize % n
    };
    for p in all.iter().filter(|p| !p.generic && !p.audio_only) {
        let dir = tempfile::tempdir().unwrap();
        let mut unit = node(0, p.product_ids[0], p.command_interface, "1-1");
        unit.0.vendor_id = p.vendor_id;
        let fake = unit.1.clone();
        let e = attach_on(&FakeBus(vec![unit]), &all, "", |p, _| parts(p, dir.path())).unwrap();
        assert!(Arc::ptr_eq(&e.profile, p), "{}", p.name);
        let (_, logs) = capture(|| assert!(!e.init(), "{}", p.name));
        assert!(logs.iter().all(|(level, _)| *level > log::Level::Error), "{}: {logs:?}", p.name);
        e.replay();
        e.send_shutdown_commands();
        for s in &p.settings {
            let v = s.default.as_i64().unwrap_or(1);
            e.set_setting(&s.name, v).unwrap_or_else(|err| panic!("{} {}: {err}", p.name, s.name));
        }
        let flat = vec![Value::Int(20); 10];
        assert_eq!(e.send_eq(&flat), p.has_hardware_eq(), "{}", p.name);
        assert!(!p.device_init.is_empty() || p.settings.is_empty() || !fake.commands().is_empty());
        let mut prefixes: Vec<Vec<u8>> = p.settings_readback.iter().map(|r| r.prefix.clone()).collect();
        prefixes.extend(p.status.iter().flat_map(|s| &s.response_mapping).map(|m| m.prefix.clone()));
        prefixes.push(vec![]);
        for i in 0..300 {
            let mut frame = prefixes[i % prefixes.len()].clone();
            frame.resize_with(frame.len() + 64, || rnd(256) as u8);
            frame.truncate(rnd(frame.len() + 1));
            capture(|| e.handle(&frame));
            e.online();
        }
        e.close();
    }
}

#[test]
fn store_files() {
    let p = profile(SETTINGS);
    let open = |yaml: &str| {
        let dir = stored(yaml);
        let (s, logs) = capture(|| Store::open(&dir.path().join("settings"), 0x1038, 0x22a1, &p.settings));
        (s, logs.len(), dir)
    };
    let (s, logs, _d) = open("vol: '7'\nled: x\nunknown: 1\n");
    assert_eq!((s.get("vol"), s.get("led"), s.get("unknown"), logs), (Some(7), Some(3), None, 1));
    assert_eq!(s.ordered().keys().collect::<Vec<_>>(), ["dial_interface", "vol", "led"]);
    for broken in ["vol: [", "- 1\n", ""] {
        let (s, logs, d) = open(broken);
        assert_eq!((s.get("vol"), logs), (Some(5), 1));
        assert!(d.path().join("settings/1038_22a1.yaml.broken").exists());
    }
    let dir = tempfile::tempdir().unwrap();
    let s = Store::open(dir.path(), 1, 2, &p.settings);
    std::thread::scope(|t| {
        for n in ["vol", "led"] {
            let s = &s;
            t.spawn(move || (0..20).for_each(|i| s.set(n, i).unwrap()));
        }
    });
    let again = Store::open(dir.path(), 1, 2, &p.settings);
    assert_eq!((again.get("vol"), again.get("led")), (Some(19), Some(19)));
}

#[test]
fn eq_bands_are_checked() {
    let l = |v: &[f64]| v.iter().map(|f| Value::Float(*f)).collect::<Vec<_>>();
    let ok = [0.4, 20.0, 40.0, 41.0, -5.0, 20.5, 21.5, 20.0, 20.0, 1e300];
    let (got, logs) = capture(|| sanitise_eq_bands(10, &l(&ok)));
    assert_eq!((got.unwrap(), logs.len()), ([0, 20, 40, 40, 0, 20, 22, 20, 20, 40], 1));
    assert!(sanitise_eq_bands(10, &l(&ok[..9])).is_none());
    assert!(sanitise_eq_bands(10, &l(&[f64::NAN; 10])).is_none());
    assert!(sanitise_eq_bands(10, &vec![Value::Bool(true); 10]).is_none());
    assert_eq!(sanitise_eq_bands(12, &l(&[50.0; 10])), Some([44; 10]));
}

#[test]
fn the_on_device_eq_follows_the_mode() {
    let p = profile("  hardware_eq: {command: [6, 0x33], preset_select: [6, 0x2e], custom_preset_id: 4, zero_at: 24}\n");
    let r = rig(&p, Arc::default());
    assert!(!r.engine.reconcile_eq(), "no stored curve");
    let curve: Vec<i64> = (15..25).collect();
    std::fs::write(r.dir.path().join("eq_bands.json"), Value::from(curve.clone()).dumps()).unwrap();
    r.engine.reset_eq_mode();
    assert!(r.engine.reconcile_eq() && !r.engine.reconcile_eq());
    let mut frame = vec![6, 0x33];
    frame.extend(curve.iter().map(|b| *b as u8 + 4));
    assert_eq!(r.fake.commands(), [frame, vec![6, 0x2e, 4]]);
    std::fs::write(r.dir.path().join(".eq_mode"), "sonar\n").unwrap();
    assert!(r.engine.reconcile_eq());
    assert_eq!(r.fake.commands(), [[6, 0x2e, 0]]);
    std::fs::write(r.dir.path().join("filter_chain_safe_mode.json"), "{}").unwrap();
    assert!(r.engine.reconcile_eq(), "safe mode is custom");

    r.engine.update_eq_band_file(9, 30);
    r.engine.update_eq_band_file(10, 30);
    r.engine.update_eq_band_file(-1, 30);
    let file = std::fs::read_to_string(r.dir.path().join("eq_bands.json")).unwrap();
    assert_eq!(file, "[15, 16, 17, 18, 19, 20, 21, 22, 23, 30]");
    std::fs::remove_file(r.dir.path().join("eq_bands.json")).unwrap();
    r.engine.update_eq_band_file(0, 1);
    let file = std::fs::read_to_string(r.dir.path().join("eq_bands.json")).unwrap();
    assert_eq!(file, "[1, 20, 20, 20, 20, 20, 20, 20, 20, 20]");
}

#[test]
fn ten_band_presets_go_out_as_feature_reports() {
    let p = profile(
        "  settings:\n    a:\n      mic: {type: select, default: 0, ten_band_eq: {presets: microphone, command: 0x1d, size: 100}}\n",
    );
    let r = rig(&p, Arc::default());
    r.engine.set_setting("mic", 9).unwrap();
    let sent = r.fake.sent.lock().unwrap().clone();
    assert_eq!((sent[0].0, sent[0].1.len(), &sent[0].1[..7]), (Kind::Feature, 100, &b"\x01\x1d\x09WKTK"[..]));
    drop(sent);
    r.fake.commands();
    r.engine.set_setting("mic", 8).unwrap();
    assert!(r.fake.commands().is_empty());
}

#[test]
fn probing_reports_every_frame() {
    let p = profile(
        "  probe_queries:\n    - {name: a, frame: [0xb0], fields: {x: 1}}\n    \
         - {frame: [1, 0x20], reply: feature, size: 4}\n",
    );
    let r = rig(&p, Arc::<Fake>::default().answering(answers(0xb0, &[0xb0, 7])));
    *r.fake.feature_reply.lock().unwrap() = Some(vec![1, 2]);
    let out = Value::Dict(r.engine.probe_device(1.0));
    assert_eq!(
        out.dumps(),
        r#"{"ok": true, "device": "X", "product_id": "22a1", "replies": [{"name": "a", "sent": "b0", "fields": {"x": 1}, "frames": ["b0 07"]}, {"name": "0x20", "sent": "01 20", "fields": {}, "feature": "01 02", "frames": []}]}"#
    );
    assert!(!r.engine.poll_paused());
    let none = rig(&profile(""), Arc::default());
    assert_eq!(Value::Dict(none.engine.probe_device(1.0)).dumps(), r#"{"ok": false, "error": "no_probe_queries"}"#);
}

#[test]
fn reading_the_eq_of_a_parametric_headset() {
    let p = named("nova_5.yaml");
    let fake = Arc::<Fake>::default().answering(|f| match f {
        [0x20, ..] => vec![[vec![0x20], [0x1f, 0, 1, 20, 0x82, 5].repeat(10)].concat()],
        _ => vec![],
    });
    let r = rig(&p, fake.clone());
    let out = Value::Dict(r.engine.read_hardware_eq());
    assert_eq!(out.get("ok"), &Value::Bool(true));
    let first = &out.get("bands").as_list().unwrap()[0];
    assert_eq!(first.dumps(), r#"{"frequency": 31, "gain_db": 0.0, "q": 1.41, "filter_type": 1}"#);
    assert_eq!(out.get("name_error").as_str(), Some("timeout"));
    fake.unplugged.store(true, Ordering::SeqCst);
    let out = r.engine.read_hardware_eq();
    assert_eq!(out["error"].as_str(), Some("usb_write_error: hidraw device gone"));
    let none = rig(&profile(""), Arc::default());
    assert_eq!(none.engine.read_hardware_eq()["error"].as_str(), Some("unsupported"));
}

#[test]
fn reading_the_eq_of_an_elite() {
    let p = profile("  hardware_eq: {format: elite_parametric, feature_readback: 0x1a, feature_report_size: 200}\n");
    let r = rig(&p, Arc::default());
    assert_eq!(r.engine.read_hardware_eq()["bands_error"].as_str(), Some("no_reply"));
    let mut reply = b"\x01\x1a\x04ALIAS\0Name".to_vec();
    reply.resize(300, 0);
    *r.fake.feature_reply.lock().unwrap() = Some(reply);
    let out = Value::Dict(r.engine.read_hardware_eq());
    assert_eq!((out.get("name").as_str(), out.get("preset_type").as_i64()), (Some("Name"), Some(4)));
    assert_eq!(out.get("bands_raw").as_str().unwrap().len(), 200 * 3 - 1);
    *r.fake.feature_reply.lock().unwrap() = Some(vec![]);
    let out = r.engine.read_hardware_eq();
    assert_eq!(out["bands_error"].as_str(), Some("decode_error: no 0x1A echo at offset 0 or 1"));
    assert_eq!(r.fake.commands(), [[1, 0x1a]; 3]);
}
