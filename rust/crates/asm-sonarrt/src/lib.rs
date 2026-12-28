//! The running half of Sonar: keeping filter-chain up (or in safe mode),
//! owning the links between the EQ, surround and output stages, and applying
//! changed settings, live where the running chains can take them.
//! The files themselves come from `asm-pwconf`.

mod apply;
mod diff;
mod host;
mod links;
mod plugins;
mod safemode;
mod streammix;

pub use diff::{Controls, diff_filter_conf, diff_hesuvi_controls};
pub use host::GraphHost;
pub use plugins::{LADSPA_DIRS, Plugins};

use asm_base::{VERSION, logging};
use asm_pw::Tools;
use asm_pwconf::Env;
use asm_svc::{Controller, Init, Opts};
use std::collections::HashMap;
use std::sync::Arc;

/// What the runtime asks of the service manager.
pub trait Services: Send + Sync {
    fn restart(&self, opts: Opts, service: &str) -> bool;
    fn start(&self, service: &str) -> bool;
    fn is_active(&self, service: &str) -> bool;
    /// None where the service manager does not count.
    fn nrestarts(&self, service: &str) -> Option<i64>;
    fn init(&self) -> Init;
    /// False under an init system ASM cannot drive.
    fn can_manage(&self) -> bool;
}

impl Services for Controller {
    fn restart(&self, opts: Opts, service: &str) -> bool {
        Controller::restart(self, opts, &[service])
    }
    fn start(&self, service: &str) -> bool {
        Controller::start(self, Opts::default(), &[service])
    }
    fn is_active(&self, service: &str) -> bool {
        Controller::is_active(self, service)
    }
    fn nrestarts(&self, service: &str) -> Option<i64> {
        Controller::nrestarts(self, service)
    }
    fn init(&self) -> Init {
        Controller::init(self)
    }
    fn can_manage(&self) -> bool {
        self.manager_available()
    }
}

/// How far a channel in "auto" mode is on its way to surround.
#[derive(Clone, Copy, Debug, PartialEq)]
enum AutoSpatial {
    Off,
    /// Surround has been playing since then.
    Waiting(f64),
    On,
}

/// One per process that owns the graph. Its user brings `env` up to date
/// (headset, settings) before calling.
pub struct Runtime {
    /// `env.safe_mode` is set while filter-chain runs without our files.
    pub env: Env,
    pub tools: Arc<Tools>,
    services: Arc<dyn Services>,
    /// The `micro_input_source` setting; "" is automatic.
    pub micro_input_source: String,
    version: String,
    /// The local time, for the safe mode marker.
    now: Box<dyn Fn() -> String + Send + Sync>,
    auto_spatial: HashMap<&'static str, AutoSpatial>,
    /// The configured output the Output channel plays elsewhere for.
    output_fallback: Option<String>,
    output_absent_since: Option<f64>,
}

impl Runtime {
    /// `env` should have a [`GraphHost`]. Safe mode outlives the process.
    pub fn new(mut env: Env, tools: Arc<Tools>, services: Arc<dyn Services>) -> Self {
        env.safe_mode = env.safe_mode_marker().exists();
        Runtime {
            env,
            tools,
            services,
            micro_input_source: String::new(),
            version: VERSION.into(),
            now: Box::new(|| logging::timestamp().chars().take(23).collect()),
            auto_spatial: HashMap::new(),
            output_fallback: None,
            output_absent_since: None,
        }
    }
}

#[cfg(test)]
mod tests;
