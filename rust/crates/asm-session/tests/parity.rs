//! Replays the data recorded from the Python implementation.

use asm_base::{Value, dict};
use asm_session::*;
use std::path::Path;
use std::sync::{Arc, Mutex};

fn parity() -> Value {
    let p = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../../go/internal/session/testdata/parity.json");
    Value::loads(&std::fs::read_to_string(p).unwrap()).unwrap()
}
fn list<'a>(v: &'a Value, k: &str) -> &'a [Value] {
    v.get(k).as_list().unwrap_or(&[])
}

#[test]
fn channels() {
    // Python also took `true` for the id 1; PipeWire has no such ids.
    let bool_id = |o: &Value| {
        let p = o.get("info").get("props");
        [o.get("id"), p.get("link.input.node"), p.get("link.output.node")].iter().any(|v| v.as_bool().is_some())
    };
    let mut n = 0;
    for c in list(&parity(), "active_channels") {
        if list(c, "dump").iter().any(bool_id) {
            continue;
        }
        n += 1;
        let dump = list(c, "dump").iter().cloned().map(Arc::new).collect();
        let want: Vec<_> = list(c, "active").iter().map(|s| s.as_str().unwrap()).collect();
        assert_eq!(active_channels(&dump).into_iter().collect::<Vec<_>>(), want, "{}", c.dumps());
    }
    println!("{n} dumps");
    assert!(n > 200);
}

#[test]
fn idle_tracker() {
    for c in list(&parity(), "idle_tracker") {
        let mut t = match list(c, "args") {
            [after, min, max] => {
                IdleTracker::new(after.as_f64().unwrap(), min.as_f64().unwrap(), max.as_i64().unwrap() as usize)
            }
            _ => IdleTracker::default(),
        };
        for s in list(c, "seq") {
            let now = s.get("now").as_f64().unwrap();
            let got: Value = if s.get("op").as_str() == Some("wake") {
                t.wake(now).into()
            } else {
                match t.feed(now, s.get("active").truthy()) {
                    Transition::None => "none",
                    Transition::Cut => "cut",
                    Transition::Restore => "restore",
                }
                .into()
            };
            assert_eq!(&got, s.get("ret"));
            assert_eq!(if t.is_idle() { "idle" } else { "active" }, s.get("state").as_str().unwrap());
            assert_eq!(t.is_disarmed(), s.get("disarmed").truthy());
        }
    }
}

#[test]
fn now_playing_text() {
    for c in list(&parity(), "format_now_playing") {
        let md = c.get("md").as_dict().unwrap();
        assert_eq!(format_now_playing(md), c.get("text").as_str().unwrap(), "{}", c.dumps());
    }
}

#[derive(Clone, Default)]
struct FakeBus(Arc<Mutex<(Value, Vec<Value>)>>);

impl Caller for FakeBus {
    fn call(
        &self, bus: Bus, dest: &str, path: &str, iface: &str, member: &str, args: &[&str],
    ) -> Result<Option<Vec<Value>>, CallFailed> {
        let mut s = self.0.lock().unwrap();
        s.1.push(
            dict! {
                "bus" => if bus == Bus::System { "system" } else { "session" }, "dest" => dest, "path" => path,
                "iface" => iface, "member" => member,
                "body" => args.iter().map(|a| Value::from(*a)).collect::<Vec<_>>(),
            }
            .into(),
        );
        let w = &s.0;
        let one = |v: &Value| match v {
            Value::Null => Ok(None),
            Value::Str(s) if s == "raise" => Err(CallFailed("timeout".into())),
            v => Ok(Some(vec![v.clone()])),
        };
        match member {
            "ListNames" => one(w.get("names")),
            "GetActive" => one(w.get("screensaver")).map(|r| r.map(|l| l[0].as_list().unwrap().to_vec())),
            _ if !w.get("players").get(dest).is_null() => one(w.get("players").get(dest).get(args[1])),
            _ if args[1] == "Display" => one(w.get("display")),
            _ => one(w.get("hints").get(path).get(args[1])),
        }
    }
}

#[test]
fn desktop_session() {
    let mut n = 0;
    for s in list(&parity(), "desktop_session") {
        let bus = FakeBus::default();
        bus.0.lock().unwrap().0 = s.get("world").clone();
        let d = DesktopSession::new(bus.clone());
        for op in list(s, "ops") {
            let got: Value = match op.get("op").as_str().unwrap() {
                "world" => {
                    bus.0.lock().unwrap().0 = op.get("world").clone();
                    continue;
                }
                "now_playing" => d.now_playing().into(),
                _ => d.user_away().into(),
            };
            assert_eq!(&got, op.get("ret"));
            let calls = std::mem::take(&mut bus.0.lock().unwrap().1);
            assert_eq!(calls, list(op, "calls"));
            n += 1;
        }
    }
    assert!(n > 250);
}
