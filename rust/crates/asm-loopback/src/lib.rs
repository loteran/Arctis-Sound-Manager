//! The Arctis virtual sinks: one pw-loopback process per channel, the sweep
//! for the ones a crashed daemon left behind, and what is done around
//! (re)creating them.

mod host;
mod manager;
mod ops;
mod orphan;
mod socket;
mod spec;

pub use host::*;
pub use manager::*;
pub use ops::*;
pub use orphan::*;
pub use socket::*;
pub use spec::*;
