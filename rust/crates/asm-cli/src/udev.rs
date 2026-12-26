//! Installing the udev rules, as root where it takes that, and on the host
//! when ASM runs in a container.

use crate::cli::{Cli, Done, Halt, OnFile};
use asm_base::RunError;
use asm_bugreport::{os_error, os_error_with_path};
use asm_sysdeps::shlex_join;
use std::ffi::CString;
use std::io::Write;
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use tempfile::NamedTempFile;

const UACCESS_RULES: &str = "70-steelseries-arctis-uaccess.rules";

const POWER_ON: &str = "for d in /sys/bus/usb/devices/*/; do \
                        v=$(cat \"$d/idVendor\" 2>/dev/null); \
                        [ \"$v\" = 1038 ] && echo on > \"$d/power/control\" 2>/dev/null; \
                        true; done";

fn words(argv: &[&str]) -> Vec<String> {
    argv.iter().map(|a| a.to_string()).collect()
}

fn reload_commands() -> Vec<Vec<String>> {
    vec![
        words(&["udevadm", "control", "--reload-rules"]),
        words(&["udevadm", "trigger", "--action=add", "--subsystem-match=usb"]),
        words(&["sh", "-c", POWER_ON]),
    ]
}

fn install_command(from: &Path, to: &str) -> Vec<String> {
    words(&["install", "-m", "644", &from.to_string_lossy(), to])
}

/// Whether this user may write to a file or directory.
pub fn access(path: &Path, how: libc::c_int) -> bool {
    let Ok(path) = CString::new(path.as_os_str().as_bytes()) else { return false };
    // SAFETY: the path is a valid C string that outlives the call.
    unsafe { libc::access(path.as_ptr(), how) == 0 }
}

/// The companion file, next to the rules.
fn uaccess_path(rules_path: &str) -> String {
    Path::new(rules_path).with_file_name(UACCESS_RULES).to_string_lossy().into_owned()
}

/// A script that stops at the first command that fails. Gone when dropped.
fn script(dir: &Path, commands: &[Vec<String>]) -> Done<NamedTempFile> {
    let write = || {
        let mut file = tempfile::Builder::new().prefix("asm-udev-").suffix(".sh").tempfile_in(dir)?;
        writeln!(file, "#!/bin/sh\nset -e")?;
        for command in commands {
            writeln!(file, "{}", shlex_join(command))?;
        }
        file.as_file().set_permissions(std::fs::Permissions::from_mode(0o755))?;
        Ok(file)
    };
    write().on(dir)
}

/// Runs a script from a closed file: the kernel refuses one still open for
/// writing.
fn closed(script: NamedTempFile) -> (String, tempfile::TempPath) {
    let path = script.into_temp_path();
    (path.to_string_lossy().into_owned(), path)
}

fn crash(e: RunError) -> Halt {
    Halt::Crash(match e {
        RunError::NotFound(program) => {
            os_error_with_path(&std::io::Error::from_raw_os_error(libc::ENOENT), &program)
        }
        e => format!("OSError: {e}"),
    })
}

impl Cli {
    /// The programs that may give root rights here, best first.
    fn elevators(&self) -> Vec<&'static str> {
        let desktop = self.env("XDG_CURRENT_DESKTOP").to_lowercase();
        let mut graphical = Vec::new();
        if desktop.contains("kde") {
            graphical.extend(["kdesu", "kdesudo"]);
        } else if desktop.contains("lxqt") {
            graphical.push("lxqt-sudo");
        }
        graphical.push("pkexec");
        match (self.stdin_is_terminal, self.is_graphical()) {
            (true, _) => [vec!["sudo"], graphical].concat(),
            (false, true) => graphical,
            (false, false) => vec!["sudo"],
        }
    }

    fn is_graphical(&self) -> bool {
        ["DISPLAY", "WAYLAND_DISPLAY"].iter().any(|k| !self.env(k).is_empty())
    }

    fn run_as_root(&self, commands: &[Vec<String>]) -> Done<i32> {
        let (path, _script) = closed(script(&self.temp_dir, commands)?);
        for elevator in self.elevators() {
            let Some(program) = (self.which)(elevator) else { continue };
            match (self.interactive)(&[program, path.clone()], None) {
                Ok(0) => return Ok(0),
                Ok(code) => self.say(format!("{elevator} failed with code {code}.")),
                Err(RunError::NotFound(_)) => {}
                Err(e) => return Err(crash(e)),
            }
        }
        self.say("No working privilege escalation tool found.");
        if !self.stdin_is_terminal && !self.is_graphical() {
            self.say(
                "Hint: configure sudoers NOPASSWD or run manually: sudo asm-cli udev write-rules --force --reload",
            );
        }
        Ok(250)
    }

    pub fn write_rules(&self, rules_path: &str, create_dirs: bool, force: bool, reload: bool) -> Done<i32> {
        if self.container().is_some() {
            return self.write_rules_on_host(rules_path, force, reload);
        }
        self.say("Writing udev rules...");
        let path = Path::new(rules_path);
        if path.is_dir() {
            self.say(format!("Cannot write to directory {rules_path}\nPlease specify a file."));
            return Ok(1);
        }
        let parent = path.parent().filter(|p| !p.as_os_str().is_empty()).unwrap_or(Path::new("."));
        if create_dirs {
            std::fs::create_dir_all(parent).on(parent)?;
        }
        if !parent.exists() {
            self.say(format!("Cannot write to {rules_path}\nParent directory does not exist."));
            return Ok(2);
        }
        let as_root = !(self.may)(if path.exists() { path } else { parent }, libc::W_OK);
        if as_root {
            self.say(format!("User can't write to {rules_path}. Elevating privileges (pkexec or sudo)..."));
        }
        if !force && path.exists() {
            self.say(format!("File {rules_path} already exists.\nTo overwrite add option --force."));
            return Ok(3);
        }
        let companion = uaccess_path(rules_path);
        let files = [(rules_path, false), (companion.as_str(), true)];
        if !as_root {
            for (path, uaccess) in files {
                let path = Path::new(path);
                std::fs::write(path, self.rules(&self.device_dirs, uaccess)? + "\n").on(path)?;
            }
            return if reload { self.reload_rules() } else { Ok(0) };
        }
        let mut commands = Vec::new();
        let mut written = Vec::new();
        for (path, uaccess) in files {
            let text = self.rules(&self.device_dirs, uaccess)?;
            let write = || {
                let mut file =
                    tempfile::Builder::new().prefix("tmp").suffix(".rules").tempfile_in(&self.temp_dir)?;
                writeln!(file, "{text}")?;
                Ok(file)
            };
            let file = write().on(&self.temp_dir)?;
            commands.push(install_command(file.path(), path));
            written.push(file);
        }
        if reload {
            self.say("Bundling write + reload in a single elevated call...");
            commands.extend(reload_commands());
        }
        self.run_as_root(&commands)
    }

    pub fn reload_rules(&self) -> Done<i32> {
        self.say("Reloading udev rules...");
        if self.container().is_some() {
            let fallback = self.rules_paths.first().map_or("", String::as_str);
            let Some((prefix, stage)) = self.host_access(fallback) else { return Ok(1) };
            if self.run_on_host(&prefix, &stage, &reload_commands())? {
                return Ok(0);
            }
            self.say("Host-side reload failed (exit code 1).");
            self.explain_rules_by_hand(fallback);
            return Ok(1);
        }
        if self.euid != 0 {
            self.say("Bundling reload + trigger in a single elevated call...");
            return self.run_as_root(&reload_commands());
        }
        for command in reload_commands() {
            match (self.interactive)(&command, Some(30.0)) {
                Ok(0) => {}
                Ok(code) => {
                    self.say(format!("- Command failed with code {code}!"));
                    return Ok(code);
                }
                Err(RunError::Timeout(_)) => {
                    self.say(format!("- Command timed out: {}", command.join(" ")));
                }
                Err(e) => return Err(crash(e)),
            }
        }
        Ok(0)
    }

    /// What to put before a command to run it on the host, and a directory
    /// both sides see. Without them, says what to do by hand.
    fn host_access(&self, rules_path: &str) -> Option<(Vec<String>, PathBuf)> {
        let prefix = asm_svc::host_exec(true, &self.which);
        let stage = self.home.join(".cache/arctis-sound-manager");
        let made = prefix.is_some().then(|| std::fs::create_dir_all(&stage));
        if let Some(Err(e)) = &made {
            self.say(format!("Cannot create staging directory {}: {}", stage.display(), os_error(e)));
        }
        if let (Some(prefix), Some(Ok(()))) = (prefix, made) {
            return Some((prefix, stage));
        }
        self.explain_rules_by_hand(rules_path);
        None
    }

    /// Whether the commands ran, as root, on the host.
    fn run_on_host(&self, prefix: &[String], stage: &Path, commands: &[Vec<String>]) -> Done<bool> {
        let (path, _script) = closed(script(stage, commands)?);
        Ok(["sudo", "pkexec"].iter().any(|elevator| {
            let argv = [prefix, &[elevator.to_string(), path.clone()]].concat();
            (self.interactive)(&argv, Some(60.0)) == Ok(0)
        }))
    }

    fn write_rules_on_host(&self, rules_path: &str, force: bool, reload: bool) -> Done<i32> {
        if !force && let Some(prefix) = asm_svc::host_exec(true, &self.which) {
            let test = [prefix, words(&["test", "-f", rules_path])].concat();
            if (self.interactive)(&test, Some(5.0)) == Ok(0) {
                self.say(format!(
                    "File {rules_path} already exists on the host.\nTo overwrite add option --force."
                ));
                return Ok(3);
            }
        }
        let Some((prefix, stage)) = self.host_access(rules_path) else { return Ok(1) };
        let staged =
            [stage.join("91-steelseries-arctis.rules.staged"), stage.join(format!("{UACCESS_RULES}.staged"))];
        let mut commands = vec![
            install_command(&staged[0], rules_path),
            install_command(&staged[1], &uaccess_path(rules_path)),
        ];
        if reload {
            commands.extend(reload_commands());
        }
        let install = || {
            for (path, uaccess) in staged.iter().zip([false, true]) {
                std::fs::write(path, self.rules(&self.device_dirs, uaccess)? + "\n").on(path)?;
            }
            self.say("Installing udev rules on the host...");
            self.run_on_host(&prefix, &stage, &commands)
        };
        let installed = install();
        for path in &staged {
            // Not there when writing failed.
            let _ = std::fs::remove_file(path);
        }
        if installed? {
            self.say(format!("Rules installed on the host at {rules_path}."));
            return Ok(0);
        }
        self.say("Host-side install failed (exit code 1).");
        self.explain_rules_by_hand(rules_path);
        Ok(1)
    }

    fn explain_rules_by_hand(&self, rules_path: &str) {
        let name = Some(self.env("CONTAINER_ID")).filter(|n| !n.is_empty());
        let name = name.unwrap_or("<container-name>".into());
        let bar = "=".repeat(70);
        let companion = uaccess_path(rules_path);
        self.say(format!(
            "
{bar}
Could not install the udev rules automatically.
ASM is running inside a container, and udev rules only take effect
once installed on the HOST. Run this in a terminal on the HOST
(not inside the container):

  distrobox enter {name} -- asm-cli udev dump-rules \\
      | sudo tee {rules_path} >/dev/null
  distrobox enter {name} -- asm-cli udev dump-rules --uaccess \\
      | sudo tee {companion} >/dev/null
  sudo udevadm control --reload-rules
  sudo udevadm trigger --action=add --subsystem-match=usb

Then unplug and replug the headset.
{bar}"
        ));
    }
}
