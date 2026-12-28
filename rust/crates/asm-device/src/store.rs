use crate::{atomic_write, lock};
use asm_base::{Dict, Value, pyfmt};
use asm_profile::Setting;
use std::collections::HashSet;
use std::io;
use std::path::{Path, PathBuf};
use std::sync::Mutex;

/// Where the interface of the ChatMix dial is remembered; -1: unknown.
pub(crate) const DIAL_INTERFACE: &str = "dial_interface";

/// One headset's settings: the profile defaults overlaid with
/// `<settings dir>/<vid>_<pid>.yaml`.
pub struct Store {
    path: PathBuf,
    data: Mutex<Data>,
    /// One writer at a time.
    writing: Mutex<()>,
}

#[derive(Default)]
struct Data {
    values: Dict,
    /// Settings that came from the file or were set here, not defaults.
    chosen: HashSet<String>,
}

impl Store {
    pub fn open(dir: &Path, vid: i64, pid: i64, settings: &[Setting]) -> Store {
        let path = dir.join(format!("{vid:04x}_{pid:04x}.yaml"));
        let mut data = Data::default();
        data.values.insert(DIAL_INTERFACE.into(), Value::Int(-1));
        for s in settings {
            let default = pyfmt::int_of(&s.default).map_or_else(|| s.default.clone(), Value::Int);
            data.values.insert(s.name.clone(), default);
        }
        for (k, v) in read(&path) {
            let Some(value) = data.values.get_mut(&k) else { continue };
            match pyfmt::int_of(&v) {
                Some(n) => {
                    *value = Value::Int(n);
                    data.chosen.insert(k);
                }
                None => log::warn!(
                    "{}: {k}={} is not a valid integer; skipping this key",
                    path.display(),
                    pyfmt::repr(&v)
                ),
            }
        }
        Store { path, data: Mutex::new(data), writing: Mutex::new(()) }
    }

    /// The current value: saved, adopted or default.
    pub fn get(&self, name: &str) -> Option<i64> {
        lock(&self.data).values.get(name).and_then(Value::as_i64)
    }

    /// Whether the user chose this value, rather than the profile.
    pub fn chosen(&self, name: &str) -> bool {
        lock(&self.data).chosen.contains(name)
    }

    /// Takes over a value read from the headset, in memory only.
    pub fn adopt(&self, name: &str, value: i64) {
        lock(&self.data).values.insert(name.into(), value.into());
    }

    /// Stores a value the user chose and writes the file.
    pub fn set(&self, name: &str, value: i64) -> io::Result<()> {
        let _writing = lock(&self.writing);
        let all = {
            let mut data = lock(&self.data);
            data.values.insert(name.into(), value.into());
            data.chosen.insert(name.into());
            data.values.clone()
        };
        atomic_write(&self.path, asm_yaml::dump(&Value::Dict(all)).as_bytes())
    }

    /// Every value: the dial interface, then the profile's settings in order.
    pub fn ordered(&self) -> Dict {
        lock(&self.data).values.clone()
    }
}

/// The file's values; a file that cannot be parsed is set aside.
fn read(path: &Path) -> Dict {
    let Ok(raw) = std::fs::read(path) else { return Dict::new() };
    let why = match asm_yaml::load(&String::from_utf8_lossy(&raw)) {
        Ok(Value::Dict(d)) => return d,
        Ok(_) => "not a mapping".to_string(),
        Err(e) => e.to_string(),
    };
    log::warn!("{} is unreadable; backing up and using defaults: {why}", path.display());
    let mut broken = path.as_os_str().to_owned();
    broken.push(".broken");
    if let Err(e) = std::fs::rename(path, broken) {
        log::warn!("{} could not be backed up: {e}", path.display());
    }
    Dict::new()
}
