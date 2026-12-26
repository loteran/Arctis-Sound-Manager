//! The folder picker for "Change…": the desktop's own dialog, by portal.

use crate::bus::{Bus, Cancel, PortalError};
use std::ffi::OsString;
use std::os::unix::ffi::{OsStrExt, OsStringExt};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Duration;
use zbus::zvariant::Value;

/// Asks for a directory; None when the user dismissed the dialog.
pub fn pick_folder(title: &str, current: &Path) -> Result<Option<PathBuf>, String> {
    static SERIAL: AtomicU64 = AtomicU64::new(1);
    let token =
        format!("asm_fc_{}_{}", std::process::id(), SERIAL.fetch_add(1, Ordering::Relaxed));
    let bus = Bus::session().map_err(|e| e.to_string())?;
    let timeout = Some(Duration::from_secs(30 * 60));
    let method = ("org.freedesktop.portal.FileChooser", "OpenFile");
    let answer = bus.request(method, token, timeout, &Cancel::default(), |mut o| {
        o.insert("directory", true.into());
        o.insert("modal", true.into());
        if !current.as_os_str().is_empty() {
            let bytes = [current.as_os_str().as_bytes(), b"\0"].concat();
            o.insert("current_folder", bytes.into());
        }
        ("", title, o)
    });
    let results = match answer {
        Ok(r) => r,
        Err(PortalError::Refused(..)) => return Ok(None),
        Err(e) => return Err(e.to_string()),
    };
    let first = match results.get("uris").map(|v| &**v) {
        Some(Value::Array(a)) => a.inner().first(),
        _ => None,
    };
    let Some(Value::Str(uri)) = first else { return Ok(None) };
    local_path(uri).map(Some).ok_or_else(|| format!("not a local folder: {uri}"))
}

/// The path a `file://` URI names.
fn local_path(uri: &str) -> Option<PathBuf> {
    let rest = uri.strip_prefix("file://")?;
    let path = rest.get(rest.find('/')?..)?.as_bytes(); // past a host name
    let mut out = Vec::with_capacity(path.len());
    let mut i = 0;
    while i < path.len() {
        let escaped = (path[i] == b'%')
            .then(|| path.get(i + 1..i + 3))
            .flatten()
            .and_then(|h| std::str::from_utf8(h).ok())
            .and_then(|h| u8::from_str_radix(h, 16).ok());
        out.push(escaped.unwrap_or(path[i]));
        i += if escaped.is_some() { 3 } else { 1 };
    }
    Some(OsString::from_vec(out).into())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn uris() {
        for (uri, want) in [
            ("file:///home/a%20b/%C3%A9", Some("/home/a b/é")),
            ("file://host/x", Some("/x")),
            ("file:///100%", Some("/100%")),
            ("https://x/y", None),
            ("file://", None),
        ] {
            assert_eq!(local_path(uri), want.map(PathBuf::from), "{uri}");
        }
    }
}
