//! What the GUI process needs of the server behind the window's pages.

use asm_base::Value;
use std::collections::HashMap;
use std::sync::Arc;

/// What the whole process uses: one connection to PipeWire, one to
/// PulseAudio.
#[derive(Clone)]
pub struct Shared {
    pub tools: Arc<asm_pw::Tools>,
    pub services: Arc<asm_svc::Controller>,
}

/// Where the front end is served.
#[derive(Clone, Debug)]
pub struct Served {
    /// What the window opens, with the session's token.
    pub url: String,
    /// The prefix (`http://127.0.0.1:<port>/`) of the addresses the window
    /// itself may show; the desktop opens all others.
    pub origin: String,
}

/// The front end's server. Every method may be called from any thread.
pub trait Backend: Send + Sync {
    /// Listens on 127.0.0.1 and follows the daemon for the pages.
    fn start(&self) -> std::io::Result<Served>;
    /// The page a window opens with, instead of Home.
    fn set_start_page(&self, page: &str);
    /// Runs one of the pages' API calls, to its end.
    fn call(&self, name: &str, args: Value) -> Result<Value, String>;
    /// Sends an event to the open pages.
    fn publish(&self, event: &str, data: Value);
    /// Keeps an `arctis-asm://` link for a page that has yet to load.
    fn set_pending_import(&self, url: &str);
    /// Sends the anonymous statistics once a day, if the user agreed to that.
    fn start_statistics(&self);
    /// Takes the shortcuts that switch devices; `notify` shows a text to the
    /// user.
    fn start_shortcuts(&self, notify: Box<dyn Fn(&str) + Send + Sync>);
    /// Gives them back.
    fn stop_shortcuts(&self);
    /// Opens their dialog, in the page there is or the next.
    fn edit_shortcuts(&self);
    /// The chosen theme, every key set.
    fn theme_colors(&self) -> HashMap<String, String>;
}
