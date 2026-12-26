//! The OSD on GNOME, which lets no window float over others on Wayland: the
//! GNOME Shell extension shipped with ASM draws it, asked over D-Bus.

use super::style::Style;
use asm_base::{Cmd, RunError, Runner, Value, pyfmt};
use regex::Regex;
use std::path::PathBuf;
use zbus::blocking::Connection;

const EXTENSION: &str = "asm-chatmix-osd@loteran.github.com";
const BUS: &str = "name.giacomofurlan.ArctisManager.Next.ChatMixOsd";
const PATH: &str = "/name/giacomofurlan/ArctisManager/Next/ChatMixOsd";

pub fn is_gnome_session() -> bool {
    std::env::var("XDG_CURRENT_DESKTOP").is_ok_and(|d| d.to_lowercase().contains("gnome"))
}

/// Asks the extension to show the bar; silent when it is not running.
pub fn show(conn: &Connection, style: &Style, value: i64) {
    let mut state = style.to_dict();
    state.insert("position".into(), value.into());
    let running = conn
        .call_method(
            Some("org.freedesktop.DBus"), "/org/freedesktop/DBus", Some("org.freedesktop.DBus"),
            "NameHasOwner", &BUS,
        )
        .and_then(|m| m.body().deserialize::<bool>());
    if !running.unwrap_or(false) {
        return;
    }
    let sent = zbus::blocking::Proxy::new(conn, BUS, PATH, BUS)
        .and_then(|p| p.call_noreply("Show", &Value::Dict(state).dumps()));
    if let Err(e) = sent {
        log::debug!("GNOME OSD: {e}");
    }
}

fn env_dir(var: &str, under_home: &str) -> PathBuf {
    match std::env::var_os(var).filter(|v| !v.is_empty()) {
        Some(d) => d.into(),
        None => asm_base::assets::home().join(under_home),
    }
}

fn installed() -> bool {
    let system = std::env::var("XDG_DATA_DIRS").unwrap_or_default();
    let system = if system.is_empty() { "/usr/local/share:/usr/share" } else { &system };
    std::iter::once(env_dir("XDG_DATA_HOME", ".local/share"))
        .chain(system.split(':').filter(|d| !d.is_empty()).map(PathBuf::from))
        .any(|d| d.join("gnome-shell/extensions").join(EXTENSION).is_dir())
}

/// What gsettings prints for a string list: `@as []` or `['a', 'b']`.
fn parse_strv(raw: &str) -> Vec<String> {
    let item = Regex::new(r#"'((?:[^'\\]|\\.)*)'|"((?:[^"\\]|\\.)*)""#).expect("valid regex");
    let escape = Regex::new(r"\\(.)").expect("valid regex");
    item.captures_iter(raw)
        .filter_map(|c| c.get(1).or(c.get(2)))
        .map(|m| escape.replace_all(m.as_str(), "$1").into_owned())
        .collect()
}

/// Enables the extension the first time ASM runs on GNOME. Only once: a user
/// who disables it later is not overruled.
pub fn enable_extension_once(runner: &dyn Runner) {
    let marker = env_dir("XDG_STATE_HOME", ".local/state")
        .join("arctis-sound-manager/gnome-chatmix-osd-enabled");
    if !is_gnome_session() || !installed() || marker.exists() {
        return;
    }
    if let Err(e) = enable(runner) {
        log::info!("Could not enable the GNOME ChatMix OSD extension: {e}");
        return;
    }
    if let Some(d) = marker.parent() {
        let _ = std::fs::create_dir_all(d);
    }
    let _ = std::fs::write(marker, "");
}

fn enable(runner: &dyn Runner) -> Result<(), RunError> {
    let run = |argv: &[&str]| {
        let out = runner.run(&Cmd::new(argv).timeout(5.0))?;
        if !out.ok() {
            return Err(RunError::Other(format!("{} failed: {}", argv[0], out.err().trim())));
        }
        Ok(out.out())
    };
    let key = ["org.gnome.shell", "enabled-extensions"];
    let mut enabled = parse_strv(&run(&["gsettings", "get", key[0], key[1]])?);
    if enabled.iter().any(|e| e == EXTENSION) {
        return Ok(());
    }
    enabled.push(EXTENSION.into());
    run(&["gsettings", "set", key[0], key[1], &pyfmt::repr_strs(&enabled)])?;
    // Takes effect at the next login otherwise.
    let _ = run(&["gnome-extensions", "enable", EXTENSION]);
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use asm_base::Output;
    use std::sync::Mutex;

    #[test]
    fn string_lists() {
        assert!(parse_strv("@as []\n").is_empty());
        let l = parse_strv("['a@b', \"it's\", 'c\\'d', '']\n");
        assert_eq!(l, ["a@b", "it's", "c'd", ""]);
        assert_eq!(parse_strv(&pyfmt::repr_strs(&l)), l);
    }

    #[test]
    fn enabling_keeps_the_other_extensions() {
        struct Fake(Mutex<Vec<String>>);
        impl Runner for Fake {
            fn run(&self, cmd: &Cmd) -> Result<Output, RunError> {
                self.0.lock().unwrap().push(cmd.argv.join(" "));
                let stdout = if cmd.argv[1] == "get" { "['x@y']\n" } else { "" };
                Ok(Output { stdout: stdout.into(), ..Default::default() })
            }
        }
        let f = Fake(Mutex::default());
        enable(&f).unwrap();
        assert_eq!(
            f.0.into_inner().unwrap(),
            [
                "gsettings get org.gnome.shell enabled-extensions".to_string(),
                format!("gsettings set org.gnome.shell enabled-extensions ['x@y', '{EXTENSION}']"),
                format!("gnome-extensions enable {EXTENSION}"),
            ]
        );
    }
}
