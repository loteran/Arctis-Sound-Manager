use crate::canvas::Canvas;
use crate::font::{Extent, Font};
use crate::protocol::Protocol;
use crate::renderer::*;
use crate::weather::{format_g, http_get};
use crate::*;
use asm_base::{Clock, Dict, Value, dict};
use asm_hidraw::HidError;
use std::io::{Read, Write};
use std::sync::{Arc, LazyLock, Mutex};
use std::time::Duration;

static DATA: LazyLock<Value> = LazyLock::new(|| {
    let p = concat!(env!("CARGO_MANIFEST_DIR"), "/../../../go/internal/oled/testdata/parity.json.gz");
    let mut text = String::new();
    flate2::read::GzDecoder::new(std::fs::File::open(p).unwrap()).read_to_string(&mut text).unwrap();
    Value::loads(&text).unwrap()
});

fn cases(key: &str) -> &'static [Value] {
    let cases = DATA.get(key).as_list().unwrap();
    assert!(!cases.is_empty());
    cases
}

fn num(v: &Value) -> i32 {
    i32::try_from(v.as_i64().unwrap()).unwrap()
}

fn string(v: &Value) -> String {
    v.as_str().unwrap().to_string()
}

fn hex(b: &[u8]) -> String {
    b.iter().map(|b| format!("{b:02x}")).collect()
}

fn unhex(v: &Value) -> Vec<u8> {
    let s = v.as_str().unwrap();
    (0..s.len()).step_by(2).map(|i| u8::from_str_radix(&s[i..i + 2], 16).unwrap()).collect()
}

#[test]
fn text_is_pillows() {
    for c in cases("text") {
        let (f, text) = (Font::load(num(c.get("size"))), string(c.get("text")));
        let mut canvas = Canvas::new(num(c.get("w")), num(c.get("h")));
        canvas.text(num(c.get("x")), num(c.get("y")), &text, f);
        assert_eq!(hex(&canvas.bytes()), string(c.get("img")), "{text:?}");
        if c.get("len0").is_null() {
            continue;
        }
        assert_eq!(Some(f64::from(f.length(&text))), c.get("len0").as_f64());
        let bbox = |e: Extent| Value::from(vec![e.x, e.y, e.x + e.w, e.y + e.h].into_iter().map(i64::from).map(Value::from).collect::<Vec<_>>());
        assert_eq!(&bbox(f.measured(&text)), c.get("bbox0"), "{text:?}");
        assert_eq!(&bbox(f.drawn(&text)), c.get("bbox1"), "{text:?}");
        if (7..=30).contains(&num(c.get("size"))) {
            assert_eq!(line_width(&text, num(c.get("size"))), num(c.get("measure")), "{text:?}");
        }
    }
}

/// What the Python drew without an order.
const DISPLAY_ORDER: [&str; 8] =
    ["sonar_mode", "profile", "eq", "eq_chat", "media", "spare_battery", "anc", "weather"];

/// `render_status_image`'s arguments.
fn status(p: &Value) -> Status {
    let flag = |k: &str| p.get(k).as_bool().unwrap();
    let int = |k: &str| num(p.get(k));
    // The manager's recordings leave the offsets out.
    let offset = |k: &str| p.get(k).as_i64().unwrap_or(0) as i32;
    let text = |k: &str| string(p.get(k));
    let sizes = p.get("font_sizes");
    let size = |k: &str, default: i32| sizes.get(k).as_i64().map_or(default, |v| v as i32);
    let w = p.get("weather");
    Status {
        battery_percent: int("battery_percent"),
        charging: flag("charging"),
        time: text("time_str"),
        active_profile: text("active_profile"),
        connected: flag("connected"),
        blink: flag("blink_state"),
        eq_preset: text("eq_preset"),
        eq_label: text("eq_label"),
        weather: (!w.is_null()).then(|| weather(w)),
        show_time: flag("show_time"),
        show_battery: flag("show_battery"),
        show_profile: flag("show_profile"),
        show_eq: flag("show_eq"),
        show_mic_status: flag("show_mic_status"),
        show_sonar_mode: flag("show_sonar_mode"),
        show_eq_chat: flag("show_eq_chat"),
        show_weather_city: flag("show_weather_city"),
        mic_status: text("mic_status"),
        sonar: text("eq_mode") == "sonar",
        eq_chat_preset: text("eq_chat_preset"),
        show_media: flag("show_media"),
        now_playing: text("now_playing"),
        display_order: match p.get("display_order").as_list() {
            Some(l) => l.iter().map(string).collect(),
            None => DISPLAY_ORDER.map(String::from).to_vec(),
        },
        fonts: FontSizes {
            time: size("time", 20),
            battery: size("battery", 16),
            mic: size("mic", 12),
            profile: size("profile", 8),
            eq: size("eq", 8),
            eq_chat: size("eq_chat", 8),
            media: size("media", 8),
            spare_battery: size("spare_battery", 10),
            anc: size("anc", 10),
            sonar_mode: size("sonar_mode", 8),
            weather_temp: size("weather_temp", 20),
        },
        offsets: Offsets {
            eq: offset("eq_scroll_offset"),
            profile: offset("profile_scroll_offset"),
            eq_chat: offset("eq_chat_scroll_offset"),
            media: offset("media_scroll_offset"),
        },
        show_spare_battery: flag("show_spare_battery"),
        spare_battery_percent: int("spare_battery_percent"),
        show_anc: flag("show_anc"),
        anc_mode: text("anc_mode"),
    }
}

fn weather(w: &Value) -> WeatherData {
    WeatherData {
        temp: w.get("temp").as_f64().unwrap(),
        unit_label: if w.get("unit_label").as_str() == Some("°C") { "°C" } else { "°F" },
        condition: string(w.get("condition")).leak(),
        icon_id: num(w.get("icon_id")) as u8,
        city: string(w.get("city")),
    }
}

#[test]
fn screens_are_pillows() {
    for (i, c) in cases("render").iter().enumerate() {
        let r = Renderer { width: num(c.get("w")), height: num(c.get("h")) };
        let s = status(c.get("params"));
        let (image, header) = r.draw(&s);
        assert_eq!((image.h, header), (num(c.get("img_h")), num(c.get("header_h"))), "{i}");
        assert_eq!(hex(&image.bytes()), string(c.get("img")), "{i}");
        for crop in c.get("crops").as_list().unwrap() {
            let at = |k: &str| num(crop.get(k));
            let frame = r.crop(&image, at("offset"), at("header_h"), at("x_offset"));
            assert_eq!(hex(&frame), string(crop.get("frame")), "{i}");
        }
        let widths = [
            line_width(&eq_line(&s.eq_label, &s.eq_preset), s.fonts.eq),
            line_width(&profile_line(&s.active_profile), s.fonts.profile),
            line_width(&eq_chat_line(&s.eq_chat_preset), s.fonts.eq_chat),
            line_width(&s.now_playing, s.fonts.media),
        ];
        assert_eq!(widths, ["eq", "profile", "chat", "media"].map(|k| num(c.get(&format!("measure_{k}")))), "{i}");
    }
    for c in cases("splash") {
        let r = Renderer { width: num(c.get("w")), height: num(c.get("h")) };
        assert_eq!(hex(&r.splash()), string(c.get("frame")));
    }
}

fn config(c: &Value) -> Config {
    let d = Config::default();
    let int = |k: &str, default: i64| c.get(k).as_i64().unwrap_or(default);
    Config {
        interface: int("interface", d.interface),
        report_id: int("report_id", 6) as u8,
        feature: int("wvalue", 0x300) >> 8 == 3,
        width: int("width", 128) as i32,
        height: int("height", 64) as i32,
        frame_report_size: int("frame_report_size", 1024) as usize,
        control_report_size: int("control_report_size", 64) as usize,
        min_brightness: int("min_brightness", 0),
        y_offset: int("y_offset", 0) as u8,
        reload_on_exit: c.get("reload_on_exit").truthy(),
        transpose: c.get("transpose").truthy(),
        protocol: c.get("protocol").as_str().unwrap_or("nova").into(),
        packing: c.get("packing").as_str().unwrap_or("column_msb").into(),
        keepalive: c.get("keepalive").as_bool().unwrap_or(true),
    }
}

#[test]
fn reports_are_the_same() {
    let hexes = |l: Vec<Vec<u8>>| Value::List(l.iter().map(|p| hex(p).into()).collect());
    for (i, c) in cases("protocol").iter().enumerate() {
        let mut cfg = config(c.get("cfg"));
        if c.get("kind").as_str() == Some("siberia") {
            cfg.protocol = "siberia_840".into();
        }
        let p = Protocol::new(&cfg).unwrap();
        assert_eq!(&hexes(p.frame(&unhex(c.get("pixels")))), c.get("frames"), "{i}");
        for (level, want) in c.get("brightness").as_dict().unwrap() {
            assert_eq!(hex(&p.brightness(level.parse().unwrap())), string(want), "{i}");
        }
        assert_eq!(hex(&p.return_to_ui()), string(c.get("return_ui")), "{i}");
        assert_eq!(&hexes(p.preamble()), c.get("preamble"), "{i}");
        assert_eq!(&hexes(p.blank_frame()), c.get("blank"), "{i}");
        assert_eq!(Some(p.can_go_dark()), c.get("can_go_dark").as_bool(), "{i}");
    }
    let odd = Config { protocol: "siberia_840".into(), packing: "x".into(), ..Config::default() };
    assert_eq!(Protocol::new(&odd).err().as_deref(), Some("Unknown OLED packing 'x'"));
}

/// Stands still unless told; sleeping takes no time.
struct FakeClock {
    now: Mutex<f64>,
    wall: f64,
}

impl FakeClock {
    fn new(wall: f64) -> Arc<FakeClock> {
        Arc::new(FakeClock { now: Mutex::new(1e6), wall })
    }
    fn advance(&self, seconds: f64) {
        *self.now.lock().unwrap() += seconds;
    }
}

impl Clock for FakeClock {
    fn monotonic(&self) -> f64 {
        *self.now.lock().unwrap()
    }
    fn sleep(&self, _: f64) {}
    fn wall(&self) -> f64 {
        self.wall
    }
}

/// A service that answers every request with `body` (None: it fails), and
/// the URLs it was asked for.
fn service(body: Option<String>, clock: Arc<FakeClock>) -> (WeatherService, Arc<Mutex<Vec<String>>>) {
    let urls = Arc::new(Mutex::new(Vec::new()));
    let seen = urls.clone();
    let fetch = move |url: &str| {
        seen.lock().unwrap().push(url.to_string());
        body.clone().map(String::into_bytes).ok_or("HTTP Error 503".to_string())
    };
    (WeatherService::with(Box::new(fetch), clock), urls)
}

fn body(c: &Value) -> Option<String> {
    match c.get("body") {
        Value::Null => None,
        Value::Str(s) => Some(s.clone()),
        v => Some(v.dumps()),
    }
}

fn urls_of(c: &Value) -> Vec<String> {
    c.get("calls").as_list().unwrap().iter().map(|c| string(c.get("url"))).collect()
}

const READING: &str = r#"{"current": {"temperature_2m": 1.5, "weathercode": 0}}"#;

#[test]
fn weather_reads_what_python_read() {
    for (i, c) in cases("weather").iter().enumerate() {
        let clock = FakeClock::new(0.0);
        // A stale case has a good answer first, then the recorded one.
        let answers = Mutex::new(vec![body(c)]);
        if c.get("stale").truthy() {
            answers.lock().unwrap().push(Some(READING.into()));
        }
        let urls = Arc::new(Mutex::new(Vec::new()));
        let seen = urls.clone();
        let fetch = move |url: &str| {
            seen.lock().unwrap().push(url.to_string());
            answers.lock().unwrap().pop().unwrap().map(String::into_bytes).ok_or("HTTP Error 503".to_string())
        };
        let s = WeatherService::with(Box::new(fetch), clock);
        if c.get("stale").truthy() {
            s.get(&1.into(), &2.into(), "celsius", "Old").unwrap();
            s.invalidate();
            urls.lock().unwrap().clear();
        }
        let got = s.get(c.get("lat"), c.get("lon"), c.get("units").as_str().unwrap(), "Paris");
        let want = c.get("result");
        assert_eq!(got, (!want.is_null()).then(|| weather(want)), "{i}");
        assert_eq!(*urls.lock().unwrap(), urls_of(c), "{i}");
    }
    for c in cases("geocode") {
        let (s, urls) = service(body(c), FakeClock::new(0.0));
        let want = c.get("result");
        let want = (!want.is_null()).then(|| GeoResult {
            lat: want.get("lat").as_f64().unwrap(),
            lon: want.get("lon").as_f64().unwrap(),
            display_name: string(want.get("display_name")),
        });
        assert_eq!(s.geocode("Paris & Co, FR"), want);
        assert_eq!(*urls.lock().unwrap(), urls_of(c));
    }
}

#[test]
fn weather_is_kept_for_a_while() {
    let clock = FakeClock::new(0.0);
    let (s, urls) = service(Some(READING.into()), clock.clone());
    let calls = || {
        s.get(&1.0.into(), &2.0.into(), "celsius", "X").unwrap();
        urls.lock().unwrap().len()
    };
    assert_eq!((calls(), calls()), (1, 1));
    clock.advance(1800.0);
    assert_eq!(calls(), 2);
    s.invalidate();
    assert_eq!(calls(), 3);

    // The Go asked again at every redraw while the service was down.
    let (s, urls) = service(None, clock.clone());
    let calls = || {
        assert_eq!(s.get(&1.0.into(), &2.0.into(), "celsius", "X"), None);
        urls.lock().unwrap().len()
    };
    assert_eq!((calls(), calls()), (1, 1));
    clock.advance(60.0);
    assert_eq!(calls(), 2);
}

#[test]
fn http_requests() {
    let server = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("http://{}/x?q=1", server.local_addr().unwrap());
    let answers = ["HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nhi", "HTTP/1.1 503 No\r\nContent-Length: 0\r\n\r\n"];
    let requests = std::thread::spawn(move || {
        answers.map(|answer| {
            let mut peer = server.accept().unwrap().0;
            let (mut request, mut buf) = (String::new(), [0; 1024]);
            while !request.ends_with("\r\n\r\n") {
                let n = peer.read(&mut buf).unwrap();
                assert!(n > 0);
                request += std::str::from_utf8(&buf[..n]).unwrap();
            }
            peer.write_all(answer.as_bytes()).unwrap();
            request.to_lowercase()
        })
    });
    assert_eq!(http_get(&url).unwrap(), b"hi");
    assert!(http_get(&url).is_err());
    let requests = requests.join().unwrap();
    assert!(requests[0].starts_with("get /x?q=1 ") && requests[0].contains("user-agent: arctisweather/1.0\r\n"));
}

#[test]
fn numbers_print_as_in_python() {
    for (x, want) in [
        (0.0, "0"), (-0.0, "-0"), (21.5, "21.5"), (-3.0, "-3"), (100.0, "100"), (123456.7, "123457"),
        (1234567.0, "1.23457e+06"), (0.0001, "0.0001"), (0.00001, "1e-05"), (999999.9, "1e+06"),
        (f64::INFINITY, "inf"), (f64::NAN, "nan"),
    ] {
        assert_eq!(format_g(x), want);
    }
}

#[derive(Default)]
struct World {
    sent: Vec<(bool, i64, String)>,
    settings: Dict,
    status: Option<Dict>,
    hardware_eq: bool,
    profile: String,
    playing: Vec<String>,
    presets: Dict,
    now_playing: String,
    away: bool,
    /// The errno of every write; -1 for a device that is gone.
    error: Option<i32>,
}

#[derive(Clone, Default)]
struct FakeHost(Arc<Mutex<World>>);

impl FakeHost {
    fn world(&self) -> std::sync::MutexGuard<'_, World> {
        self.0.lock().unwrap()
    }
    fn take_sent(&self) -> Vec<(bool, i64, String)> {
        std::mem::take(&mut self.world().sent)
    }
}

impl Host for FakeHost {
    fn send_report(&self, interface: i64, feature: bool, data: &[u8]) -> Result<(), HidError> {
        let mut w = self.world();
        w.sent.push((feature, interface, hex(data)));
        match w.error {
            None => Ok(()),
            Some(-1) => Err(HidError::Gone),
            Some(e) => Err(HidError::Io(std::io::Error::from_raw_os_error(e))),
        }
    }
    fn setting(&self, name: &str) -> Value {
        self.world().settings.get(name).cloned().unwrap_or_default()
    }
    fn parsed_status(&self) -> Option<Dict> {
        self.world().status.clone()
    }
    fn active_profile_name(&self) -> String {
        self.world().profile.clone()
    }
    fn playing_channels(&self) -> Vec<String> {
        self.world().playing.clone()
    }
    fn hardware_eq_active(&self) -> bool {
        self.world().hardware_eq
    }
    fn sonar_preset(&self, channel: &str) -> String {
        self.world().presets.get(channel).map_or("Flat".into(), string)
    }
    fn now_playing(&self) -> String {
        self.world().now_playing.clone()
    }
    fn user_away(&self) -> bool {
        self.world().away
    }
}

/// Seconds since the epoch of a local "2026-03-05 00:17:30".
fn local(clock: &str) -> f64 {
    let n: Vec<i32> = clock.split(['-', ' ', ':']).map(|p| p.parse().unwrap()).collect();
    // SAFETY: all zeroes is a valid tm, and mktime only touches it.
    unsafe {
        let mut tm: libc::tm = std::mem::zeroed();
        (tm.tm_year, tm.tm_mon, tm.tm_mday) = (n[0] - 1900, n[1] - 1, n[2]);
        (tm.tm_hour, tm.tm_min, tm.tm_sec, tm.tm_isdst) = (n[3], n[4], n[5], -1);
        libc::mktime(&mut tm) as f64
    }
}

#[test]
fn manager_does_what_python_did() {
    for (i, c) in cases("manager").iter().enumerate() {
        let st = c.get("state");
        let host = FakeHost::default();
        *host.world() = World {
            settings: c.get("settings").as_dict().unwrap().clone(),
            status: st.get("status").as_dict().cloned(),
            hardware_eq: st.get("hw_eq").truthy(),
            profile: string(st.get("profile")),
            playing: st.get("playing").as_list().unwrap_or(&[]).iter().map(string).collect(),
            presets: st.get("presets").as_dict().unwrap().clone(),
            now_playing: string(st.get("now_playing")),
            away: st.get("away").truthy(),
            ..World::default()
        };
        let clock = FakeClock::new(local(c.get("clock").as_str().unwrap()));
        let reading = r#"{"current": {"temperature_2m": 18.5, "weathercode": 61}}"#;
        let (weather, _) = service(Some(reading.into()), clock.clone());
        weather.get(&1.into(), &1.into(), "celsius", "Paris");
        let cfg = config(DATA.get("oled_cfgs").get(c.get("cfg").as_str().unwrap()));
        let m = Manager::new(Box::new(host.clone()), &cfg, Arc::new(weather), clock).unwrap();
        for (j, step) in c.get("steps").as_list().unwrap().iter().enumerate() {
            let op = step.get("op").as_str().unwrap();
            match op {
                "brightness" => m.set_brightness(step.get("arg").as_i64().unwrap()),
                "splash" => {
                    m.show_splash();
                    m.state.lock().unwrap().splash_until = f64::NEG_INFINITY;
                }
                "update" => m.update_display(true),
                "update_idle" => m.update_display(false),
                "dark" => m.go_dark(),
                "hand_back" => m.hand_back(),
                "away" => {
                    m.state.lock().unwrap().last_activity = f64::NEG_INFINITY;
                    m.apply_away();
                }
                "refresh" => m.refresh(),
                "custom_off" => m.set_custom_display(false),
                "custom_on" => m.set_custom_display(true),
                "wheel" => {
                    m.state.lock().unwrap().screen_off = true;
                    m.wake();
                }
                "keep" => m.keep_brightness(),
                "stop" => {
                    m.stop();
                    // The recording goes on with the same manager.
                    m.signals.lock().unwrap().stop = false;
                }
                _ => panic!("{op}"),
            }
            let state = m.state.lock().unwrap();
            if let (Some(shown), true) = (&state.shown, step.get("params").truthy()) {
                let mut want = status(step.get("params"));
                if let Some(w) = &mut want.weather {
                    w.condition = "Lt rain";
                }
                assert_eq!(shown, &want, "{i} {j} {op}");
            }
            let sent = host.take_sent().into_iter().map(|(feature, interface, data)| {
                Value::List(vec![if feature { 3 } else { 2 }.into(), interface.into(), data.into()])
            });
            assert_eq!(&Value::List(sent.collect()), step.get("sent"), "{i} {j} {op}");
        }
    }
}

struct Rig {
    m: Arc<Manager>,
    host: FakeHost,
    clock: Arc<FakeClock>,
}

/// A Nova Pro, custom display on, unless `settings` or `cfg` say otherwise.
fn rig(cfg: &Config, settings: Dict) -> Rig {
    let host = FakeHost::default();
    let mut all = dict! {
        "oled_brightness" => 8, "oled_screen_timeout" => 30, "oled_custom_display" => true,
        "oled_off_when_away" => true, "oled_time_24h" => true, "oled_show_time" => true,
        "oled_display_order" => vec!["profile", "eq"], "oled_font_time" => 20, "oled_font_battery" => 16,
    };
    all.extend(settings);
    {
        let mut w = host.world();
        w.settings = all;
        w.status = Some(dict! {"headset_battery_charge" => 50});
        w.profile = "P".into();
    }
    let clock = FakeClock::new(0.0);
    let (weather, _) = service(None, clock.clone());
    let m = Manager::new(Box::new(host.clone()), cfg, Arc::new(weather), clock.clone()).unwrap();
    Rig { m, host, clock }
}

impl Rig {
    /// The first bytes of what was sent since the last time.
    fn sent(&self) -> Vec<String> {
        self.host.take_sent().into_iter().map(|(_, _, data)| data[..6].to_string()).collect()
    }
}

#[test]
fn ticks_without_the_custom_display() {
    let settings = dict! {"oled_custom_display" => false, "oled_screen_timeout" => 0};
    let r = rig(&Config::default(), settings.clone());
    r.m.tick();
    r.m.tick();
    assert_eq!(r.sent(), ["069500", "068508", "069500", "068508"]);
    // A panel that needs no keepalive gets it all once.
    let r = rig(&Config { keepalive: false, ..Config::default() }, settings);
    r.m.tick();
    r.m.tick();
    assert_eq!(r.sent(), ["069500", "068508"]);
}

#[test]
fn goes_dark_after_the_timeout() {
    let r = rig(&Config::default(), dict! {"oled_custom_display" => false});
    r.clock.advance(31.0);
    r.m.tick();
    assert_eq!(r.sent(), ["068500"]);
    r.m.tick();
    assert!(r.sent().is_empty(), "a dark panel is left alone");
}

#[test]
fn draws_and_keeps_the_brightness() {
    let r = rig(&Config::default(), dict! {});
    r.m.tick();
    assert_eq!(r.sent(), ["069300", "069340", "068508"]);
}

#[test]
fn a_turned_wheel_lights_the_panel() {
    let r = rig(&Config::default(), dict! {});
    r.host.world().away = true;
    r.clock.advance(31.0);
    r.m.tick();
    assert_eq!(r.sent(), ["068500"]);
    r.m.on_status_changed("mic_status");
    r.m.on_status_changed("chat_mix");
    std::thread::sleep(Duration::from_millis(50));
    assert!(r.sent().is_empty(), "the first position is no turn");
    r.m.on_status_changed("chat_mix");
    let mut sent = Vec::new();
    for _ in 0..200 {
        sent.extend(r.sent());
        if sent.len() == 3 {
            break;
        }
        std::thread::sleep(Duration::from_millis(5));
    }
    assert_eq!(sent, ["068508", "069300", "069340"]);
}

#[test]
fn a_busy_interface_is_left_alone() {
    let r = rig(&Config::default(), dict! {});
    r.m.update_display(false);
    r.sent();
    r.m.send_frame();
    assert!(r.sent().is_empty(), "the panel shows it already");
    r.clock.advance(60.0);
    r.host.world().error = Some(libc::EBUSY);
    r.m.send_frame();
    assert_eq!(r.sent().len(), 10, "five attempts for each half");
    r.m.send_frame();
    r.m.send_frame();
    r.sent();
    r.m.send_frame();
    assert!(r.sent().is_empty(), "suspended");
    r.clock.advance(60.0);
    // Not acknowledged is as good as sent; gone is not worth another try.
    for error in [libc::ETIMEDOUT, -1] {
        r.host.world().error = Some(error);
        r.m.send_frame();
        assert_eq!(r.sent().len(), 2);
        r.clock.advance(60.0);
    }
}

#[test]
fn an_odd_battery_reading_is_unknown() {
    let r = rig(&Config::default(), dict! {"oled_show_battery" => true});
    r.host.world().status = Some(dict! {"headset_battery_charge" => "abc"});
    r.m.update_display(false);
    assert_eq!(r.m.state.lock().unwrap().shown.as_ref().unwrap().battery_percent, -1);
    assert_eq!(r.sent().len(), 2);
}

#[test]
fn scrolls_a_long_line_and_stops() {
    let settings = dict! {"oled_show_profile" => true, "oled_eq_scroll_speed" => 5};
    let cfg = Config { reload_on_exit: true, ..Config::default() };
    let r = rig(&cfg, settings);
    r.host.world().profile = "A profile with quite a long name, too long for it".into();
    r.m.start();
    std::thread::sleep(Duration::from_millis(100));
    assert_eq!(r.sent(), ["068508", "069300", "069340"], "brightness and splash");
    r.clock.advance(3.0);
    r.m.refresh();
    r.sent();
    // Two seconds at the start, then a step every 50 ms.
    std::thread::sleep(Duration::from_millis(2500));
    let steps = r.sent().len();
    assert!((6..=24).contains(&steps), "{steps}");
    let before = std::time::Instant::now();
    r.m.stop();
    assert!(before.elapsed() < Duration::from_secs(2));
    assert_eq!(r.sent().last().map(String::as_str), Some("069500"));
    r.m.refresh();
    r.m.set_brightness(3);
    assert!(r.sent().is_empty(), "nothing is sent after the hand-back");
}

#[test]
fn a_panic_ends_one_loop_only() {
    struct Panics(FakeHost);
    impl Host for Panics {
        fn send_report(&self, i: i64, f: bool, d: &[u8]) -> Result<(), HidError> {
            self.0.send_report(i, f, d)
        }
        fn setting(&self, name: &str) -> Value {
            assert_ne!(name, "oled_scroll_speed", "a panic on purpose");
            self.0.setting(name)
        }
        fn parsed_status(&self) -> Option<Dict> {
            self.0.parsed_status()
        }
        fn active_profile_name(&self) -> String {
            self.0.active_profile_name()
        }
        fn playing_channels(&self) -> Vec<String> {
            self.0.playing_channels()
        }
        fn hardware_eq_active(&self) -> bool {
            self.0.hardware_eq_active()
        }
        fn sonar_preset(&self, channel: &str) -> String {
            self.0.sonar_preset(channel)
        }
        fn now_playing(&self) -> String {
            self.0.now_playing()
        }
        fn user_away(&self) -> bool {
            self.0.user_away()
        }
    }
    let r = rig(&Config::default(), dict! {});
    let (weather, _) = service(None, r.clock.clone());
    let m = Manager::new(Box::new(Panics(r.host.clone())), &Config::default(), Arc::new(weather), r.clock.clone());
    let m = m.unwrap();
    m.start();
    std::thread::sleep(Duration::from_millis(200));
    r.clock.advance(3.0);
    r.sent();
    m.refresh();
    assert_eq!(r.sent().len(), 2, "the rest goes on");
    m.stop();
}

fn devices() -> std::path::PathBuf {
    concat!(env!("CARGO_MANIFEST_DIR"), "/../../../src/arctis_sound_manager/devices").into()
}

#[test]
fn bundled_profiles() {
    let (profiles, errors) = asm_profile::load_all(&[devices()]);
    assert!(errors.is_empty() && !profiles.is_empty());
    let mut screens = 0;
    for p in &profiles {
        let Some(cfg) = for_profile(p).unwrap() else { continue };
        screens += 1;
        assert_eq!(cfg.interface, p.command_interface, "{}: that interface is never opened", p.name);
        assert!(Protocol::new(&cfg).is_ok(), "{}", p.name);
    }
    assert_eq!(screens, 6);

    let parse = |name: &str| Config::parse(&std::fs::read_to_string(devices().join(name)).unwrap()).unwrap().unwrap();
    let wired =
        Config { height: 52, y_offset: 12, frame_report_size: 521, reload_on_exit: true, ..Config::default() };
    assert_eq!(parse("arctis_nova_pro_wired.yaml"), wired);
    let pro = Config {
        protocol: "siberia_840".into(),
        interface: 0,
        report_id: 0,
        height: 48,
        frame_report_size: 1025,
        control_report_size: 33,
        packing: "page_lsb".into(),
        ..Config::default()
    };
    assert_eq!(parse("arctis_pro_wireless.yaml"), pro);
}

#[test]
fn odd_configurations() {
    let parse = |block: &str| Config::parse(&format!("device:\n  name: x\n{block}"));
    assert_eq!(parse(""), Ok(None));
    assert_eq!(parse("  oled:\n    verified: false\n"), Ok(None));
    assert_eq!(parse("  oled: {}\n"), Ok(Some(Config::default())));
    for bad in ["  oled: 3\n", "  oled: {width: 0}\n", "  oled: {height: -8}\n", "  oled: {width: a}\n", "  oled: {packing: 1}\n"] {
        assert!(parse(bad).is_err(), "{bad}");
    }
}
