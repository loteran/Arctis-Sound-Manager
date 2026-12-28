//! Noticing that the program was upgraded while it runs, and restarting on
//! the new code: same process, same arguments.

use asm_base::{Cmd, Runner};
use std::os::unix::fs::MetadataExt;
use std::os::unix::process::CommandExt;
use std::path::PathBuf;

/// Tells a replaced file from the one that was there.
type Stamp = (u64, i64, i64);

pub struct Program {
    /// Resolved at the start: later the kernel's link says "(deleted)".
    exe: PathBuf,
    /// None: the file as it was cannot be told, so nothing is an upgrade.
    stamp: Option<Stamp>,
}

impl Program {
    pub fn current() -> Program {
        Program::at(std::env::current_exe().unwrap_or_default())
    }

    fn at(exe: PathBuf) -> Program {
        let mut p = Program { exe, stamp: None };
        p.stamp = p.on_disk();
        p
    }

    fn on_disk(&self) -> Option<Stamp> {
        self.exe.metadata().ok().map(|m| (m.ino(), m.mtime(), m.mtime_nsec()))
    }

    /// The version now on disk when the file was replaced by a working one.
    pub fn upgraded(&self, runner: &dyn Runner) -> Option<String> {
        let now = self.on_disk()?;
        if self.stamp? == now {
            return None;
        }
        let ask = Cmd::new(&[self.exe.to_str()?, "--version"]).timeout(5.0);
        let version = runner.run(&ask).ok().filter(|o| o.ok())?.out().trim().to_string();
        // A build without a version is somebody's work in progress.
        (!version.is_empty() && version != "dev").then_some(version)
    }

    /// Becomes the program now on disk; returns only when that fails.
    pub fn restart(&self, env: Option<(&str, &str)>) -> std::io::Error {
        let mut args = std::env::args_os();
        let name = args.next().unwrap_or_else(|| self.exe.clone().into());
        std::process::Command::new(&self.exe).arg0(name).args(args).envs(env).exec()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use asm_base::ExecRunner;

    #[test]
    fn notices_a_working_replacement() {
        let dir = tempfile::tempdir().unwrap();
        let exe = dir.path().join("asm-gui");
        let install = |text: &str| {
            use std::os::unix::fs::PermissionsExt;
            let new = dir.path().join("new");
            std::fs::write(&new, format!("#!/bin/sh\n{text}\n")).unwrap();
            std::fs::set_permissions(&new, std::fs::Permissions::from_mode(0o755)).unwrap();
            std::fs::rename(&new, &exe).unwrap();
        };
        install("echo 1.0");
        let p = Program::at(exe.clone());
        assert_eq!(p.upgraded(&ExecRunner), None);
        for (text, want) in [
            ("echo dev", None), ("exit 1", None), ("true", None), ("echo 2.0", Some("2.0")),
            ("echo 1.0", Some("1.0")),
        ] {
            install(text);
            assert_eq!(p.upgraded(&ExecRunner).as_deref(), want, "{text}");
        }
        std::fs::remove_file(&exe).unwrap();
        assert_eq!(p.upgraded(&ExecRunner), None);
    }
}
