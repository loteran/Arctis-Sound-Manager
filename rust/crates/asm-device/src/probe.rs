use crate::engine::{Engine, FEATURE_DELAY};
use crate::{hexed, lock};
use asm_base::{Dict, Value, dict};
use asm_hweq::{Band, GainEncoding};
use std::sync::Mutex;
use std::sync::atomic::{AtomicBool, Ordering};

/// How long a reply to an EQ query is waited for.
const REPLY_WAIT: f64 = 2.0;

/// What diagnostics want of the incoming reports.
#[derive(Default)]
pub(crate) struct Hooks {
    /// The reports since recording started, while it is on.
    tap: Mutex<Option<Vec<Vec<u8>>>>,
    waiting: Mutex<Vec<Waiter>>,
    paused: AtomicBool,
}

/// Someone waiting for a report starting with `opcode`.
struct Waiter {
    id: u64,
    opcode: u8,
    reply: Option<Vec<u8>>,
}

impl Hooks {
    pub(crate) fn feed(&self, frame: &[u8]) {
        if let Some(tap) = &mut *lock(&self.tap) {
            tap.push(frame.to_vec());
        }
        for w in &mut *lock(&self.waiting) {
            if w.reply.is_none() && frame.first() == Some(&w.opcode) {
                w.reply = Some(frame.to_vec());
            }
        }
    }
}

/// Resumes the status poll, also when the probe panics.
struct Paused<'a>(&'a AtomicBool);

impl Drop for Paused<'_> {
    fn drop(&mut self) {
        self.0.store(false, Ordering::Relaxed);
    }
}

fn failure(why: &str) -> Dict {
    dict! {"ok" => false, "error" => why}
}

fn bands_json(bands: &[Band]) -> Value {
    let band = |b: &Band| {
        dict! {"frequency" => b.frequency, "gain_db" => b.gain_db, "q" => b.q, "filter_type" => b.filter_type}
    };
    Value::List(bands.iter().map(|b| band(b).into()).collect())
}

impl Engine {
    /// A probe is running: its replies must not mix with the status poll's.
    pub fn poll_paused(&self) -> bool {
        self.hooks.paused.load(Ordering::Relaxed)
    }

    /// Sends `frame` and returns the first report starting with `opcode`.
    fn query(&self, frame: &[i64], opcode: u8) -> Result<Option<Vec<u8>>, String> {
        static NEXT: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
        let id = NEXT.fetch_add(1, Ordering::Relaxed);
        // Waiting before sending: the reply may be there when send returns.
        lock(&self.hooks.waiting).push(Waiter { id, opcode, reply: None });
        let came = || lock(&self.hooks.waiting).iter().any(|w| w.id == id && w.reply.is_some());
        let sent = self.send(frame);
        if sent.is_ok() {
            self.wait_until(REPLY_WAIT, came);
        }
        let mut waiting = lock(&self.hooks.waiting);
        let reply = waiting.iter().position(|w| w.id == id).and_then(|i| waiting.swap_remove(i).reply);
        sent.map(|()| reply).map_err(|e| e.to_string())
    }

    /// Runs the profile's read-only queries and returns every report that
    /// came within `window` seconds of each.
    pub fn probe_device(&self, window: f64) -> Dict {
        if self.profile.probe_queries.is_empty() {
            return failure("no_probe_queries");
        }
        self.hooks.paused.store(true, Ordering::Relaxed);
        let _paused = Paused(&self.hooks.paused);
        // A poll already sent finishes answering, and must not claim a reply.
        self.clock.sleep(window);
        self.forget_untagged();
        let mut replies = Vec::new();
        let gain_encoding = self.profile.hardware_eq.get("gain_encoding").filter(|v| v.truthy());
        for q in &self.profile.probe_queries {
            let sent: Vec<u8> = q.frame.iter().map(|b| *b as u8).collect();
            let mut entry = dict! {"name" => q.name.as_str(), "sent" => hexed(&sent), "fields" => q.fields.clone()};
            if let Some(encoding) = gain_encoding {
                entry.insert("gain_encoding".into(), encoding.clone());
            }
            *lock(&self.hooks.tap) = Some(Vec::new());
            if self.send(&q.frame).is_err() {
                entry.insert("error".into(), "usb_write_error".into());
            }
            self.clock.sleep(window);
            let frames = lock(&self.hooks.tap).take().unwrap_or_default();
            if q.feature {
                let reply = self.get_feature(q.report_id, q.size).ok().map(|r| hexed(&r));
                entry.insert("feature".into(), reply.into());
            }
            let frames: Vec<String> = frames.iter().map(|f| hexed(f)).collect();
            entry.insert("frames".into(), frames.into());
            replies.push(Value::Dict(entry));
        }
        dict! {
            "ok" => true,
            "device" => self.profile.name.as_str(),
            "product_id" => format!("{:04x}", self.product_id),
            "replies" => Value::List(replies),
        }
    }

    /// The curve the headset holds and its name.
    pub fn read_hardware_eq(&self) -> Dict {
        let eq = &self.profile.hardware_eq;
        if let Some(query) = eq.get("feature_readback").and_then(Value::as_i64) {
            return self.read_hardware_eq_feature(query);
        }
        let format = eq.get("format").and_then(Value::as_str);
        let (Some("parametric"), Some(rb @ Value::Dict(_))) = (format, eq.get("readback")) else {
            return failure("unsupported");
        };
        let int = |k: &str| rb.get(k).as_i64();
        let connection = int("connection_type").unwrap_or(0);
        let start = int("band_start").map_or(2, |n| usize::try_from(n).unwrap_or(usize::MAX));
        let encoding = [rb.get("gain_encoding"), eq.get("gain_encoding").unwrap_or(&Value::Null)];
        let encoding = encoding.iter().find_map(|v| v.as_str().filter(|s| !s.is_empty())).unwrap_or("");
        let ask = |query: Option<i64>| {
            let query = query.unwrap_or(0);
            self.query(&[query, connection], query as u8).map_err(|e| format!("usb_write_error: {e}"))
        };

        let mut out = dict! {"ok" => true, "connection_type" => connection};
        let reply = match ask(int("band_query")) {
            Ok(reply) => reply,
            Err(e) => return failure(&e),
        };
        let bands = match &reply {
            None => Err("timeout".to_string()),
            Some(r) => {
                out.insert("bands_raw".into(), hexed(r).into());
                GainEncoding::parse(encoding)
                    .and_then(|g| asm_hweq::decode_preset_data(r, start, g))
                    .map_err(|e| format!("decode_error: {e}"))
            }
        };
        put(&mut out, "bands", bands.map(|b| bands_json(&b)));

        let name = match ask(int("name_query")) {
            Err(e) => Err(e),
            Ok(None) => Err("timeout".into()),
            Ok(Some(r)) => {
                out.insert("name_raw".into(), hexed(&r).into());
                asm_hweq::decode_preset_name(&r).map_err(|e| format!("decode_error: {e}"))
            }
        };
        let preset_type = name.as_ref().ok().map(|(_, kind)| *kind);
        put(&mut out, "name", name.map(|(name, _)| name.into()));
        if let Some(kind) = preset_type {
            out.insert("preset_type".into(), kind.into());
        }
        out
    }

    fn read_hardware_eq_feature(&self, query: i64) -> Dict {
        let id = self.eq_int("report_id", 0x01);
        if self.send(&[id, query]).is_err() {
            return failure("usb_write_error");
        }
        self.clock.sleep(FEATURE_DELAY);
        let mut out = dict! {"ok" => true};
        let size = usize::try_from(self.eq_int("feature_report_size", 0)).unwrap_or(0);
        let Ok(reply) = self.get_feature(id as u8, size) else {
            put(&mut out, "bands", Err("no_reply".into()));
            return out;
        };
        out.insert("bands_raw".into(), hexed(&reply[..reply.len().min(200)]).into());
        match asm_hweq::decode_elite_settings(&reply) {
            Err(e) => put(&mut out, "bands", Err(format!("decode_error: {e}"))),
            Ok((slot, name, bands)) => {
                out.insert("name".into(), name.into());
                out.insert("preset_type".into(), slot.into());
                out.insert("bands".into(), bands_json(&bands));
            }
        }
        out
    }
}

/// `key`, or null and `key`_error.
fn put(out: &mut Dict, key: &str, v: Result<Value, String>) {
    match v {
        Ok(v) => {
            out.insert(key.into(), v);
        }
        Err(e) => {
            out.insert(key.into(), Value::Null);
            out.insert(format!("{key}_error"), e.into());
        }
    }
}
