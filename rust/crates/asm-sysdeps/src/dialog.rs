//! The dialog that lists what is missing and installs it, without its
//! widgets.

use crate::shell::shlex_join;
use crate::{Check, CheckResult, Scope, Severity, System, failing};
use asm_base::{Dict, Value, dict, pyfmt};
use std::io;
use std::path::{Path, PathBuf};

/// Shown while everything is being installed.
const ALL: &str = "all missing deps";

/// A piece of text for the user.
#[derive(Clone, Debug, PartialEq)]
pub enum Msg {
    /// A key of the "ui" section, and what to put in it.
    Key(&'static str, Vec<(&'static str, String)>),
    /// A key with a plural.
    Count(&'static str, usize),
    /// Not translated.
    Text(String),
}

impl Msg {
    fn key(key: &'static str) -> Msg {
        Msg::Key(key, Vec::new())
    }

    pub fn to_value(&self) -> Value {
        Value::Dict(match self {
            Msg::Key(key, args) if args.is_empty() => dict! {"key" => *key},
            Msg::Key(key, args) => {
                let args: Dict = args.iter().map(|(k, v)| (k.to_string(), v.into())).collect();
                dict! {"key" => *key, "args" => args}
            }
            Msg::Count(key, count) => dict! {"key" => *key, "count" => *count as i64},
            Msg::Text(text) => dict! {"text" => text},
        })
    }
}

/// Whether a command runs as the user, not as root.
fn is_user_run(argv: &[String]) -> bool {
    match argv.first().map(String::as_str) {
        Some("asm-setup" | "asm-cli" | "systemctl") => true,
        // Restarts the user's own services.
        Some("sh") => argv.last().is_some_and(|script| script.starts_with("dinitctl ")),
        _ => false,
    }
}

/// One installation for each package manager, so that the password is asked
/// for once; scripts first.
fn batch(commands: Vec<Vec<String>>) -> Vec<Vec<String>> {
    let (mut batches, packages): (Vec<_>, Vec<_>) = commands.into_iter().partition(|argv| argv[0] == "bash");
    let scripts = batches.len();
    for argv in packages {
        // "dnf install -y", then the packages.
        let start = argv.len().min(3);
        match batches[scripts..].iter_mut().find(|b| b[..start] == argv[..start]) {
            Some(batch) => batch.extend_from_slice(&argv[start..]),
            None => batches.push(argv),
        }
    }
    batches
}

pub fn skip_marker_path(home: &Path) -> PathBuf {
    home.join(".config/arctis_manager/.skip_deps_check")
}

/// Whether the user does not want the dialog with this version.
pub fn skip_marker_matches(path: &Path, version: &str) -> bool {
    std::fs::read_to_string(path).is_ok_and(|text| pyfmt::strip(&text) == version)
}

pub fn write_skip_marker(path: &Path, version: &str) -> io::Result<()> {
    if let Some(dir) = path.parent() {
        std::fs::create_dir_all(dir)?;
    }
    std::fs::write(path, version)
}

/// A failed check as the dialog shows it.
pub struct Row {
    pub check: &'static Check,
    /// None when there is no button.
    pub argv: Option<Vec<String>>,
    /// Shown instead of the button.
    pub no_path: Option<Msg>,
    /// The script that sets ASM up on an immutable host.
    pub immutable_script: Option<&'static str>,
    /// What "Copy cmd" copies.
    pub copy_line: Option<String>,
}

impl Row {
    fn action(&self) -> Option<&'static str> {
        self.argv.as_ref().map(|a| if is_user_run(a) { "run" } else { "install" })
    }

    fn to_value(&self) -> Value {
        let mut row = dict! {
            "name" => self.check.name,
            "severity" => self.check.severity.as_str(),
            "feature" => self.check.feature,
            "scope" => self.check.scope.as_str(),
            "argv" => self.argv.clone(),
            "copy_line" => self.copy_line.clone().unwrap_or_default(),
            "copy_enabled" => self.copy_line.is_some(),
        };
        let mut add = |key: &str, value: Option<Value>| {
            if let Some(value) = value {
                row.insert(key.into(), value);
            }
        };
        add("user_action", Some(self.check.user_action).filter(|a| !a.is_empty()).map(Value::from));
        add("action", self.action().map(Value::from));
        add("no_path", self.no_path.as_ref().map(Msg::to_value));
        add("immutable_script", self.immutable_script.map(Value::from));
        Value::Dict(row)
    }
}

/// The whole dialog.
pub struct View {
    pub distro: String,
    pub in_container: bool,
    pub host_distro: Option<String>,
    pub sub: Msg,
    /// The worst first; empty when nothing is missing.
    pub rows: Vec<Row>,
    pub install_all_enabled: bool,
    pub status: Msg,
}

impl View {
    /// What the page expects.
    pub fn to_value(&self) -> Value {
        Value::Dict(dict! {
            "distro" => &self.distro,
            "in_container" => self.in_container,
            "host_distro" => self.host_distro.clone().unwrap_or_default(),
            "sub" => self.sub.to_value(),
            "rows" => Value::List(self.rows.iter().map(Row::to_value).collect()),
            "all_pass" => self.rows.is_empty(),
            "install_all_enabled" => self.install_all_enabled,
            "status" => self.status.to_value(),
        })
    }
}

impl System {
    /// Whether to open the dialog at the start.
    pub fn should_show_dialog(&self, skip_marker: &Path, version: &str) -> bool {
        !skip_marker_matches(skip_marker, version)
            && !failing(&self.run_all_checks(), Severity::Degraded).is_empty()
    }

    /// The script for the host when it is one that takes no packages.
    fn immutable_host_script(&self, host_distro: Option<&str>) -> Option<&'static str> {
        self.host_is_immutable().then_some(match host_distro {
            Some("bazzite") => "bazzite.sh",
            Some("steamos") => "steamos.sh",
            _ => "silverblue.sh",
        })
    }

    fn row(&self, check: &'static Check, host_distro: Option<&str>) -> Row {
        let argv = self.install_command_for(check);
        let row = Row { check, argv: None, no_path: None, immutable_script: None, copy_line: None };
        let Some(argv) = argv else {
            return Row { no_path: Some(Msg::key("no_install_path")), ..row };
        };
        let on_host = check.scope == Scope::Host && !is_user_run(&argv) && self.running_in_container();
        if let Some(script) = self.immutable_host_script(host_distro).filter(|_| on_host) {
            let host = host_distro.unwrap_or("?").to_string();
            return Row {
                no_path: Some(Msg::Key("sysdeps_immutable_host", vec![("host", host), ("script", script.into())])),
                immutable_script: Some(script),
                copy_line: Some(format!(
                    "bash <(curl -fsSL https://raw.githubusercontent.com/loteran/Arctis-Sound-Manager/\
                     main/scripts/distrobox/{script})"
                )),
                ..row
            };
        }
        let command = shlex_join(&argv);
        let line = match (is_user_run(&argv), on_host) {
            (true, _) => command,
            (false, true) => format!("distrobox-host-exec sudo {command}"),
            (false, false) => format!("sudo {command}"),
        };
        Row { argv: Some(argv), copy_line: Some(line), ..row }
    }

    fn sub_text(&self, host_distro: Option<&str>) -> Msg {
        let distro = self.detect_distro();
        match host_distro {
            _ if !self.running_in_container() => Msg::Key("sysdeps_sub", vec![("distro", distro)]),
            Some(host) => Msg::Key(
                "sysdeps_sub_container",
                vec![("container_distro", distro), ("host_distro", host.into())],
            ),
            None => Msg::Key("sysdeps_sub_container_unknown_host", vec![("container_distro", distro)]),
        }
    }

    /// Checks everything again. The results are what an [`Installer`] works
    /// from; `host_distro` is asked for once for each opening of the dialog.
    pub fn refresh(&self, host_distro: Option<&str>) -> (View, Vec<CheckResult>) {
        self.plugins.reset_host_cache();
        let results = self.run_all_checks();
        let mut bad = failing(&results, Severity::Degraded);
        bad.sort_by_key(|r| std::cmp::Reverse(r.check.severity));
        let view = View {
            distro: self.detect_distro(),
            in_container: self.running_in_container(),
            host_distro: host_distro.map(String::from),
            sub: self.sub_text(host_distro),
            rows: bad.iter().map(|r| self.row(r.check, host_distro)).collect(),
            install_all_enabled: bad
                .iter()
                .any(|r| r.check.scope == Scope::Container && self.install_command_for(r.check).is_some()),
            status: match bad.len() {
                0 => Msg::key("all_checks_pass"),
                n => Msg::Count("issue_count", n),
            },
        };
        (view, results)
    }
}

/// The dialog, as an [`Installer`] sees it.
pub trait Dialog {
    fn status(&self, parts: Vec<Msg>);
    fn busy(&self, busy: bool);
    /// Runs a command that asks for the password; its output and exit code.
    fn elevate(&self, argv: &[String]) -> (String, i32);
    /// Runs commands as the user.
    fn user(&self, commands: &[Vec<String>]);
    /// Everything is over: check again.
    fn refresh(&self);
}

pub struct Installer<'a> {
    pub system: &'a System,
    pub host_distro: Option<&'a str>,
    pub dialog: &'a dyn Dialog,
}

/// What a package manager says when its list of packages is too old for the
/// mirror.
fn is_mirror_error(output: &str) -> bool {
    output.lines().any(|line| {
        let line = line.to_lowercase();
        let then = |a, b| line.split_once(a).is_some_and(|(_, rest)| rest.contains(b));
        ["returned error: 404", "failed to retrieve", "echec de recuperation"].iter().any(|t| line.contains(t))
            || then("erreur", "recuperation")
            || line.split_once("transaction").is_some_and(|(_, rest)| {
                rest.split_once("failed").is_some_and(|(_, rest)| rest.contains("retrieve"))
            })
    })
}

/// Several commands become one, for one password.
fn elevated_argv(mut prefix: Vec<String>, commands: &[Vec<String>]) -> Vec<String> {
    match commands {
        [command] => prefix.extend_from_slice(command),
        _ => {
            let script: Vec<_> = commands.iter().map(|c| shlex_join(c)).collect();
            prefix.extend(["sh".into(), "-c".into(), script.join(" && ")]);
        }
    }
    prefix
}

impl Installer<'_> {
    pub fn install_one(&self, check: &Check) {
        let Some(argv) = self.system.install_command_for(check) else {
            let text = format!("No automatic install path for '{}' on this distro.", check.name);
            return self.dialog.status(vec![Msg::Text(text)]);
        };
        let (user, elevated) = if is_user_run(&argv) { (vec![argv], vec![]) } else { (vec![], vec![argv]) };
        self.run(&[(elevated, check.scope == Scope::Host)], &user, check.name);
    }

    /// Installs what the last refresh found missing.
    pub fn install_all(&self, results: &[CheckResult]) {
        let system = self.system;
        let in_container = system.running_in_container();
        let (mut user, mut host, mut container) = (Vec::new(), Vec::new(), Vec::new());
        let (mut no_path, mut blocked) = (Vec::new(), Vec::new());
        for CheckResult { check, .. } in failing(results, Severity::Degraded) {
            match system.install_command_for(check) {
                None => no_path.push(check.name),
                Some(argv) if is_user_run(&argv) => user.push(argv),
                Some(argv) if in_container && check.scope == Scope::Container => container.push(argv),
                Some(_) if in_container && system.immutable_host_script(self.host_distro).is_some() => {
                    blocked.push(check.name)
                }
                Some(argv) => host.push(argv),
            }
        }
        let mut notices = Vec::new();
        if !no_path.is_empty() {
            notices.push(Msg::Key("sysdeps_no_path_for", vec![("names", no_path.join(", "))]));
        }
        if !blocked.is_empty() {
            let distro = self.host_distro.unwrap_or("?").to_string();
            notices.push(Msg::Key("sysdeps_immutable_blocked", vec![("host", distro), ("names", blocked.join(", "))]));
        }
        if !notices.is_empty() {
            self.dialog.status(notices);
        }
        let steps: Vec<_> =
            [(batch(container), false), (batch(host), true)].into_iter().filter(|(c, _)| !c.is_empty()).collect();
        if !steps.is_empty() || !user.is_empty() {
            self.run(&steps, &user, ALL);
        }
    }

    /// Runs each step's commands as root, on the host or here, then the
    /// user's. Stops at the first step that fails.
    fn run(&self, steps: &[(Vec<Vec<String>>, bool)], user: &[Vec<String>], what: &str) {
        let mut started = false;
        for (commands, on_host) in steps.iter().filter(|(c, _)| !c.is_empty()) {
            let prefix = match self.elevation(*on_host) {
                Ok(prefix) => prefix,
                Err(key) => {
                    self.dialog.status(vec![Msg::key(key)]);
                    if started {
                        self.finish();
                    }
                    return;
                }
            };
            started = true;
            if let Err(text) = self.run_elevated(prefix, commands, what) {
                self.dialog.status(vec![Msg::Text(text)]);
                return self.finish();
            }
        }
        if !started {
            self.installing(what);
        }
        if !user.is_empty() {
            self.dialog.user(user);
        }
        self.finish();
    }

    fn installing(&self, what: &str) {
        self.dialog.busy(true);
        self.dialog.status(vec![Msg::Text(format!("Installing: {what}…"))]);
    }

    fn finish(&self) {
        self.dialog.busy(false);
        self.dialog.refresh();
    }

    /// What to put before a command to run it as root; the message to show
    /// when there is nothing.
    fn elevation(&self, on_host: bool) -> Result<Vec<String>, &'static str> {
        let system = self.system;
        if system.running_in_container() {
            if !on_host {
                return Ok(vec!["sudo".into(), "-n".into()]);
            }
            let mut prefix = system.plugins.host_exec().ok_or("sysdeps_container_no_host")?;
            prefix.push("pkexec".into());
            return Ok(prefix);
        }
        if system.has("pkexec") { Ok(vec!["pkexec".into()]) } else { Err("sysdeps_no_pkexec") }
    }

    fn run_elevated(&self, prefix: Vec<String>, commands: &[Vec<String>], what: &str) -> Result<(), String> {
        self.installing(what);
        let (output, mut code) = self.dialog.elevate(&elevated_argv(prefix.clone(), commands));
        if code != 0 && is_mirror_error(&output) && commands.iter().any(|c| c[0] == "pacman") {
            log::warn!("pacman: the mirror answered 404, refreshing the package databases and trying again");
            let text = "Mirror out of sync (404) — refreshing package databases…";
            self.dialog.status(vec![Msg::Text(text.into())]);
            let refresh = ["pacman", "-Syy", "--noconfirm"].map(String::from).to_vec();
            let retry: Vec<_> = std::iter::once(refresh).chain(commands.iter().cloned()).collect();
            self.installing(what);
            code = self.dialog.elevate(&elevated_argv(prefix, &retry)).1;
        }
        if code == 0 {
            return Ok(());
        }
        Err(format!(
            "Install failed (pkexec exit {code}). Try 'Copy cmd' on individual rows and run them in a terminal."
        ))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::shlex_quote;
    use crate::tests::{list, parity, strings, text};

    #[test]
    fn mirror_errors() {
        for case in list(parity().get("mirror")) {
            let input = text(case.get("in"));
            assert_eq!(Some(is_mirror_error(input)), case.get("out").as_bool(), "{input:?}");
        }
    }

    #[test]
    fn batches_keep_every_package() {
        let argv = |line: &str| line.split(' ').map(String::from).collect::<Vec<_>>();
        let known = list(parity().get("batch")).iter().take(2);
        for case in known {
            let input = list(case.get("in")).iter().map(strings).collect();
            let want: Vec<_> = list(case.get("out")).iter().map(strings).collect();
            assert_eq!(batch(input), want);
        }
        let input = ["pacman -S --noconfirm swh-plugins", "bash -c y", "pacman -S --noconfirm a b"];
        assert_eq!(batch(input.map(argv).to_vec()), [argv("bash -c y"), argv("pacman -S --noconfirm swh-plugins a b")]);
    }

    #[test]
    fn markers() {
        let dir = tempfile::tempdir().unwrap();
        for (i, case) in list(parity().get("marker")).iter().enumerate() {
            let path = dir.path().join(i.to_string());
            if let Some(content) = case.get("content").as_str() {
                std::fs::write(&path, content).unwrap();
            }
            let got = skip_marker_matches(&path, text(case.get("version")));
            assert_eq!(Some(got), case.get("out").as_bool(), "{}", case.dumps());
        }
        let path = skip_marker_path(dir.path());
        write_skip_marker(&path, "1.2.3").unwrap();
        assert!(skip_marker_matches(&path, "1.2.3") && !skip_marker_matches(&path, "1.2.4"));
    }

    #[test]
    fn quoting() {
        let cases = [
            ("", "''"),
            ("abc-1.2/x", "abc-1.2/x"),
            ("a b", "'a b'"),
            ("it's", r#"'it'"'"'s'"#),
            ("$(x)", "'$(x)'"),
            ("ü", "'ü'"),
            ("--user=a,b", "--user=a,b"),
        ];
        for (word, want) in cases {
            assert_eq!(shlex_quote(word), want);
        }
    }
}
