//! The bug report: what the machine and ASM look like, written as Markdown
//! for a GitHub issue, and the crash left by the previous run. Nothing is
//! sent unless [`Machine::submit`] is called.

mod clips;
mod collect;
mod crash;
mod machine;
mod pyerr;
mod redact;
mod report;
mod settings;
mod submit;
#[cfg(test)]
mod tests;
mod usb;

pub mod graph;

pub use collect::owning_package;
pub use machine::Machine;
pub use pyerr::{os_error, os_error_with_path};
pub use report::{Snapshot, SystemInfo};
pub use settings::user_device_dirs;
pub use submit::github_issue_url;
