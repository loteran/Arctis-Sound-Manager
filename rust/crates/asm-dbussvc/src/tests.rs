//! The interfaces over a private connection, on a fake daemon.

use super::*;
use asm_base::dict;
use std::os::unix::net::UnixStream;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Mutex;
use std::sync::mpsc;
use tempfile::TempDir;
use zbus::blocking::connection::Builder;
use zbus::zvariant::{DynamicType, OwnedValue};

struct Fake {
    general: Settings,
    changed: Mutex<mpsc::Sender<(String, Value)>>,
    health: Mutex<String>,
    seen: AtomicUsize,
}

impl Daemon for Fake {
    fn watch_summary(&self) -> String {
        "{}".into()
    }
    fn general(&self) -> &Settings {
        &self.general
    }
    fn engine(&self) -> Option<Arc<Engine>> {
        None
    }
    fn connected(&self) -> Vec<Dict> {
        vec![dict! {"id" => "1038:1", "name" => "Arctis"}]
    }
    fn status_json(&self) -> String {
        "{}".into()
    }
    fn physical_nodes(&self) -> Option<[String; 3]> {
        Some(["out", "chat", "mic"].map(String::from))
    }
    fn restore_automatic_output(&self, device: &str) {
        self.setting_changed("auto", &device.into());
    }
    fn show_splash(&self) -> bool {
        false
    }
    fn list_options(&self, list: &str) -> Vec<Dict> {
        vec![dict! {"id" => list, "name" => "<x>"}]
    }
    fn geocode(&self, city: &str) -> Option<GeoResult> {
        (city == "Ankara").then(|| GeoResult { lat: 39.0, lon: 32.5, display_name: "Ankara".into() })
    }
    fn setting_changed(&self, name: &str, value: &Value) {
        let _ = self.changed.lock().unwrap().send((name.into(), value.clone()));
    }
    fn reload_configs(&self) {
        panic!("on purpose");
    }
    fn apply_channel_outputs(&self) {
        std::thread::sleep(Duration::from_secs(20));
    }
    fn recreate_loopbacks(&self) {}
    fn recreate_game_media(&self) {}
    fn recreate_single(&self, _: &str) {}
    fn reset_filter_chain_safe_mode(&self) {}
    fn apply_spatial_audio(&self) {}
    fn regenerate_hesuvi(&self) -> bool {
        false
    }
    fn chat_mix_json(&self) -> String {
        r#"{"chat": 60}"#.into()
    }
    fn health_seen(&self) {
        self.seen.fetch_add(1, Ordering::Relaxed);
    }
    fn health_json(&self) -> String {
        self.health.lock().unwrap().clone()
    }
    fn repair_audio(&self) -> String {
        "{}".into()
    }
}

struct Rig {
    client: Connection,
    service: Arc<Service>,
    daemon: Arc<Fake>,
    changed: mpsc::Receiver<(String, Value)>,
    _dir: TempDir,
}

impl Rig {
    fn new() -> Rig {
        let dir = tempfile::tempdir().unwrap();
        let (tx, changed) = mpsc::channel();
        let daemon = Arc::new(Fake {
            general: Settings::load_from(dir.path().join("general.yaml"), None),
            changed: Mutex::new(tx),
            health: Mutex::new("a".into()),
            seen: AtomicUsize::new(0),
        });
        let (ours, theirs) = UnixStream::pair().unwrap();
        let server = std::thread::spawn(|| {
            Builder::async_io_unix_stream(ours).server("0123456789abcdef0123456789abcdef").unwrap().p2p().build().unwrap()
        });
        let client =
            Builder::async_io_unix_stream(theirs).p2p().method_timeout(Duration::from_secs(5)).build().unwrap();
        let service = serve_on(server.join().unwrap(), daemon.clone());
        Rig { client, service, daemon, changed, _dir: dir }
    }

    fn call<A: zbus::export::serde::Serialize + DynamicType>(
        &self, object: &str, interface: &str, member: &str, args: &A,
    ) -> Result<Value, String> {
        let path = format!("/name/giacomofurlan/ArctisManager/Next/{object}");
        match self.client.call_method(None::<&str>, path.as_str(), Some(interface), member, args) {
            Ok(m) => {
                let body = m.body();
                let v: OwnedValue = match body.deserialize::<String>() {
                    Ok(s) => return Ok(s.into()),
                    Err(_) => body.deserialize::<bool>().unwrap().into(),
                };
                Ok(bool::try_from(v).unwrap().into())
            }
            Err(zbus::Error::MethodError(name, _, _)) => Err(name.as_str().rsplit('.').next().unwrap().into()),
            Err(e) => panic!("{member}: {e}"),
        }
    }
    fn own<A: zbus::export::serde::Serialize + DynamicType>(
        &self, object: &str, member: &str, args: &A,
    ) -> Result<Value, String> {
        self.call(object, &format!("{BUS_NAME}.{object}"), member, args)
    }
}

/// With GetChatMix, which came after the Go.
#[test]
fn introspection_is_what_the_go_daemon_shows() {
    let rig = Rig::new();
    for object in ["Status", "Settings", "Config"] {
        let xml = rig.call(object, "org.freedesktop.DBus.Introspectable", "Introspect", &()).unwrap();
        let file = format!("{}/tests/introspection/{object}.xml", env!("CARGO_MANIFEST_DIR"));
        let soft_eq = r#"<arg type="s" direction="out"></arg></method>"#;
        let soft_eq = ["GetSoftEqStatus", "ReloadSoftEq"].map(|m| format!("<method name=\"{m}\">{soft_eq}"));
        // Those of macOS alone.
        let xml = soft_eq.iter().fold(xml.as_str().unwrap().to_string(), |xml, m| xml.replace(m, ""));
        assert_eq!(xml, std::fs::read_to_string(file).unwrap().trim_end(), "{object}");
    }
    let m = rig.client.call_method(None::<&str>, "/name", Some("org.freedesktop.DBus.Introspectable"), "Introspect", &());
    let xml: String = m.unwrap().body().deserialize().unwrap();
    assert_eq!(xml, "<node>\n\t<node name=\"giacomofurlan\"/>\n</node>");
}

#[test]
fn calls_are_answered() {
    let rig = Rig::new();
    assert_eq!(rig.own("Status", "GetStatus", &()), Ok("{}".into()));
    assert_eq!(rig.own("Settings", "ShowSplash", &()), Ok(false.into()));
    assert_eq!(
        rig.own("Settings", "GetListOptions", &"connected_arctis_devices"),
        Ok(r#"[{"id":"1038:1","name":"Arctis"}]"#.into())
    );
    assert_eq!(rig.own("Settings", "GetListOptions", &"nonsense"), Ok("[]".into()));
    assert_eq!(rig.own("Settings", "ProbeDevice", &()), Ok(r#"{"ok": false, "error": "no_device"}"#.into()));
    assert_eq!(rig.own("Config", "RecreateLoopbackSingle", &"game"), Ok(true.into()));
    let all = rig.own("Settings", "GetSettings", &()).unwrap();
    let all = Value::loads(all.as_str().unwrap()).unwrap();
    assert_eq!(["physical_out", "physical_out_chat", "physical_in"].map(|k| all.get(k).as_str()), [Some("out"), Some("chat"), Some("mic")]);
    assert!(all.get("device").as_dict().unwrap().is_empty() && !all.get("dac").as_dict().unwrap().is_empty());

    let failed = |r: Result<Value, String>| r.unwrap_err();
    assert_eq!(failed(rig.own("Status", "GetStatus", &"extra")), "InvalidArgs");
    assert_eq!(failed(rig.own("Settings", "SetSetting", &"alone")), "InvalidArgs");
    assert_eq!(failed(rig.own("Status", "Nothing", &())), "UnknownMethod");
    assert_eq!(failed(rig.call("Status", "org.other", "GetStatus", &())), "UnknownInterface");
    assert_eq!(failed(rig.own("Nowhere", "GetStatus", &())), "UnknownInterface");
}

/// One call that takes long, and one that panics, keep nobody else waiting.
#[test]
fn a_slow_or_failing_call_is_its_own_problem() {
    let rig = Rig::new();
    let slow = rig.client.clone();
    std::thread::spawn(move || {
        let _ = slow.call_method(
            None::<&str>, "/name/giacomofurlan/ArctisManager/Next/Config",
            Some("name.giacomofurlan.ArctisManager.Next.Config"), "ApplyChannelOutputs", &(),
        );
    });
    assert_eq!(rig.own("Config", "ReloadConfigs", &()), Err("Failed".into()));
    assert_eq!(rig.own("Status", "GetStatus", &()), Ok("{}".into()));
}

#[test]
fn settings_are_saved_and_put_into_effect() {
    let rig = Rig::new();
    let set = |name: &str, v: &str| rig.own("Settings", "SetSetting", &(name, v)).unwrap().truthy();
    assert!(set("aux_enabled", "true"));
    assert_eq!(rig.changed.recv_timeout(Duration::from_secs(5)).unwrap(), ("aux_enabled".into(), true.into()));
    assert!(rig.daemon.general.get_bool("aux_enabled"));
    assert!(!set("aux_enabled", "3") && !set("aux_enabled", "{") && !set("sidetone", "1"));

    let weather = |city: &str| rig.own("Settings", "SetWeatherSettings", &(true, city, "metric")).unwrap();
    assert_eq!(weather("Nowhere"), r#"{"ok": false, "error": "City not found"}"#.into());
    assert!(!rig.daemon.general.get_bool("weather_enabled"));
    assert_eq!(weather("Ankara"), r#"{"ok":true,"city":"Ankara","lat":39.0,"lon":32.5}"#.into());
    assert_eq!(rig.changed.recv_timeout(Duration::from_secs(5)).unwrap().0, "weather_enabled");
    assert_eq!(rig.daemon.general.get("weather_lat"), 39.0.into());
    assert!(rig.changed.try_recv().is_err());
}

/// A failed switch is undone unless something else was chosen since.
#[test]
fn a_device_setting_is_restored() {
    let rig = Rig::new();
    let restore = |name: &str, r: &str| rig.own("Settings", "RestoreDeviceSetting", &(name, r)).unwrap().truthy();
    let general = &rig.daemon.general;
    general.set("micro_input_source", "new").unwrap();
    for refused in [
        "{", "[]", r#"{"expected": "new"}"#, r#"{"expected": "", "previous": null}"#,
        r#"{"expected": "other", "previous": "old"}"#, r#"{"expected": "new", "previous": 1}"#,
        r#"{"expected": "new", "previous": null, "auto_target": "tv"}"#,
    ] {
        assert!(!restore("micro_input_source", refused), "{refused}");
    }
    assert!(!restore("theme", r#"{"expected": "dark", "previous": "light"}"#));
    assert_eq!(general.get_str("micro_input_source"), "new");
    assert!(restore("micro_input_source", r#"{"expected": "new", "previous": "old", "auto_target": null}"#));
    assert_eq!(general.get_str("micro_input_source"), "old");
    general.set("external_output_device", "tv").unwrap();
    assert!(!restore("external_output_device", r#"{"expected": "tv", "previous": "dac", "auto_target": "dac"}"#));
    assert!(restore("external_output_device", r#"{"expected": "tv", "previous": null, "auto_target": "dac"}"#));
    assert!(general.get("external_output_device").is_null());
    assert_eq!(rig.changed.try_recv().unwrap(), ("auto".into(), "dac".into()));
}

#[test]
fn changes_are_signalled() {
    let rig = Rig::new();
    let mut signals = MessageIterator::from(&rig.client).map(|m| {
        let m = m.unwrap();
        let (member, body) = (m.header().member().unwrap().to_string(), m.body().deserialize::<String>().unwrap());
        assert_eq!(m.header().interface().unwrap().as_str(), STATUS.interface);
        (member, body)
    });
    rig.service.status_changed("{1}");
    assert_eq!(signals.next(), Some(("StatusChanged".into(), "{1}".into())));
    *rig.daemon.health.lock().unwrap() = "b".into();
    assert_eq!(signals.next(), Some(("HealthChanged".into(), "b".into())));
}

/// The Plasma widget asks for it.
#[test]
fn the_chat_mix() {
    let rig = Rig::new();
    assert_eq!(rig.own("Status", "GetChatMix", &()).unwrap().as_str(), Some(r#"{"chat": 60}"#));
}

/// Watching the report for changes shows it to nobody.
#[test]
fn only_a_call_sees_the_health_report() {
    let rig = Rig::new();
    std::thread::sleep(Duration::from_millis(1500));
    assert_eq!(rig.daemon.seen.load(Ordering::Relaxed), 0);
    rig.own("Status", "GetHealth", &()).unwrap();
    assert_eq!(rig.daemon.seen.load(Ordering::Relaxed), 1);
}
