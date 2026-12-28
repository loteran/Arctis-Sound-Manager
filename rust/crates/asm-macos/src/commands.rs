//! Running commands where the PipeWire tools the shared parts know of are not
//! installed; not even one of that name (a pactl of Homebrew's) is ASM's to
//! call.

use asm_base::{Cmd, ExecRunner, Output, RunError, Runner};

/// Runs asm-cli and what is given with its full path.
pub struct OwnCommands;

fn ours(program: &str) -> bool {
    program.starts_with('/') || program == "asm-cli"
}

impl Runner for OwnCommands {
    fn run(&self, cmd: &Cmd) -> Result<Output, RunError> {
        match cmd.argv.first() {
            Some(program) if ours(program) => ExecRunner.run(cmd),
            program => Err(RunError::NotFound(program.cloned().unwrap_or_default())),
        }
    }
    fn look_path(&self, name: &str) -> bool {
        ours(name) && ExecRunner.look_path(name)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_ours_run() {
        assert!(OwnCommands.run(&Cmd::new(&["/bin/echo"])).is_ok_and(|o| o.ok()));
        assert!(matches!(OwnCommands.run(&Cmd::new(&["echo"])), Err(RunError::NotFound(_))));
        assert!(!OwnCommands.look_path("ls"));
    }
}
