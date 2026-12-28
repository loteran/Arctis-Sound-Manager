//! [`PulseRunner`] where there is no sound server.

use asm_base::{Cmd, Output, RunError, Runner, Value};
use std::sync::Arc;

/// What can be listed.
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

pub struct PulseRunner(Arc<dyn Runner>);

impl PulseRunner {
    pub fn new(inner: Arc<dyn Runner>) -> Self {
        PulseRunner(inner)
    }

    pub fn query(&self, _: Kind) -> Option<Value> {
        None
    }
}

impl Runner for PulseRunner {
    fn run(&self, cmd: &Cmd) -> Result<Output, RunError> {
        self.0.run(cmd)
    }
    fn look_path(&self, name: &str) -> bool {
        self.0.look_path(name)
    }
}
