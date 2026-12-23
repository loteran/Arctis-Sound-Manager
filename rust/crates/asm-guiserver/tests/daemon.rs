//! The connection to the daemon, over a bus of the test's own.

use asm_base::{Cmd, Output, RealClock, RunError, Runner, Value, dict};
use asm_guiserver::Server;
use asm_pw::Tools;
use asm_svc::Controller;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpStream;
use std::path::{Path, PathBuf};
use std::process::{Child, Command};
use std::sync::Arc;
use std::time::{Duration, Instant};
use zbus::blocking::{Connection, connection};

const NAME: &str = "name.giacomofurlan.ArctisManager.Next";
const PATH: &str = "/name/giacomofurlan/ArctisManager/Next/Status";

struct Nothing;

impl Runner for Nothing {
    fn run(&self, cmd: &Cmd) -> Result<Output, RunError> {
        Err(RunError::NotFound(cmd.argv[0].clone()))
    }
    fn look_path(&self, _: &str) -> bool {
        false
    }
}

struct Bus {
    process: Child,
    socket: PathBuf,
}

impl Bus {
    fn start(dir: &Path) -> Bus {
        let socket = dir.join("bus");
        let _ = std::fs::remove_file(&socket);
        let config = dir.join("bus.conf");
        let text = format!(
            "<busconfig><type>session</type><listen>unix:path={}</listen><policy context=\"default\">\
             <allow send_destination=\"*\" eavesdrop=\"true\"/><allow eavesdrop=\"true\"/><allow own=\"*\"/>\
             </policy></busconfig>",
            socket.display()
        );
        std::fs::write(&config, text).unwrap();
        let process = Command::new("dbus-daemon")
            .args(["--nofork", "--nopidfile", "--nosyslog", "--config-file"])
            .arg(config)
            .spawn()
            .unwrap();
        until("the bus", || socket.exists());
        Bus { process, socket }
    }

    fn stop(mut self) {
        self.process.kill().unwrap();
        self.process.wait().unwrap();
        let _ = std::fs::remove_file(&self.socket);
    }
}

struct Status {
    delay: Duration,
}

#[zbus::interface(name = "name.giacomofurlan.ArctisManager.Next.Status")]
impl Status {
    async fn get_health(&self) -> String {
        std::thread::sleep(self.delay);
        r#"{"ok": true}"#.into()
    }
}

fn daemon(delay: Duration) -> Connection {
    connection::Builder::session()
        .and_then(|b| b.name(NAME)?.serve_at(PATH, Status { delay })?.build())
        .unwrap()
}

fn until(what: &str, mut f: impl FnMut() -> bool) {
    let end = Instant::now() + Duration::from_secs(20);
    while !f() {
        assert!(Instant::now() < end, "{what}");
        std::thread::sleep(Duration::from_millis(20));
    }
}

/// The next event of the page, without pings.
fn event(page: &mut BufReader<TcpStream>) -> String {
    let mut text = String::new();
    loop {
        let mut line = String::new();
        assert_ne!(page.read_line(&mut line).unwrap(), 0);
        match line.trim_end() {
            "" if text.is_empty() => {}
            "" => return text,
            l if l.starts_with(':') => {}
            l => text += &format!("{l};"),
        }
    }
}

#[test]
fn the_daemon_comes_and_goes() {
    let dir = tempfile::tempdir().unwrap();
    // SAFETY: the only test of this process, before any thread.
    unsafe {
        std::env::set_var("HOME", dir.path());
        for k in ["XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR"] {
            std::env::remove_var(k);
        }
        std::env::set_var("ASM_NO_CLIP_RECORDER", "1");
        std::env::set_var("DBUS_SESSION_BUS_ADDRESS", format!("unix:path={}/bus", dir.path().display()));
    }
    let runner = Arc::new(Nothing);
    let tools = Arc::new(Tools::with(runner.clone(), Arc::new(RealClock), dir.path().join("config")));
    let services = Arc::new(Controller::with(runner, Arc::new(RealClock), Arc::new(|_| None)));
    let server = Server::new(tools, services, Arc::new(|_| None));
    let healthy = || server.call("home.health", Value::Null).unwrap().get("raw").get("ok").truthy();

    // No bus at all, then one without the daemon.
    assert!(!healthy());
    let bus = Bus::start(dir.path());
    assert!(!healthy());

    let served = server.start().unwrap();
    let address = served.origin.trim_start_matches("http://").trim_end_matches('/').to_string();
    let query = served.url.split_once('?').unwrap().1;
    let mut page = TcpStream::connect(&address).unwrap();
    page.set_read_timeout(Some(Duration::from_secs(20))).unwrap();
    write!(page, "GET /events?{query} HTTP/1.1\r\nHost: {address}\r\n\r\n").unwrap();
    let mut page = BufReader::new(page);
    let mut head = [0; 12];
    page.read_exact(&mut head).unwrap();
    assert_eq!(&head, b"HTTP/1.1 200");
    let mut line = String::new();
    while line != ": hello\n" {
        line.clear();
        page.read_line(&mut line).unwrap();
    }
    // The watcher has no sign of its own that it listens.
    std::thread::sleep(Duration::from_millis(500));

    let first = daemon(Duration::ZERO);
    assert!(healthy());
    assert_eq!(event(&mut page), r#"event: daemon;data: {"up":true};"#);
    let signal = |member: &str, text: &str| {
        first.emit_signal(None::<&str>, PATH, format!("{NAME}.Status"), member, &text).unwrap();
    };
    signal("StatusChanged", r#"{"battery": 5}"#);
    assert_eq!(event(&mut page), r#"event: status;data: {"battery":5};"#);
    signal("StatusChanged", "not JSON");
    signal("HealthChanged", r#"{"ok": false}"#);
    assert_eq!(event(&mut page), r#"event: health;data: {"ok":false};"#);

    // The daemon restarts.
    first.close().unwrap();
    assert_eq!(event(&mut page), r#"event: daemon;data: {"up":false};"#);
    assert!(!healthy());
    let second = daemon(Duration::from_secs(7));
    assert_eq!(event(&mut page), r#"event: daemon;data: {"up":true};"#);
    // It hangs: the call gives up after its five seconds, the others go on.
    let start = Instant::now();
    std::thread::scope(|s| {
        let slow = s.spawn(healthy);
        assert_eq!(server.call("equalizer.mode", Value::Null), Ok(dict! {"mode" => "custom"}.into()));
        assert!(start.elapsed() < Duration::from_secs(2));
        assert!(!slow.join().unwrap());
    });
    let took = start.elapsed().as_secs_f64();
    assert!((4.9..6.5).contains(&took), "{took}");

    // Even the bus restarts, as after a new login.
    bus.stop();
    drop(second);
    assert!(!healthy());
    let bus = Bus::start(dir.path());
    let _third = daemon(Duration::ZERO);
    until("a new connection", &healthy);
    bus.stop();
}
