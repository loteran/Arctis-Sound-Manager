//! WirePlumber before 0.5.18 hides ASM's own nodes from clients that do not
//! call themselves its daemon, where a hide-parent rule is installed (#325).
//! ASM then runs with a client configuration that does.

use crate::quirks::write_if_changed;
use regex::Regex;
use std::path::{Path, PathBuf};
use std::sync::LazyLock;

const FIXED_IN: (u32, u32, u32) = (0, 5, 18);

const CLIENT_CONF: &str = r#"# Written by Arctis Sound Manager, for the PipeWire tools its daemon starts on a
# system whose WirePlumber (< 0.5.18) would hide ASM's own nodes from them (#325).
# PipeWire's default client.conf, plus wireplumber.daemon.
context.properties = {
    log.level = 0
    wireplumber.daemon = true
}
context.spa-libs = {
    audio.convert.* = audioconvert/libspa-audioconvert
    support.*       = support/libspa-support
}
context.modules = [
    { name = libpipewire-module-rt args = { } flags = [ ifexists nofail ] }
    { name = libpipewire-module-protocol-native }
    { name = libpipewire-module-client-node }
    { name = libpipewire-module-client-device }
    { name = libpipewire-module-adapter }
    { name = libpipewire-module-metadata }
    { name = libpipewire-module-session-manager }
]
"#;

/// Where the system's files are: in a distrobox the host's come first.
pub fn host_roots() -> Vec<PathBuf> {
    let host = Path::new("/run/host/usr").is_dir().then(|| PathBuf::from("/run/host"));
    host.into_iter().chain([PathBuf::from("/")]).collect()
}

/// libwireplumber-0.5.so.0.514.0 is 0.5.14.
pub(crate) fn parse_wireplumber_lib(name: &str) -> Option<(u32, u32, u32)> {
    static RE: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"libwireplumber-0\.([0-9]+)\.so\.0\.([0-9]+)\.").unwrap());
    let c = RE.captures(name)?;
    Some((0, c[1].parse().ok()?, c[2].parse::<u32>().ok()? % 100))
}

fn wireplumber_lib_version(roots: &[PathBuf]) -> Option<(u32, u32, u32)> {
    let dirs =
        ["usr/lib", "usr/lib64", "usr/lib/x86_64-linux-gnu", "usr/lib/aarch64-linux-gnu"];
    roots.iter().flat_map(|r| dirs.map(|d| r.join(d))).find_map(|dir| {
        let mut names: Vec<_> = std::fs::read_dir(dir)
            .ok()?
            .flatten()
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .filter(|n| n.starts_with("libwireplumber-0."))
            .collect();
        names.sort();
        names.iter().find_map(|n| parse_wireplumber_lib(n))
    })
}

/// Whether a .conf below `dir` mentions hide-parent.
fn has_hide_parent_rule(dir: &Path) -> bool {
    std::fs::read_dir(dir).into_iter().flatten().flatten().any(|e| match e.file_type() {
        Ok(t) if t.is_dir() => has_hide_parent_rule(&e.path()),
        _ => {
            e.file_name().to_string_lossy().ends_with(".conf")
                && std::fs::read(e.path())
                    .is_ok_and(|b| String::from_utf8_lossy(&b).contains("hide-parent"))
        }
    })
}

/// The client configuration to name in `PIPEWIRE_CONFIG_NAME`, written where
/// this system needs it. `current` is the variable's value: one that is set
/// stays. The caller sets the variable, before any thread or PipeWire
/// connection exists, and [`crate::Tools::pipewire_config_name`].
pub fn exempt_from_software_dsp_hiding(
    roots: &[PathBuf], home: &Path, current: &str,
) -> Option<PathBuf> {
    if !current.is_empty() || wireplumber_lib_version(roots)? >= FIXED_IN {
        return None;
    }
    let mut dirs: Vec<PathBuf> = roots
        .iter()
        .flat_map(|r| [r.join("usr/share/wireplumber"), r.join("etc/wireplumber")])
        .collect();
    dirs.push(home.join(".config/wireplumber"));
    if !dirs.iter().any(|d| has_hide_parent_rule(d)) {
        return None;
    }
    let path = home.join(".local/share/arctis-sound-manager/pipewire/client-asm.conf");
    match write_if_changed(&path, CLIENT_CONF) {
        Ok(_) => Some(path),
        Err(e) => {
            log::warn!("{}: {e}", path.display());
            None
        }
    }
}
