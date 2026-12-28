//! The PipeWire graph, followed in-process. macOS has no PipeWire: there
//! [`Live`] is a graph that is never reached, so callers find nothing to act on.

#[cfg(target_os = "linux")]
mod linux;
#[cfg(target_os = "linux")]
pub use linux::Live;

#[cfg(not(target_os = "linux"))]
mod absent;
#[cfg(not(target_os = "linux"))]
pub use absent::Live;

/// The graph as `pw-dump` lists it, by ascending id. Cheap to clone.
pub type Dump = Vec<std::sync::Arc<asm_base::Value>>;
