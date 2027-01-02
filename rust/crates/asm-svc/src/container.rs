//! Whether ASM runs in a container, and the way out of it.

use crate::Which;
use std::path::Path;
use std::sync::Arc;

/// Reads an environment variable.
pub type Lookup = Arc<dyn Fn(&str) -> Option<String> + Send + Sync>;

/// What container this is ("distrobox (…)", "docker", …), None on the host.
pub fn container_env(lookup: &Lookup, docker_marker: &Path) -> Option<String> {
    let var = |k| lookup(k).filter(|v| !v.is_empty());
    if let Some(id) = var("FLATPAK_ID") {
        return Some(format!("flatpak (FLATPAK_ID={id})"));
    }
    if let Some(snap) = var("SNAP") {
        return Some(format!("snap (SNAP={snap})"));
    }
    let container = var("container");
    let id = lookup("CONTAINER_ID");
    if container.as_deref() == Some("distrobox")
        || var("DISTROBOX_ENTER_PATH").is_some()
        || id.as_ref().is_some_and(|i| !i.is_empty())
    {
        let or_unknown = |v: Option<String>| v.unwrap_or_else(|| "?".into());
        return Some(format!(
            "distrobox (container={}, CONTAINER_ID={})", or_unknown(container), or_unknown(id)
        ));
    }
    container
        .map(|c| format!("container ({c})"))
        .or_else(|| docker_marker.exists().then(|| "docker".into()))
}

/// What to put before a command to run it on the host: nothing on the host
/// itself, None in a container without a way out.
pub fn host_exec(in_container: bool, which: &Which) -> Option<Vec<String>> {
    if in_container { which("distrobox-host-exec").map(|p| vec![p]) } else { Some(Vec::new()) }
}
