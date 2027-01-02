//! Where clips and their caches live, with `pathlib`'s idea of a path.

use asm_base::{Value, assets::home, pyfmt};
use std::path::{Path, PathBuf};

const CLIP_DIR_NAME: &str = "ASM Clips";

fn env(name: &str) -> Option<String> {
    std::env::var(name).ok().filter(|v| !v.is_empty())
}

/// `os.path.expandvars`: `$NAME` and `${NAME}`; unknown names stay.
fn expand_vars(s: &str) -> String {
    let mut out = String::new();
    let mut rest = s;
    while let Some(i) = rest.find('$') {
        out.push_str(&rest[..i]);
        rest = &rest[i..];
        let (name, len) = match rest[1..].strip_prefix('{') {
            Some(braced) => match braced.find('}') {
                Some(e) => (&braced[..e], e + 3),
                None => break,
            },
            None => {
                let e = rest[1..]
                    .find(|c: char| !c.is_ascii_alphanumeric() && c != '_')
                    .unwrap_or(rest.len() - 1);
                (&rest[1..1 + e], e + 1)
            }
        };
        match std::env::var(name) {
            Ok(v) if !name.is_empty() => out.push_str(&v),
            _ => out.push_str(&rest[..len]),
        }
        rest = &rest[len..];
    }
    out + rest
}

/// `Path(p).expanduser()` for "~" and "~/…".
fn expand_user(p: &str) -> PathBuf {
    match p.strip_prefix('~') {
        Some("") => home(),
        Some(rest) if rest.starts_with('/') => home().join(rest.trim_start_matches('/')),
        _ => p.into(),
    }
}

/// `str(Path(p))`: no "//", "/./" or trailing "/".
fn normal(p: &Path) -> PathBuf {
    p.components().collect()
}

/// The user's video folder, whatever their desktop calls it.
fn videos_dir() -> PathBuf {
    if let Some(v) = env("XDG_VIDEOS_DIR") {
        return normal(&expand_user(&expand_vars(&v)));
    }
    let config = env("XDG_CONFIG_HOME").map_or_else(|| home().join(".config"), PathBuf::from);
    let dirs = std::fs::read(config.join("user-dirs.dirs")).unwrap_or_default();
    pyfmt::splitlines(&String::from_utf8_lossy(&dirs))
        .into_iter()
        .filter_map(|l| l.split_once('='))
        .filter(|(k, _)| pyfmt::strip(k) == "XDG_VIDEOS_DIR")
        .map(|(_, v)| pyfmt::strip(v).trim_matches('"'))
        .find(|v| !v.is_empty())
        .map_or_else(|| home().join("Videos"), |v| normal(&expand_user(&expand_vars(v))))
}

/// `$XDG_STATE_HOME/arctis_manager/clips`, where trims and mixes are kept.
pub fn sidecar_dir() -> PathBuf {
    env("XDG_STATE_HOME")
        .map_or_else(|| home().join(".local/state"), |p| normal(Path::new(&p)))
        .join("arctis_manager/clips")
}

/// `$XDG_CACHE_HOME/arctis-sound-manager/clip-thumbs`.
pub fn thumb_cache_dir() -> PathBuf {
    env("XDG_CACHE_HOME")
        .map_or_else(|| home().join(".cache"), |p| normal(Path::new(&p)))
        .join("arctis-sound-manager/clip-thumbs")
}

/// The clips folder a `clips_directory` setting names, None when unset.
pub(crate) fn configured(setting: &Value) -> Option<PathBuf> {
    if setting.is_null() {
        return None;
    }
    let s = pyfmt::str(setting);
    (!pyfmt::strip(&s).is_empty()).then(|| normal(&expand_user(&s)))
}

/// The clips folder: the one configured, the pre-XDG one while it holds
/// clips, else "ASM Clips" in the video folder.
pub(crate) fn clip_dir_for(setting: &Value) -> PathBuf {
    configured(setting).unwrap_or_else(|| {
        let legacy = home().join("Videos").join(CLIP_DIR_NAME);
        let has_clips = std::fs::read_dir(&legacy).is_ok_and(|d| {
            d.flatten().any(|e| Path::new(&e.file_name()).extension().is_some_and(|x| x == "mkv"))
        });
        if has_clips { legacy } else { videos_dir().join(CLIP_DIR_NAME) }
    })
}

/// `Path(p).resolve()`: symlinks followed as far as the path exists.
pub(crate) fn resolve(p: &Path) -> PathBuf {
    let p = std::path::absolute(p).unwrap_or_else(|_| p.into());
    if let Ok(r) = p.canonicalize() {
        return r;
    }
    match (p.parent(), p.file_name()) {
        (Some(dir), Some(name)) => resolve(dir).join(name),
        // "..": up from wherever its directory really is.
        (Some(dir), None) => {
            let mut r = resolve(dir);
            r.pop();
            r
        }
        _ => p,
    }
}

/// The file name of `p` as text, "" without one.
pub(crate) fn name(p: &Path) -> String {
    p.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default()
}

/// `PurePath(p).stem`.
pub(crate) fn stem(p: &Path) -> String {
    p.file_stem().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default()
}

pub(crate) fn size(p: &Path) -> u64 {
    p.metadata().map_or(0, |m| m.len())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn expansion() {
        let home = std::env::var("HOME").unwrap_or_default();
        for (s, want) in [
            ("$HOME/x", format!("{home}/x")),
            ("${HOME}x$", format!("{home}x$")),
            ("$HOMEx/$ASM_NOPE/${ASM_NOPE}é", "$HOMEx/$ASM_NOPE/${ASM_NOPE}é".into()),
            ("a${HOME", "a${HOME".into()),
            ("$$é", "$$é".into()),
        ] {
            assert_eq!(expand_vars(s), want, "{s}");
        }
        assert_eq!(normal(Path::new("/a//b/./c/")), Path::new("/a/b/c"));
        assert_eq!(configured(&"~/clips/".into()), Some(super::home().join("clips")));
        assert_eq!(configured(&"  ".into()), None);
        assert_eq!(resolve(Path::new("/nope/a/b.mkv")), Path::new("/nope/a/b.mkv"));
    }
}
