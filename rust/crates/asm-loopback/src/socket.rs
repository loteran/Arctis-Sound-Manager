//! Which PipeWire the loopbacks connect to.

use crate::{Host, RealHost};

/// `$XDG_RUNTIME_DIR/$PIPEWIRE_REMOTE`, else the host's default socket
/// (inside a distrobox the variables may point nowhere).
pub fn resolve_pipewire_socket(host: &dyn Host) -> Option<String> {
    let uid = host.uid();
    let var = |k: &str| host.env(k).filter(|v| !v.is_empty());
    let runtime = var("XDG_RUNTIME_DIR").unwrap_or_else(|| format!("/run/user/{uid}"));
    let remote = var("PIPEWIRE_REMOTE").unwrap_or_else(|| "pipewire-0".into());
    [format!("{runtime}/{remote}"), format!("/run/user/{uid}/pipewire-0")]
        .into_iter()
        .find(|p| host.exists(p))
}

/// The socket now, "" without one: a change means another PipeWire.
pub fn current_socket_signature() -> String {
    resolve_pipewire_socket(&RealHost::default()).unwrap_or_default()
}

/// What pw-loopback's environment gets to use that very socket; empty
/// without one.
pub fn socket_env(host: &dyn Host) -> Vec<(&'static str, String)> {
    let Some(sock) = resolve_pipewire_socket(host) else { return Vec::new() };
    let (dir, name) = sock.rsplit_once('/').unwrap_or(("", &sock));
    let trimmed = dir.trim_end_matches('/');
    let dir = if trimmed.is_empty() { format!("{dir}/") } else { trimmed.to_string() };
    vec![("XDG_RUNTIME_DIR", dir), ("PIPEWIRE_REMOTE", name.to_string())]
}
