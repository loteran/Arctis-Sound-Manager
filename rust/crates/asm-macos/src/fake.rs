//! A Mac's audio for the tests.

use crate::coreaudio::{AudioDevice, AudioSystem, Ends, Listening, Process, Running, Side, Transport};
use std::collections::HashMap;
use std::io;
use std::sync::{Arc, Mutex};

#[derive(Default)]
pub struct State {
    pub devices: Vec<AudioDevice>,
    pub defaults: HashMap<Side, u32>,
    pub balance: HashMap<u32, f64>,
    pub layout: Vec<u32>,
    pub listening: Option<Listening>,
    pub refuse: bool,
    /// The streams running, and what they run.
    pub streams: Vec<(u32, Ends, Process)>,
    pub opened: u32,
    pub stalled: bool,
}

/// Its devices have both sides; the first is the default.
#[derive(Clone, Default)]
pub struct Mac(pub Arc<Mutex<State>>);

pub struct Playing(Mac, u32);

impl Running for Playing {
    fn active(&self) -> bool {
        !self.0.0.lock().unwrap().stalled
    }
}

impl Drop for Playing {
    fn drop(&mut self) {
        self.0.0.lock().unwrap().streams.retain(|s| s.0 != self.1);
    }
}

impl Mac {
    pub fn new(names: &[&str]) -> Mac {
        let mac = Mac::default();
        for name in names {
            mac.plug(name);
        }
        mac.0.lock().unwrap().defaults = HashMap::from([(Side::Output, 1), (Side::Input, 1)]);
        mac
    }

    pub fn plug(&self, name: &str) {
        let mut s = self.0.lock().unwrap();
        let id = s.devices.iter().map(|d| d.id).max().unwrap_or(0) + 1;
        s.devices.push(AudioDevice { id, name: name.into(), uid: format!("uid:{name}"), channels: 2 });
    }

    pub fn unplug(&self, name: &str) {
        self.0.lock().unwrap().devices.retain(|d| d.name != name);
    }

    pub fn default_name(&self, side: Side) -> String {
        let s = self.0.lock().unwrap();
        s.devices.iter().find(|d| d.id == s.defaults[&side]).map(|d| d.name.clone()).unwrap_or_default()
    }
}

impl AudioSystem for Mac {
    fn devices(&self, _: Side) -> io::Result<Vec<AudioDevice>> {
        Ok(self.0.lock().unwrap().devices.clone())
    }
    fn default_device(&self, side: Side) -> io::Result<u32> {
        Ok(self.0.lock().unwrap().defaults[&side])
    }
    fn set_default_device(&self, side: Side, id: u32) -> io::Result<()> {
        self.0.lock().unwrap().defaults.insert(side, id);
        Ok(())
    }
    fn transport(&self, id: u32) -> Transport {
        let s = self.0.lock().unwrap();
        match s.devices.iter().find(|d| d.id == id).map(|d| d.name.as_str()) {
            Some(n) if n.starts_with("MacBook") => Transport::BuiltIn,
            Some(n) if n.contains("virtual") || n.starts_with("BlackHole") => Transport::Virtual,
            _ => Transport::Other,
        }
    }
    fn balance(&self, id: u32) -> io::Result<Option<f64>> {
        let s = self.0.lock().unwrap();
        let named = s.devices.iter().any(|d| d.id == id && d.name.contains("Arctis"));
        Ok(named.then(|| s.balance.get(&id).copied().unwrap_or(0.5)))
    }
    fn set_balance(&self, id: u32, value: f64) -> io::Result<()> {
        self.0.lock().unwrap().balance.insert(id, value);
        Ok(())
    }
    fn channel_layout(&self, _: u32) -> io::Result<Vec<u32>> {
        Ok(self.0.lock().unwrap().layout.clone())
    }
    fn open(&self, ends: &Ends, process: Process) -> io::Result<Box<dyn Running>> {
        let mut s = self.0.lock().unwrap();
        if s.refuse {
            return Err(io::Error::other("refused"));
        }
        s.opened += 1;
        let id = s.opened;
        s.streams.push((id, ends.clone(), process));
        Ok(Box::new(Playing(self.clone(), id)))
    }
    fn may_listen(&self) -> Listening {
        self.0.lock().unwrap().listening.unwrap_or(Listening::Allowed)
    }
}
