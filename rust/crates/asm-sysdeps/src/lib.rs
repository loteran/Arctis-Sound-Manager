//! What ASM needs from the machine: the list of dependencies, how to tell
//! that one is there, and how each distribution installs it.

mod checks;
mod deepfilter;
mod dialog;
mod distro;
mod shell;
mod system;
#[cfg(test)]
mod tests;

pub use checks::{CHECKS, CLIP_CHECKS, Check, CheckResult, Scope, Severity, failing};
pub use dialog::{Dialog, Installer, Msg, Row, View, skip_marker_matches, skip_marker_path, write_skip_marker};
pub use distro::PackageManager;
pub use shell::{shlex_join, shlex_quote};
pub use system::{System, openh264_encodes};
