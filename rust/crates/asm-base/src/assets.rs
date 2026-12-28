//! Finding the data shipped with ASM (device profiles, HRIR WAVs, language
//! files, GUI images).

use std::path::PathBuf;

/// The data directory `name`: the `env` override, the repository this binary
/// was built in, then the installed locations.
pub fn dir(env: &str, name: &str) -> PathBuf {
    if !env.is_empty()
        && let Some(d) = std::env::var_os(env).filter(|d| !d.is_empty())
    {
        return d.into();
    }
    // rust/target/<profile>/<binary>; tests are up to four levels deeper,
    // in <profile>/build/<package>/<hash>/out with newer cargo versions.
    if let Ok(exe) = std::env::current_exe() {
        for up in exe.ancestors().skip(1).take(9) {
            let c = up.join("src/arctis_sound_manager").join(name);
            if c.is_dir() {
                return c;
            }
        }
        // Next to it in an app: Contents/MacOS/<binary>.
        let resources = |e: PathBuf| Some(e.parent()?.with_file_name("Resources").join(name));
        if cfg!(target_os = "macos")
            && let Some(d) = exe.canonicalize().ok().and_then(resources).filter(|d| d.is_dir())
        {
            return d;
        }
    }
    let mut python: Vec<PathBuf> = std::fs::read_dir("/usr/lib")
        .into_iter()
        .flatten()
        .flatten()
        .filter(|e| e.file_name().to_string_lossy().starts_with("python3"))
        .map(|e| e.path().join("site-packages/arctis_sound_manager").join(name))
        .filter(|p| p.exists())
        .collect();
    python.sort();
    python.pop().unwrap_or_else(|| PathBuf::from("/usr/share/arctis-sound-manager").join(name))
}

/// The bundled device profiles.
pub fn devices() -> PathBuf {
    dir("ASM_DEVICES_DIR", "devices")
}

pub fn home() -> PathBuf {
    std::env::var_os("HOME").map(PathBuf::from).unwrap_or_default()
}

/// `~/.config/arctis_manager`.
pub fn config_dir() -> PathBuf {
    home().join(".config/arctis_manager")
}
