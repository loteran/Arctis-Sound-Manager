//! asm-gui with one small page instead of the real front end, to try the
//! window, the tray and the OSD on their own. What the app asks of the
//! backend goes to stderr.

use asm_base::Value;
use asm_gui::{Backend, Served};
use std::collections::HashMap;
use std::io::{BufRead, BufReader, Write};
use std::net::TcpListener;
use std::process::ExitCode;
use std::sync::Arc;

const PAGE: &str = r#"<!doctype html><title>demo</title>
<body style="margin:0;background:#16191E;color:#C8C8C8;font:20px sans-serif">
<h1>asm-gui demo</h1><a href="https://example.invalid/">elsewhere</a>
<div id=clip style="width:300px;height:200px;background:#FB4A00">drag me</div>
<script>
clip.onmousedown = () => {
  clip.onmousemove = () => {
    clip.onmousemove = null;
    webkit.messageHandlers.asmDrag.postMessage("file:///tmp/a%20clip.mp4");
  };
};
</script>"#;

struct Demo;

impl Backend for Demo {
    fn start(&self) -> std::io::Result<Served> {
        let listener = TcpListener::bind("127.0.0.1:0")?;
        let origin = format!("http://{}/", listener.local_addr()?);
        std::thread::spawn(move || {
            for mut c in listener.incoming().flatten() {
                let request = BufReader::new(&c).lines().next();
                eprintln!("demo: {:?}", request.and_then(Result::ok).unwrap_or_default());
                let _ = write!(
                    c, "HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: {}\r\n\
                        Connection: close\r\n\r\n{PAGE}", PAGE.len()
                );
            }
        });
        Ok(Served { url: format!("{origin}?t=demo"), origin })
    }
    fn set_start_page(&self, page: &str) {
        eprintln!("demo: page {page}");
    }
    fn call(&self, name: &str, args: Value) -> Result<Value, String> {
        eprintln!("demo: call {name} {}", args.dumps());
        Ok(true.into())
    }
    fn publish(&self, event: &str, data: Value) {
        eprintln!("demo: event {event} {}", data.dumps());
    }
    fn set_pending_import(&self, url: &str) {
        eprintln!("demo: import {url}");
    }
    fn start_statistics(&self) {}
    fn start_shortcuts(&self, _: Box<dyn Fn(&str) + Send + Sync>) {}
    fn stop_shortcuts(&self) {}
    fn edit_shortcuts(&self) {}
    fn theme_colors(&self) -> HashMap<String, String> {
        [
            ("BG_MAIN", "#16191E"), ("BG_CARD", "#1C2026"), ("BG_BUTTON", "#2D363E"),
            ("TEXT_PRIMARY", "#C8C8C8"), ("TEXT_SECONDARY", "#8D96AA"), ("BORDER", "#2A3038"),
            ("COLOR_GAME", "#04C5A8"), ("COLOR_CHAT", "#2791CE"), ("COLOR_MASTER", "#9E9E9E"),
        ]
        .map(|(k, v)| (k.to_string(), v.to_string()))
        .into()
    }
}

fn main() -> ExitCode {
    asm_gui::cli::run(std::env::args().skip(1), |_| Arc::new(Demo))
}
