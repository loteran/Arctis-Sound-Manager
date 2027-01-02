//! The default HRIR of the surround chains: from the package, or downloaded.

use crate::{At, Result, Setup, names};
use std::io::{self, Read};
use std::path::{Path, PathBuf};

const URL: &str =
    "https://raw.githubusercontent.com/loteran/Arctis-Sound-Manager/main/hrir/EAC_Default.wav";

fn is_valid(path: &Path) -> bool {
    let mut magic = [0; 4];
    path.metadata().is_ok_and(|m| m.len() > 10_000)
        && std::fs::File::open(path).is_ok_and(|mut f| f.read_exact(&mut magic).is_ok())
        && magic == *b"RIFF"
}

fn remove(path: &Path) -> io::Result<()> {
    match std::fs::remove_file(path) {
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(()),
        r => r,
    }
}

impl Setup<'_> {
    fn bundled(&self) -> Vec<PathBuf> {
        let dir = &self.sys.hrir_assets;
        names(dir, ".wav").iter().map(|n| dir.join(n)).collect()
    }

    /// Whether this is one of the package's: some are very small, and the
    /// user may have chosen one.
    fn is_bundled(&self, path: &Path) -> bool {
        let Ok(bytes) = std::fs::read(path) else { return false };
        self.bundled().iter().any(|b| std::fs::read(b).is_ok_and(|b| b == bytes))
    }

    pub fn install_hrir(&mut self) -> Result {
        let dir = self.sys.home.join(".local/share/pipewire/hrir_hesuvi");
        let wav = dir.join("hrir.wav");
        if is_valid(&wav) || self.is_bundled(&wav) {
            self.say("  [ok] HRIR file already present — skipping download");
            return Ok(());
        }
        remove(&wav).at(&wav)?;
        std::fs::create_dir_all(&dir).at(&dir)?;

        // The app's default, or else any.
        let mut bundled = self.bundled();
        let default = format!("{}.wav", asm_pwconf::DEFAULT_HRIR_ID);
        bundled.sort_by_key(|b| !b.ends_with(&default));
        if let Some(bundled) = bundled.into_iter().find(|b| is_valid(b)) {
            // A part of it would pass for the whole.
            let part = dir.join("hrir.wav.tmp");
            std::fs::copy(bundled, &part).and_then(|_| std::fs::rename(&part, &wav)).at(&wav)?;
            self.say(format_args!("  [ok] HRIR copied from package → {}", wav.display()));
            return Ok(());
        }

        self.say(format_args!("  Downloading default HRIR file (EAC_Default) from {URL}..."));
        let path = wav.to_string_lossy();
        for argv in [["curl", "-fsSL", "-o", &path, URL], ["wget", "-q", "-O", &path, URL]] {
            // Slow or absent: the other may do better, and the rest of the
            // setup matters more.
            if (self.sys.foreground)(&argv, Some(60.0)) == Ok(0) && is_valid(&wav) {
                self.say(format_args!("  [ok] HRIR downloaded → {path}"));
                return Ok(());
            }
            remove(&wav).at(&wav)?;
        }
        self.say(format_args!(
            "  [!] Could not download HRIR. Install curl or wget, then re-run asm-setup\n      \
             Or download manually: {URL}\n      Save as: {path}"
        ));
        Ok(())
    }
}
