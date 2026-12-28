//! Asks BlueZ to bring back a saved Bluetooth output.

use crate::{lock, task};
use asm_base::{Cmd, Runner};
use regex::Regex;
use std::collections::{HashMap, HashSet};
use std::sync::{Arc, LazyLock, Mutex};

const BACKOFF_FIRST: f64 = 15.0;
const BACKOFF_MAX: f64 = 300.0;
const INFO_TIMEOUT: f64 = 5.0;
const CONNECT_TIMEOUT: f64 = 20.0;
/// One that leaves this soon after we reconnected it was sent away.
const DELIBERATE_WINDOW: f64 = 600.0;

static BLUEZ_NODE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^bluez_output\.([0-9A-Fa-f]{2}(?:_[0-9A-Fa-f]{2}){5})\.").expect("a valid pattern")
});

/// The address in a Bluetooth output's node name.
fn mac_of(node: &str) -> Option<String> {
    Some(BLUEZ_NODE.captures(node)?[1].replace('_', ":").to_uppercase())
}

/// Whether `bluetoothctl info` says "`key`: yes".
fn says(info: &str, key: &str) -> bool {
    info.lines().any(|l| {
        l.trim_start().strip_prefix(key).and_then(|l| l.strip_prefix(':')).is_some_and(|v| v.trim_start().starts_with("yes"))
    })
}

#[derive(Default)]
struct Device {
    next_try: f64,
    /// How long the wait after the next try is.
    delay: Option<f64>,
    busy: bool,
    /// We reconnected it then, and it is not back in the graph yet.
    reconnected_at: Option<f64>,
    /// As above, and it is back.
    returned_at: Option<f64>,
    /// The user sent it away: left alone until it comes back on its own.
    dismissed: bool,
}

pub struct Reconnector {
    runner: Arc<dyn Runner>,
    devices: Mutex<HashMap<String, Device>>,
}

impl Reconnector {
    pub fn new(runner: Arc<dyn Runner>) -> Arc<Self> {
        Arc::new(Reconnector { runner, devices: Mutex::default() })
    }

    /// Looks after the saved outputs `nodes`; connecting runs on a thread.
    pub fn tick(self: &Arc<Self>, nodes: &HashSet<String>, exists: impl Fn(&str) -> bool, now: f64) {
        for node in nodes {
            let Some(mac) = mac_of(node) else { continue };
            let here = exists(node);
            let mut devices = lock(&self.devices);
            let d = devices.entry(mac.clone()).or_default();
            if here {
                if d.delay.is_some() || d.dismissed {
                    log::info!("bluetooth: {node} is back on the graph");
                }
                d.returned_at = d.reconnected_at.take().or(d.returned_at);
                (d.delay, d.next_try, d.dismissed) = (None, 0.0, false);
                continue;
            }
            if d.dismissed {
                continue;
            }
            if let Some(ago) = d.returned_at.take().map(|t| now - t).filter(|ago| *ago < DELIBERATE_WINDOW) {
                log::info!(
                    "bluetooth: {node} dropped out {ago:.0}s after being reconnected — taking that as \
                     deliberate, leaving it alone until it comes back on its own"
                );
                d.dismissed = true;
                continue;
            }
            if now < d.next_try || d.busy {
                continue;
            }
            let delay = d.delay.unwrap_or(BACKOFF_FIRST);
            d.busy = true;
            d.delay = Some((delay * 2.0).min(BACKOFF_MAX));
            d.next_try = now + delay;
            drop(devices);
            let (this, node) = (self.clone(), node.clone());
            task::spawn("bluetooth", move || {
                let connected = this.connect(&mac, &node, delay);
                let mut devices = lock(&this.devices);
                let d = devices.entry(mac).or_default();
                d.busy = false;
                if connected {
                    d.reconnected_at = Some(now);
                }
            });
        }
    }

    fn connect(&self, mac: &str, node: &str, delay: f64) -> bool {
        let btctl = |verb, timeout| self.runner.run(&Cmd::new(&["bluetoothctl", verb, mac]).timeout(timeout));
        let Ok(info) = btctl("info", INFO_TIMEOUT) else { return false };
        let info = info.out();
        if !says(&info, "Paired") || says(&info, "Connected") {
            return false;
        }
        log::info!(
            "bluetooth: {mac} is paired but not connected — asking BlueZ to reconnect (channel output {node})"
        );
        let r = match btctl("connect", CONNECT_TIMEOUT) {
            Ok(r) => r,
            Err(e) => {
                log::debug!("bluetooth: reconnect of {mac} failed: {e}");
                return false;
            }
        };
        let said = r.out() + &r.err();
        if said.contains("Connection successful") {
            log::info!("bluetooth: {mac} reconnected");
            return true;
        }
        let last = said.trim().lines().last().map(str::trim).filter(|l| !l.is_empty()).unwrap_or("no answer");
        log::info!("bluetooth: {mac} did not reconnect ({last}) — next try in {delay:.0}s");
        false
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use asm_base::{Output, RunError};
    use std::time::{Duration, Instant};

    const NODE: &str = "bluez_output.aa_bb_CC_00_11_22.1";

    struct Btctl {
        calls: Mutex<Vec<String>>,
        works: bool,
    }

    impl Runner for Btctl {
        fn run(&self, cmd: &Cmd) -> Result<Output, RunError> {
            lock(&self.calls).push(cmd.argv.join(" "));
            let out = match (cmd.argv[1].as_str(), self.works) {
                ("info", _) => "Device\n\tPaired: yes\n\tConnected: no\n",
                (_, true) => "Connection successful\n",
                _ => "Failed to connect: br-connection-page-timeout\n",
            };
            Ok(Output { stdout: out.into(), ..Output::default() })
        }
    }

    struct Rig(Arc<Btctl>, Arc<Reconnector>);

    impl Rig {
        fn new(works: bool) -> Rig {
            let b = Arc::new(Btctl { calls: Mutex::default(), works });
            Rig(b.clone(), Reconnector::new(b))
        }
        /// One tick, and whatever it started; how many connects there were.
        fn tick(&self, here: bool, now: f64) -> usize {
            self.1.tick(&HashSet::from([NODE.to_string(), "alsa_output.x".into()]), |_| here, now);
            let give_up = Instant::now() + Duration::from_secs(5);
            while lock(&self.1.devices).values().any(|d| d.busy) && Instant::now() < give_up {
                std::thread::sleep(Duration::from_millis(1));
            }
            lock(&self.0.calls).iter().filter(|c| *c == "bluetoothctl connect AA:BB:CC:00:11:22").count()
        }
    }

    #[test]
    fn tries_less_and_less_often() {
        let r = Rig::new(false);
        let at: Vec<i32> = (0..1000).filter(|t| {
            let before = lock(&r.0.calls).len();
            r.tick(false, f64::from(*t));
            lock(&r.0.calls).len() > before
        }).collect();
        assert_eq!(at, [0, 15, 45, 105, 225, 465, 765]);
    }

    #[test]
    fn one_sent_away_stays_away() {
        let r = Rig::new(true);
        assert_eq!(r.tick(false, 0.0), 1);
        r.tick(true, 5.0);
        r.tick(true, 10.0);
        assert_eq!(r.tick(false, 100.0), 1, "gone soon after our reconnect");
        assert_eq!(r.tick(false, 5000.0), 1);
        r.tick(true, 6000.0);
        assert_eq!(r.tick(false, 6005.0), 2, "it came back by itself in between");
    }

    #[test]
    fn reads_bluetoothctl() {
        assert_eq!(mac_of(NODE).as_deref(), Some("AA:BB:CC:00:11:22"));
        assert_eq!(mac_of("alsa_output.usb"), None);
        assert!(says("x\n\tPaired: yes\n", "Paired") && !says("\tPaired: no\n", "Paired"));
    }
}
