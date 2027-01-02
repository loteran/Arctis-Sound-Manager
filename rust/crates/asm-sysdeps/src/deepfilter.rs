//! DeepFilterNet's LADSPA plugin, which no distribution packages: one build
//! of it is downloaded when none is installed.

use crate::System;

const VERSION: &str = "0.5.6";
/// Anything smaller is an error page.
const SMALLEST: usize = 100_000;

impl System {
    fn is_musl(&self) -> bool {
        let entries = self.lib_dirs.iter().flat_map(std::fs::read_dir).flatten().flatten();
        entries.into_iter().any(|e| e.file_name().to_string_lossy().starts_with("ld-musl-"))
    }

    /// The address and the file name of the build for this machine, None
    /// when there is none.
    pub fn deep_filter_asset(&self) -> Option<(String, String)> {
        let target = match std::env::consts::ARCH {
            "x86_64" => "x86_64-unknown-linux-gnu",
            "aarch64" => "aarch64-unknown-linux-gnu",
            "arm" => "armv7-unknown-linux-gnueabihf",
            _ => return None,
        };
        if self.is_musl() {
            return None;
        }
        let name = format!("libdeep_filter_ladspa-{VERSION}-{target}.so");
        Some((format!("https://github.com/Rikorose/DeepFilterNet/releases/download/v{VERSION}/{name}"), name))
    }

    /// The plugin's path. Downloads it into ~/.ladspa when there is none.
    pub fn ensure_deep_filter(&self) -> Result<String, String> {
        if let Some(found) = self.plugins.find_best_deep_filter() {
            return Ok(found);
        }
        let (url, name) = self
            .deep_filter_asset()
            .ok_or_else(|| format!("no prebuilt DeepFilterNet plugin for {}", std::env::consts::ARCH))?;
        log::info!("DeepFilterNet: downloading {url}");
        let data = (self.fetch)(&url, &[("User-Agent", "arctis-sound-manager")], 120.0)?;
        if data.len() < SMALLEST || !data.starts_with(b"\x7fELF") {
            return Err(format!("{url} is not a plugin ({} bytes)", data.len()));
        }
        let path = self.plugins.home.join(".ladspa").join(name);
        asm_pwconf::replace_file(&path, |tmp| std::fs::write(tmp, &data)).map_err(|e| e.to_string())?;
        log::info!("DeepFilterNet: installed {}", path.display());
        Ok(path.to_string_lossy().into_owned())
    }
}
