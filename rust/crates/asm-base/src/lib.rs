//! What every ASM crate shares: a JSON value with Python's semantics, the
//! Python text conversions whose bytes matter, logging, running commands,
//! the clock, single-instance pid files and the data directories.

pub mod assets;
pub mod logging;
pub mod pyfmt;
pub mod run;
pub mod singleton;
pub mod value;

pub use run::{Clock, Cmd, ExecRunner, Output, RealClock, RunError, Runner};
pub use value::{Dict, Value};

/// The version every binary reports (the workspace version).
pub const VERSION: &str = env!("CARGO_PKG_VERSION");
