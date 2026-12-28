//! The behaviour watch: ASM checks its own background activity, and notes in
//! a local file what nothing explains. Off unless the setting is on; what the
//! notes come from (asm_base::activity) is there in any case.

mod judge;
mod monitor;
mod report;
mod store;

pub use judge::describe;
pub use monitor::{enabled, start};
pub use report::{behaviour_check, live_line, status_lines, summary_json};
pub use store::{ROLES, Store, format_summary};
