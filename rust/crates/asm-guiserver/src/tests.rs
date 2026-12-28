//! The server as a client on the network sees it.

use super::*;
use crate::testing::Test;
use asm_base::dict;
use std::io::{Read, Write};
use std::net::TcpStream;
use std::sync::atomic::Ordering;
use std::time::{Duration, Instant};

struct Site {
    test: Test,
    server: Server,
    host: String,
    token: String,
}

struct Reply {
    status: u16,
    head: String,
    body: Vec<u8>,
}

impl Reply {
    fn header(&self, name: &str) -> Option<&str> {
        self.head.lines().find_map(|l| l.strip_prefix(name)?.strip_prefix(": "))
    }
    fn text(&self) -> String {
        String::from_utf8_lossy(&self.body).into_owned()
    }
}

/// Reads one answer; None when the server closed the connection instead.
fn read_reply(s: &mut TcpStream) -> Option<Reply> {
    let mut head = Vec::new();
    while !head.ends_with(b"\r\n\r\n") {
        let mut byte = [0];
        if s.read(&mut byte).unwrap_or(0) == 0 {
            return None;
        }
        head.push(byte[0]);
    }
    let head = String::from_utf8(head).unwrap();
    let status = head[9..12].parse().unwrap();
    let mut reply = Reply { status, head, body: vec![] };
    let length = reply.header("Content-Length").map_or(0, |l| l.parse().unwrap());
    reply.body = vec![0; length];
    s.read_exact(&mut reply.body).unwrap();
    Some(reply)
}

impl Site {
    fn new(limits: Limits) -> Site {
        let test = testing::ctx();
        let server = Server { ctx: test.ctx.clone(), limits, connections: Arc::default() };
        let served = server.listen().unwrap();
        let token = served.url.split_once("?t=").unwrap().1.to_string();
        let host = served.origin.trim_start_matches("http://").trim_end_matches('/').to_string();
        Site { test, server, host, token }
    }

    fn connect(&self) -> TcpStream {
        let s = TcpStream::connect(&self.host).unwrap();
        s.set_read_timeout(Some(Duration::from_secs(10))).unwrap();
        s
    }

    /// `headers` end with a line break each.
    fn request(&self, line: &str, headers: &str, body: &str) -> String {
        format!(
            "{line} HTTP/1.1\r\nHost: {}\r\nCookie: x=1; asm={}\r\n{headers}Content-Length: {}\r\n\r\n{body}",
            self.host, self.token, body.len()
        )
    }

    fn raw(&self, request: &str) -> Option<Reply> {
        let mut s = self.connect();
        s.write_all(request.as_bytes()).unwrap();
        read_reply(&mut s)
    }

    fn get(&self, path: &str) -> Reply {
        self.raw(&self.request(&format!("GET {path}"), "", "")).unwrap()
    }

    fn post(&self, call: &str, body: &str) -> Reply {
        self.raw(&self.request(&format!("POST /api/{call}"), "", body)).unwrap()
    }

    fn open(&self) -> usize {
        self.server.connections.load(Ordering::Relaxed)
    }
}

fn until(what: &str, mut f: impl FnMut() -> bool) {
    let end = Instant::now() + Duration::from_secs(10);
    while !f() {
        assert!(Instant::now() < end, "{what}");
        std::thread::sleep(Duration::from_millis(5));
    }
}

fn quick() -> Limits {
    let ms = Duration::from_millis;
    Limits { connections: 4, head: ms(200), body: ms(200), idle: ms(300) }
}

#[test]
fn only_the_window_gets_in() {
    let site = Site::new(Limits::default());
    let (host, token) = (&site.host, &site.token);
    assert!(host.starts_with("127.0.0.1:"));
    let status = |line: &str, headers: &str| {
        site.raw(&format!("{line} HTTP/1.1\r\n{headers}\r\n")).unwrap().status
    };
    let own = format!("Host: {host}\r\n");
    let cookie = format!("Cookie: asm={token}\r\n");
    // The address of the window brings the cookie.
    let first = site.raw(&format!("GET /?t={token} HTTP/1.1\r\n{own}\r\n")).unwrap();
    assert_eq!(first.status, 200);
    let set = format!("asm={token}; Path=/; HttpOnly; SameSite=Strict");
    assert_eq!(first.header("Set-Cookie"), Some(set.as_str()));
    assert_eq!(status("GET /", &format!("{own}{cookie}")), 200);

    let other = "0".repeat(32);
    for (line, headers) in [
        ("GET /", own.clone()),
        ("GET /?t=", own.clone()),
        ("GET /?t=0", format!("{own}Cookie: asm=\r\n")),
        ("GET /", format!("{own}Cookie: asm={other}\r\n")),
        ("GET /", format!("{own}Cookie: xasm={token}\r\n")),
        ("GET /events", own.clone()),
        ("GET /clips/file?p=/etc/passwd", own.clone()),
        ("POST /api/app.init", own.clone()),
        // A page elsewhere whose name now leads here.
        ("GET /", format!("Host: evil.example\r\n{cookie}")),
        ("GET /", format!("Host: localhost\r\n{cookie}")),
        ("GET /", cookie.clone()),
        // A page elsewhere that sends a request here.
        ("POST /api/app.init", format!("{own}{cookie}Origin: http://evil.example\r\n")),
        ("POST /api/app.init", format!("{own}{cookie}Origin: null\r\n")),
    ] {
        assert_eq!(status(line, &headers), 403, "{line} {headers}");
    }
    assert_ne!(status("GET /", &format!("{own}{cookie}Origin: http://{host}\r\n")), 403);
    assert_ne!(Site::new(Limits::default()).token, *token);
}

#[test]
fn nothing_outside_the_folders() {
    let site = Site::new(Limits::default());
    for path in [
        "/../Cargo.toml", "/%2e%2e/Cargo.toml", "/..%2f..%2fetc/passwd", "//etc/passwd", "/pages/../../x",
        "/img/../../../../../../etc/passwd", "/img/%2e%2e/%2e%2e/%2e%2e/%2e%2e/etc/passwd", "/img//etc/passwd",
        "/img/%2Fetc%2Fpasswd", "/img/", "/img/.", "/pages/", "/nothing.js", "/index.htm",
    ] {
        assert_eq!(site.get(path).status, 404, "{path}");
    }
    for path in ["/%00", "/%zz", "/%ff", "x"] {
        assert_eq!(site.get(path).status, 400, "{path}");
    }
    let page = site.get("/");
    assert_eq!((page.status, page.header("Content-Type")), (200, Some("text/html; charset=utf-8")));
    assert_eq!(site.get("/index.html").header("Location"), Some("./"));
    assert_eq!(site.get("/app.js").header("Content-Type"), Some("text/javascript; charset=utf-8"));
}

#[test]
fn every_file_of_the_front_end() {
    let site = Site::new(Limits::default());
    let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../../go/internal/gui/web");
    let mut folders = vec![dir.clone()];
    let mut n = 0;
    while let Some(folder) = folders.pop() {
        for entry in std::fs::read_dir(folder).unwrap() {
            let path = entry.unwrap().path();
            if path.is_dir() {
                folders.push(path);
            } else if path.extension().is_none_or(|e| e != "go") {
                let name = path.strip_prefix(&dir).unwrap().to_str().unwrap();
                if name != "index.html" {
                    let reply = site.get(&format!("/{name}"));
                    assert_eq!((reply.status, reply.body == std::fs::read(&path).unwrap()), (200, true), "{name}");
                    n += 1;
                }
            }
        }
    }
    assert!(n > 30, "{n}");
}

#[test]
fn calls() {
    let site = Site::new(Limits::default());
    let reply = site.post("equalizer.mode", "");
    assert_eq!(reply.header("Content-Type"), Some("application/json"));
    assert_eq!(reply.text(), "{\"ok\":true,\"result\":{\"mode\":\"custom\"}}\n");
    // No result, no field.
    assert_eq!(site.post("home.unhide_all", "{}").text(), "{\"ok\":true}\n");
    let unknown = site.post("no.such", "{}");
    assert_eq!((unknown.status, unknown.text()), (404, "{\"ok\":false,\"error\":\"unknown call no.such\"}\n".into()));
    let failed = |call: &str, body: &str| {
        let reply = site.post(call, body);
        assert_eq!(reply.status, 200);
        assert!(reply.text().starts_with("{\"ok\":false,\"error\":\""), "{body}: {}", reply.text());
    };
    failed("equalizer.sonar.presets", "");
    for body in ["{", "nul", "[1,", "\u{1}", "{\"channel\": \"\\ud800\"}", "[]", "7", "\"game\"", "{\"channel\": 5}"] {
        failed("equalizer.sonar.presets", body);
    }
    failed("equalizer.sonar.presets", &"[".repeat(100_000));
}

/// No arguments, whatever they are, bring a call down.
#[test]
fn hostile_arguments() {
    let site = Site::new(Limits::default());
    // These would run something of the system, or wait for it.
    let skipped = |name: &str| {
        ["sysdeps.check", "sysdeps.install", "sysdeps.should_show", "equalizer.micro.install_deepfilter",
         "clips.folder.pick", "equalizer.export.save", "report.", "app.", "settings.", "clips.", "headset."]
            .iter()
            .any(|s| name.starts_with(s))
    };
    let deep = Value::loads(r#"{"channel": "game", "name": "../../x", "bands": [{"freq": 1e999, "gain": -1e999, "q": 0}],
        "macros": [1e308, -1e308, 0], "key": "gain", "value": 1e999, "speaker": "\u0000", "id": "", "card": "game",
        "changes": [["a", "value", 1e999]], "timeout": -1e999, "n": -9223372036854775808, "position": 1e999}"#).unwrap();
    let wrong = Value::loads(r#"{"channel": {}, "name": [], "bands": {}, "macros": 1, "key": null, "value": {}, "general": 3,
        "changes": [1, [], ["a"]], "items": [null], "favs": [[]], "names": 0, "id": [], "url": 4, "text": {}}"#).unwrap();
    let big = Value::from(i64::MAX);
    for call in CALLS.iter().copied().flatten().filter(|c| !skipped(c.name)) {
        for args in [&Value::Null, &deep, &wrong, &big, &Value::List(vec![]), &"\0".into()] {
            let answer = site.test.ctx.call(call.name, Some(args));
            assert_ne!(answer, Err("internal error".into()), "{} {args:?}", call.name);
        }
    }
    let outside: Vec<_> = std::fs::read_dir(site.test.dir.path()).unwrap().map(|e| e.unwrap().file_name()).collect();
    assert!(outside.iter().all(|n| n == "home" || !n.to_string_lossy().contains('x')), "{outside:?}");
}

#[test]
fn call_names_are_unique() {
    let mut names: Vec<_> = CALLS.iter().copied().flatten().map(|c| c.name).collect();
    let all = names.len();
    names.sort();
    names.dedup();
    assert_eq!(names.len(), all);
}

#[test]
fn broken_requests() {
    let site = Site::new(quick());
    let own = format!("Host: {}\r\n", site.host);
    let status = |r: &str| site.raw(r).map(|r| r.status);
    assert_eq!(status("nonsense\r\n\r\n"), Some(400));
    assert_eq!(status("\r\n\r\n"), Some(400));
    assert_eq!(status(&format!("GET / HTTP/9.9\r\n{own}\r\n")), Some(505));
    assert_eq!(status(&format!("GET / HTTP/1.1\r\n{own}no colon\r\n\r\n")), Some(400));
    assert_eq!(status(&format!("POST / HTTP/1.1\r\n{own}Content-Length: -1\r\n\r\n")), Some(400));
    assert_eq!(status(&format!("POST / HTTP/1.1\r\n{own}Content-Length: 1\r\nContent-Length: 2\r\n\r\n")), Some(400));
    assert_eq!(status(&format!("POST / HTTP/1.1\r\n{own}Transfer-Encoding: chunked\r\n\r\n")), Some(501));
    assert_eq!(status(&format!("GET / HTTP/1.1\r\n{own}X: {}\r\n\r\n", "x".repeat(100_000))), Some(431));
    // More than it takes: refused by the length, before it was sent.
    let huge = site.request("POST /api/equalizer.mode", "", "").replace("Content-Length: 0", "Content-Length: 99999999999");
    let mut s = site.connect();
    s.write_all(huge.as_bytes()).unwrap();
    let reply = read_reply(&mut s).unwrap();
    assert!(reply.text().contains("request body too large"));
    assert_eq!(reply.header("Connection"), Some("close"));
    until("all closed", || site.open() == 0);
}

#[test]
fn slow_clients_are_dropped() {
    let site = Site::new(quick());
    // Half a head, half a body, and nothing at all.
    let mut half = site.connect();
    half.write_all(b"GET / HT").unwrap();
    let mut body = site.connect();
    let request = site.request("POST /api/equalizer.mode", "", "{}").replace("Content-Length: 2", "Content-Length: 50");
    body.write_all(request.as_bytes()).unwrap();
    let mut silent = site.connect();
    // One that sends a byte now and then gets no more time.
    let mut trickle = site.connect();
    let start = Instant::now();
    while trickle.write_all(b"G").is_ok() && start.elapsed() < Duration::from_secs(5) {
        std::thread::sleep(Duration::from_millis(20));
        if site.open() == 0 {
            break;
        }
    }
    for s in [&mut half, &mut body, &mut silent] {
        assert!(read_reply(s).is_none());
    }
    until("all closed", || site.open() == 0);
    assert_eq!(site.get("/").status, 200);
}

#[test]
fn a_stuck_request_blocks_no_other() {
    let site = Site::new(Limits::default());
    let (enter, entered) = std::sync::mpsc::channel();
    let (release, released) = std::sync::mpsc::channel::<()>();
    let released = Mutex::new(released);
    site.test.runner.answer("pactl", move |c| {
        let _ = enter.send(());
        let _ = lock(&released).recv_timeout(Duration::from_secs(10));
        Err(RunError::NotFound(c.argv[0].clone()))
    });
    std::thread::scope(|s| {
        // It hangs in a command; everything else goes on.
        let stuck = s.spawn(|| site.post("home.mic_options", "{}").status);
        entered.recv_timeout(Duration::from_secs(10)).unwrap();
        let start = Instant::now();
        assert_eq!(site.get("/").status, 200);
        assert_eq!(site.post("equalizer.mode", "{}").status, 200);
        assert_eq!(site.post("home.stream_state", "{}").status, 200);
        assert!(start.elapsed() < Duration::from_secs(5));
        drop(release);
        assert_eq!(stuck.join().unwrap(), 200);
    });
}

#[test]
fn connections_are_limited_and_end() {
    let site = Site::new(Limits { idle: Duration::from_secs(20), ..quick() });
    let open: Vec<_> = (0..4).map(|_| site.connect()).collect();
    until("four", || site.open() == 4);
    let refused = read_reply(&mut site.connect()).unwrap();
    assert_eq!(refused.status, 503);
    drop(open);
    until("none", || site.open() == 0);
    // One connection serves many requests.
    let mut s = site.connect();
    for _ in 0..100 {
        s.write_all(site.request("POST /api/equalizer.mode", "", "{}").as_bytes()).unwrap();
        assert_eq!(read_reply(&mut s).unwrap().status, 200);
    }
    assert_eq!(site.open(), 1);
    drop(s);
    until("closed", || site.open() == 0);
}

#[test]
fn events() {
    let site = Site::new(Limits::default());
    let listen = || {
        let mut s = site.connect();
        s.write_all(site.request("GET /events", "", "").as_bytes()).unwrap();
        let reply = read_reply(&mut s).unwrap();
        assert_eq!(reply.header("Content-Type"), Some("text/event-stream"));
        assert_eq!(reply.header("Cache-Control"), Some("no-cache"));
        read_exactly(&mut s, ": hello\n\n");
        s
    };
    fn read_exactly(s: &mut TcpStream, want: &str) {
        let mut got = vec![0; want.len()];
        s.read_exact(&mut got).unwrap();
        assert_eq!(String::from_utf8_lossy(&got), want);
    }
    let (mut a, mut b) = (listen(), listen());
    until("both", || site.open() == 2);
    site.server.publish("theme", dict! {"text" => "é\nx", "none" => Value::Null}.into());
    site.server.publish("n", 1.into());
    for s in [&mut a, &mut b] {
        read_exactly(s, "event: theme\ndata: {\"text\":\"é\\nx\",\"none\":null}\n\nevent: n\ndata: 1\n\n");
    }
    // One goes, the other keeps listening; nothing is left behind.
    drop(a);
    until("one", || site.open() == 1);
    site.server.publish("n", 2.into());
    read_exactly(&mut b, "event: n\ndata: 2\n\n");
    // One that does not read costs the publisher nothing.
    let start = Instant::now();
    let long = "x".repeat(200_000);
    for _ in 0..500 {
        site.server.publish("long", long.as_str().into());
    }
    assert!(start.elapsed() < Duration::from_secs(5));
    drop(b);
    until("none", || site.open() == 0);
}

/// What a video player asks for.
#[test]
fn parts_of_a_clip() {
    let (test, _home) = testing::at_home();
    let server = Server { ctx: test.ctx.clone(), limits: Limits::default(), connections: Arc::default() };
    let served = server.listen().unwrap();
    let token = served.url.split_once("?t=").unwrap().1.to_string();
    let host = served.origin.trim_start_matches("http://").trim_end_matches('/').to_string();
    let site = Site { test, server, host, token };
    let dir = asm_clips::clip_dir();
    std::fs::create_dir_all(&dir).unwrap();
    std::fs::write(dir.join("a.mkv"), "0123456789").unwrap();
    let dir = dir.to_str().unwrap().replace(' ', "%20");
    let url = format!("/clips/file?p={dir}/a.mkv");
    let ask = |method: &str, headers: &str| site.raw(&site.request(&format!("{method} {url}"), headers, "")).unwrap();
    let whole = ask("GET", "");
    assert_eq!((whole.status, whole.text().as_str()), (200, "0123456789"));
    for (name, value) in [("Content-Type", "video/x-matroska"), ("Accept-Ranges", "bytes"), ("Cache-Control", "no-cache")] {
        assert_eq!(whole.header(name), Some(value));
    }
    for (range, status, content, body) in [
        ("bytes=0-", 206, "bytes 0-9/10", "0123456789"),
        ("bytes=3-5", 206, "bytes 3-5/10", "345"),
        ("bytes=-2", 206, "bytes 8-9/10", "89"),
        ("bytes=8-99", 206, "bytes 8-9/10", "89"),
        ("bytes=10-", 416, "bytes */10", "invalid range: failed to overlap\n"),
    ] {
        let r = ask("GET", &format!("Range: {range}\r\n"));
        assert_eq!((r.status, r.header("Content-Range"), r.text().as_str()), (status, Some(content), body), "{range}");
    }
    let modified = whole.header("Last-Modified").unwrap();
    assert_eq!(ask("GET", &format!("If-Modified-Since: {modified}\r\n")).status, 304);
    assert_eq!(ask("GET", "Range: bytes=1-2\r\nIf-Range: Thu, 01 Jan 1970 00:00:00 GMT\r\n").status, 200);
    let mut s = site.connect();
    s.write_all(site.request(&format!("HEAD {url}"), "Connection: close\r\n", "").as_bytes()).unwrap();
    let mut all = String::new();
    s.read_to_string(&mut all).unwrap();
    assert!(all.contains("Content-Length: 10\r\n") && all.ends_with("\r\n\r\n"), "{all}");

    for bad in ["/etc/passwd".into(), format!("{dir}/../../../../../../../../etc/passwd"), String::new()] {
        assert_eq!(site.get(&format!("/clips/file?p={bad}")).status, 403, "{bad}");
        assert_eq!(site.get(&format!("/clips/thumb?p={bad}")).status, 403, "{bad}");
    }
    assert_eq!(site.get("/clips/file").status, 403);
    assert_eq!(site.get(&format!("/clips/file?p={dir}/none.mkv")).status, 404);
    assert_eq!(site.get(&format!("/clips/file?p={dir}")).status, 404);
}
