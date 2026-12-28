//! What every ASM crate shares: a JSON value with Python's semantics, the
//! Python text conversions whose bytes matter, logging, running commands,
//! the clock, single-instance pid files and the data directories.

pub mod activity;
pub mod assets;
pub mod logging;
pub mod pyfmt;
pub mod run;
pub mod singleton;
pub mod value;

pub use run::{Clock, Cmd, ExecRunner, Output, RealClock, RunError, Runner};
pub use value::{Dict, Value};

/// The version every binary reports: `V.R.0.1` is workspace version 0.1.0. The
/// prefix keeps it apart from the Python version's numbers, in bug reports too.
pub const VERSION: &str = concat!("V.R.", env!("CARGO_PKG_VERSION_MAJOR"), ".", env!("CARGO_PKG_VERSION_MINOR"));
