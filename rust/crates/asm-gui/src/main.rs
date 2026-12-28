//! asm-gui: the tray, the OSD and the window of Arctis Sound Manager, one
//! instance per session. See `asm-gui --help`.

use asm_base::Value;
use asm_gui::{Backend, Served, Shared};
use asm_guiserver::Server;
use std::collections::HashMap;
use std::io;
use std::process::ExitCode;
use std::sync::Arc;

struct Pages(Server);

impl Backend for Pages {
    fn start(&self) -> io::Result<Served> {
        self.0.start().map(|s| Served { url: s.url, origin: s.origin })
    }
    fn set_start_page(&self, page: &str) {
        self.0.set_start_page(page);
    }
    fn call(&self, name: &str, args: Value) -> Result<Value, String> {
        self.0.call(name, args)
    }
    fn publish(&self, event: &str, data: Value) {
        self.0.publish(event, data);
    }
    fn set_pending_import(&self, url: &str) {
        self.0.set_pending_import(url);
    }
    fn start_statistics(&self) {
        self.0.start_statistics();
    }
    fn start_shortcuts(&self, notify: Box<dyn Fn(&str) + Send + Sync>) {
        self.0.start_shortcuts(notify);
    }
    fn stop_shortcuts(&self) {
        self.0.stop_shortcuts();
    }
    fn edit_shortcuts(&self) {
        self.0.edit_shortcuts();
    }
    fn theme_colors(&self) -> HashMap<String, String> {
        self.0.theme_colors()
    }
}

fn pages(shared: &Shared) -> Arc<dyn Backend> {
    let game_name = asm_gamepresets::game_name(shared.tools.clone());
    Arc::new(Pages(Server::new(shared.tools.clone(), shared.services.clone(), game_name)))
}

fn main() -> ExitCode {
    asm_gui::cli::run(std::env::args().skip(1), pages)
}
