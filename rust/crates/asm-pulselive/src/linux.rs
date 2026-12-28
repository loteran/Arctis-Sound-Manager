//! `pactl --format=json` answered in-process.
//!
//! [`PulseRunner`] wraps a [`Runner`]: the read-only queries
//! `pactl --format=json list <kind>` and `… info` are served over one kept
//! PulseAudio connection, with pactl's JSON; so are moves of a stream by index,
//! which are checked and repeated because the server loses some of them while
//! reporting success. Every other command, and any query the connection cannot
//! answer, goes to the wrapped runner. The JSON has the fields ASM reads, not
//! ports, formats or latencies.

use asm_base::{Cmd, Dict, Output, RunError, Runner, Value, dict};
use libpulse_binding as pulse;
use pulse::callbacks::ListResult;
use pulse::channelmap::Map;
use pulse::context::introspect::{SinkInfo, SourceInfo};
use pulse::context::{Context, FlagSet, State};
use pulse::def::{SinkState, SourceState};
use pulse::mainloop::standard::Mainloop;
use pulse::proplist::{Proplist, properties::APPLICATION_NAME};
use pulse::sample::Spec;
use pulse::time::MicroSeconds;
use pulse::volume::ChannelVolumes;
use std::cell::RefCell;
use std::rc::Rc;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

const TIMEOUT: Duration = Duration::from_secs(3);
/// How long a move may take to show before it counts as lost, and how often
/// it is sent.
const MOVE_SHOWS: Duration = Duration::from_millis(150);
const MOVE_TRIES: u32 = 3;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Kind {
    Sinks,
    Sources,
    SinkInputs,
    SourceOutputs,
    Cards,
    Clients,
    Info,
}

impl Kind {
    fn of(argv: &[String]) -> Option<Kind> {
        let argv: Vec<&str> = argv.iter().map(String::as_str).collect();
        Some(match argv[..] {
            ["pactl", "--format=json", "info"] => Kind::Info,
            ["pactl", "--format=json", "list", kind] => match kind {
                "sinks" => Kind::Sinks,
                "sources" => Kind::Sources,
                "sink-inputs" => Kind::SinkInputs,
                "source-outputs" => Kind::SourceOutputs,
                "cards" => Kind::Cards,
                "clients" => Kind::Clients,
                _ => return None,
            },
            _ => return None,
        })
    }
}

/// A stream sent to a device, both by index.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct Move {
    playback: bool,
    stream: u32,
    device: u32,
}

impl Move {
    fn of(argv: &[String]) -> Option<Move> {
        let argv: Vec<&str> = argv.iter().map(String::as_str).collect();
        let ["pactl", verb, stream, device] = argv[..] else { return None };
        let playback = match verb {
            "move-sink-input" => true,
            "move-source-output" => false,
            _ => return None,
        };
        Some(Move { playback, stream: stream.parse().ok()?, device: device.parse().ok()? })
    }
}

pub struct PulseRunner {
    inner: Arc<dyn Runner>,
    conn: Mutex<Option<Conn>>,
}

impl PulseRunner {
    pub fn new(inner: Arc<dyn Runner>) -> Self {
        PulseRunner { inner, conn: Mutex::new(None) }
    }

    /// The answer to a query; None when the server cannot be asked.
    pub fn query(&self, kind: Kind) -> Option<Value> {
        self.with_conn(|c| c.query(kind))
    }

    fn with_conn<T>(&self, f: impl Fn(&mut Conn) -> Option<T>) -> Option<T> {
        let mut slot = self.conn.lock().unwrap_or_else(|e| e.into_inner());
        // A kept connection may have died since: one retry on a fresh one.
        for _ in 0..2 {
            let fresh = slot.is_none();
            let mut conn = match slot.take() {
                Some(c) => c,
                None => Conn::open()?,
            };
            if let Some(v) = f(&mut conn) {
                *slot = Some(conn);
                return Some(v);
            }
            if fresh {
                break;
            }
        }
        None
    }

    /// Whether the server took the move; None when it cannot be asked.
    fn move_stream(&self, m: Move) -> Option<bool> {
        for attempt in 1..=MOVE_TRIES {
            if !self.with_conn(|c| c.send_move(m))? {
                return Some(false);
            }
            let deadline = Instant::now() + MOVE_SHOWS;
            loop {
                match self.with_conn(|c| c.device_of(m))? {
                    // Gone meanwhile: nothing left to move.
                    None => return Some(true),
                    Some(d) if d == m.device => return Some(true),
                    Some(_) => {}
                }
                if Instant::now() >= deadline {
                    break;
                }
                // Not under the lock: other queries go on meanwhile.
                std::thread::sleep(Duration::from_millis(5));
            }
            log::debug!("stream {} did not reach device {} (attempt {attempt})", m.stream, m.device);
        }
        Some(true)
    }
}

impl Runner for PulseRunner {
    fn run(&self, cmd: &Cmd) -> Result<Output, RunError> {
        if let Some(v) = Kind::of(&cmd.argv).and_then(|k| self.query(k)) {
            return Ok(Output { code: 0, stdout: v.dumps().into_bytes(), stderr: Vec::new() });
        }
        if let Some(ok) = Move::of(&cmd.argv).and_then(|m| self.move_stream(m)) {
            let stderr = if ok { Vec::new() } else { b"Failure: No such entity\n".to_vec() };
            return Ok(Output { code: !ok as i32, stdout: Vec::new(), stderr });
        }
        self.inner.run(cmd)
    }
    fn look_path(&self, name: &str) -> bool {
        self.inner.look_path(name)
    }
}

struct Conn {
    // Before the loop it runs on: dropped first.
    ctx: Context,
    main: Mainloop,
}

// SAFETY: the Rc's inside both fields are shared only between those two
// fields, which move together, and PulseRunner's mutex lets one thread at a
// time near them. Query results are dropped before the lock is.
unsafe impl Send for Conn {}

impl Drop for Conn {
    fn drop(&mut self) {
        self.ctx.disconnect();
    }
}

impl Conn {
    fn open() -> Option<Conn> {
        asm_base::activity::note(asm_base::activity::Kind::PulseOpen, "pactl");
        let mut props = Proplist::new()?;
        props.set_str(APPLICATION_NAME, "Arctis Sound Manager").ok()?;
        let main = Mainloop::new()?;
        let mut ctx = Context::new_with_proplist(&main, "Arctis Sound Manager", &props)?;
        // Never start a PulseAudio daemon next to PipeWire.
        ctx.connect(None, FlagSet::NOAUTOSPAWN, None).ok()?;
        let mut c = Conn { ctx, main };
        c.until(|c| c.ctx.get_state() == State::Ready).then_some(c)
    }

    fn until(&mut self, done: impl Fn(&Conn) -> bool) -> bool {
        let deadline = Instant::now() + TIMEOUT;
        loop {
            if done(self) {
                return true;
            }
            if matches!(self.ctx.get_state(), State::Failed | State::Terminated) {
                return false;
            }
            let left = deadline.saturating_duration_since(Instant::now());
            if left.is_zero() {
                return false;
            }
            if self.main.prepare(Some(MicroSeconds(left.as_micros() as u64))).is_err()
                || self.main.poll().is_err()
                || self.main.dispatch().is_err()
            {
                return false;
            }
        }
    }

    /// Whether the server took it.
    fn send_move(&mut self, m: Move) -> Option<bool> {
        let done: Rc<RefCell<Option<bool>>> = Rc::default();
        let d = done.clone();
        let cb: Box<dyn FnMut(bool)> = Box::new(move |ok| *d.borrow_mut() = Some(ok));
        let mut i = self.ctx.introspect();
        if m.playback {
            drop(i.move_sink_input_by_index(m.stream, m.device, Some(cb)));
        } else {
            drop(i.move_source_output_by_index(m.stream, m.device, Some(cb)));
        }
        let d = done.clone();
        self.until(move |_| d.borrow().is_some());
        done.take()
    }

    /// The device the stream is on; `Some(None)` when there is no such stream.
    fn device_of(&mut self, m: Move) -> Option<Option<u32>> {
        let kind = if m.playback { Kind::SinkInputs } else { Kind::SourceOutputs };
        let Value::List(streams) = self.query(kind)? else { return None };
        let s = streams.iter().find(|s| s.get("index").as_i64() == Some(m.stream as i64));
        Some(s.and_then(|s| s.get(if m.playback { "sink" } else { "source" }).as_i64()).map(|d| d as u32))
    }

    fn query(&mut self, kind: Kind) -> Option<Value> {
        let out: Rc<RefCell<Answer>> = Rc::default();
        let i = self.ctx.introspect();
        let o = out.clone();
        // Dropping an operation does not cancel it, so none is kept.
        match kind {
            Kind::Sinks => drop(i.get_sink_info_list(move |r| o.borrow_mut().take(r, sink))),
            Kind::Sources => drop(i.get_source_info_list(move |r| o.borrow_mut().take(r, source))),
            Kind::SinkInputs => drop(i.get_sink_input_info_list(move |r| {
                o.borrow_mut().take(r, |s| {
                    stream(&Stream {
                        index: s.index, driver: s.driver.as_deref(), owner: s.owner_module,
                        client: s.client, device: ("sink", s.sink), spec: &s.sample_spec,
                        map: &s.channel_map, corked: s.corked, mute: s.mute, volume: &s.volume,
                        props: &s.proplist,
                    })
                })
            })),
            Kind::SourceOutputs => drop(i.get_source_output_info_list(move |r| {
                o.borrow_mut().take(r, |s| {
                    stream(&Stream {
                        index: s.index, driver: s.driver.as_deref(), owner: s.owner_module,
                        client: s.client, device: ("source", s.source), spec: &s.sample_spec,
                        map: &s.channel_map, corked: s.corked, mute: s.mute, volume: &s.volume,
                        props: &s.proplist,
                    })
                })
            })),
            Kind::Cards => drop(i.get_card_info_list(move |r| {
                o.borrow_mut().take(r, |c| {
                    let profiles: Dict = c
                        .profiles
                        .iter()
                        .map(|p| {
                            let d = dict! {
                                "description" => text(p.description.as_deref()), "sinks" => p.n_sinks,
                                "sources" => p.n_sources, "priority" => p.priority, "available" => p.available,
                            };
                            (p.name.as_deref().unwrap_or_default().to_string(), Value::Dict(d))
                        })
                        .collect();
                    let active = c.active_profile.as_ref().and_then(|p| p.name.as_deref());
                    dict! {
                        "index" => c.index, "name" => text(c.name.as_deref()),
                        "driver" => text(c.driver.as_deref()), "owner_module" => c.owner_module,
                        "properties" => plist(&c.proplist), "profiles" => profiles, "active_profile" => text(active),
                    }
                })
            })),
            Kind::Clients => drop(i.get_client_info_list(move |r| {
                o.borrow_mut().take(r, |c| {
                    dict! {
                        "index" => c.index, "driver" => text(c.driver.as_deref()),
                        "owner_module" => c.owner_module.map(|m| m.to_string()), "properties" => plist(&c.proplist),
                    }
                })
            })),
            Kind::Info => drop(i.get_server_info(move |s| {
                let mut a = o.borrow_mut();
                a.items.push(Value::Dict(dict! {
                    "user_name" => text(s.user_name.as_deref()), "host_name" => text(s.host_name.as_deref()),
                    "server_name" => text(s.server_name.as_deref()),
                    "server_version" => text(s.server_version.as_deref()),
                    "default_sample_specification" => spec(&s.sample_spec),
                    "default_channel_map" => channels(&s.channel_map).join(","),
                    "default_sink_name" => text(s.default_sink_name.as_deref()),
                    "default_source_name" => text(s.default_source_name.as_deref()),
                }));
                a.done = Some(true);
            })),
        }
        let finished = out.clone();
        if !self.until(move |_| finished.borrow().done.is_some()) {
            return None;
        }
        let mut a = std::mem::take(&mut *out.borrow_mut());
        if a.done != Some(true) {
            return None;
        }
        if kind == Kind::Info { a.items.pop() } else { Some(Value::List(a.items)) }
    }
}

#[derive(Default)]
struct Answer {
    items: Vec<Value>,
    done: Option<bool>,
}

impl Answer {
    fn take<T>(&mut self, r: ListResult<&T>, f: impl Fn(&T) -> Dict) {
        match r {
            ListResult::Item(i) => self.items.push(Value::Dict(f(i))),
            ListResult::End => self.done = Some(true),
            ListResult::Error => self.done = Some(false),
        }
    }
}

/// pactl prints a missing string as `(null)`.
fn text(s: Option<&str>) -> &str {
    s.unwrap_or("(null)")
}

fn spec(s: &Spec) -> String {
    let format = s.format.to_string().unwrap_or_default();
    format!("{format} {}ch {}Hz", s.channels, s.rate)
}

fn channels(m: &Map) -> Vec<String> {
    m.get().iter().map(|p| pulse::channelmap::Position::to_string(*p).unwrap_or_default().into_owned()).collect()
}

fn volume(v: &ChannelVolumes, map: &Map) -> Dict {
    channels(map)
        .into_iter()
        .zip(v.get())
        .map(|(c, v)| {
            let pct = (v.0 as u64 * 100 + 0x8000) / 0x10000;
            let db = if v.0 == 0 {
                "-inf dB".to_string()
            } else {
                format!("{:.2} dB", 60.0 * (v.0 as f64 / 65536.0).log10())
            };
            (c, Value::Dict(dict! {"value" => v.0, "value_percent" => format!("{pct}%"), "db" => db}))
        })
        .collect()
}

fn plist(p: &Proplist) -> Dict {
    p.iter()
        .map(|k| {
            // pactl shows a value that is not text as a byte count or hex.
            let v = p.get_str(&k).map_or(Value::from("(binary)"), Value::from);
            (k, v)
        })
        .collect()
}

fn sink(s: &SinkInfo) -> Dict {
    let state = match s.state {
        SinkState::Running => "RUNNING",
        SinkState::Idle => "IDLE",
        SinkState::Suspended => "SUSPENDED",
        _ => "UNKNOWN",
    };
    dict! {
        "index" => s.index, "state" => state, "name" => text(s.name.as_deref()),
        "description" => text(s.description.as_deref()), "driver" => text(s.driver.as_deref()),
        "sample_specification" => spec(&s.sample_spec), "channel_map" => channels(&s.channel_map).join(","),
        "owner_module" => s.owner_module.unwrap_or(u32::MAX), "mute" => s.mute,
        "volume" => volume(&s.volume, &s.channel_map), "monitor_source" => text(s.monitor_source_name.as_deref()),
        "properties" => plist(&s.proplist),
    }
}

fn source(s: &SourceInfo) -> Dict {
    let state = match s.state {
        SourceState::Running => "RUNNING",
        SourceState::Idle => "IDLE",
        SourceState::Suspended => "SUSPENDED",
        _ => "UNKNOWN",
    };
    dict! {
        "index" => s.index, "state" => state, "name" => text(s.name.as_deref()),
        "description" => text(s.description.as_deref()), "driver" => text(s.driver.as_deref()),
        "sample_specification" => spec(&s.sample_spec), "channel_map" => channels(&s.channel_map).join(","),
        "owner_module" => s.owner_module.unwrap_or(u32::MAX), "mute" => s.mute,
        "volume" => volume(&s.volume, &s.channel_map),
        "monitor_source" => s.monitor_of_sink_name.as_deref().unwrap_or(""),
        "properties" => plist(&s.proplist),
    }
}

struct Stream<'a> {
    index: u32,
    driver: Option<&'a str>,
    owner: Option<u32>,
    client: Option<u32>,
    device: (&'static str, u32),
    spec: &'a Spec,
    map: &'a Map,
    corked: bool,
    mute: bool,
    volume: &'a ChannelVolumes,
    props: &'a Proplist,
}

fn stream(s: &Stream) -> Dict {
    dict! {
        "index" => s.index, "driver" => text(s.driver), "owner_module" => s.owner.map(|m| m.to_string()),
        "client" => s.client.map(|c| c.to_string()), s.device.0 => s.device.1,
        "sample_specification" => spec(s.spec), "channel_map" => channels(s.map).join(","),
        "corked" => s.corked, "mute" => s.mute, "volume" => volume(s.volume, s.map),
        "properties" => plist(s.props),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    struct Fake;
    impl Runner for Fake {
        fn run(&self, cmd: &Cmd) -> Result<Output, RunError> {
            Ok(Output { stdout: cmd.argv.join(" ").into_bytes(), ..Default::default() })
        }
    }

    #[test]
    fn only_json_queries_are_answered_here() {
        let v = |s: &str| s.split(' ').map(str::to_string).collect::<Vec<_>>();
        assert_eq!(Kind::of(&v("pactl --format=json list sinks")), Some(Kind::Sinks));
        assert_eq!(Kind::of(&v("pactl --format=json info")), Some(Kind::Info));
        for s in ["pactl list sinks", "pactl list sinks short", "pactl --format=json list modules", "pw-dump"] {
            assert_eq!(Kind::of(&v(s)), None, "{s}");
        }
        assert_eq!(
            Move::of(&v("pactl move-sink-input 7 9")),
            Some(Move { playback: true, stream: 7, device: 9 })
        );
        assert_eq!(Move::of(&v("pactl move-sink-input 7 Arctis_Game")), None);
        let r = PulseRunner::new(Arc::new(Fake));
        assert_eq!(r.run(&Cmd::new(&["pactl", "set-default-sink", "x"])).unwrap().out(), "pactl set-default-sink x");
    }

    #[test]
    fn volumes_like_pactl() {
        let mut map = Map::default();
        map.init_stereo();
        let mut v = ChannelVolumes::default();
        v.set(2, pulse::volume::Volume(64881));
        assert_eq!(
            Value::Dict(volume(&v, &map)).get("front-left").dumps(),
            r#"{"value": 64881, "value_percent": "99%", "db": "-0.26 dB"}"#
        );
    }
}
