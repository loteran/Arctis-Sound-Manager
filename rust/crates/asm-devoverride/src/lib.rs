//! Copies of the packaged device profiles in the user's own folder pin a
//! headset to an old protocol: identical ones are removed, edited ones moved
//! to `devices-disabled/`. Profiles only the user has stay.

use std::io;
use std::path::{Path, PathBuf};

const DISABLED_DIRNAME: &str = "devices-disabled";

/// Where edited copies in `home_dir` are moved to.
pub fn disabled_dir(home_dir: &Path) -> PathBuf {
    home_dir.with_file_name(DISABLED_DIRNAME)
}

/// What became of each file, by name.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Report {
    pub removed: Vec<String>,
    pub disabled: Vec<String>,
    pub kept: Vec<String>,
}

/// Sorts out the profiles in `home_dir` against those in `packaged_dir`.
pub fn reconcile(home_dir: &Path, packaged_dir: &Path) -> Report {
    let mut report = Report::default();
    let mut files: Vec<String> = std::fs::read_dir(home_dir)
        .into_iter()
        .flatten()
        .flatten()
        .filter_map(|e| e.file_name().into_string().ok())
        .filter(|n| n.ends_with(".yaml"))
        .collect();
    files.sort();
    // Without the packaged profiles there is nothing to compare with.
    if !packaged_dir.is_dir() {
        return report;
    }
    for name in files {
        let (own, packaged) = (home_dir.join(&name), packaged_dir.join(&name));
        if !packaged.is_file() {
            report.kept.push(name);
            continue;
        }
        let same = std::fs::read(&own).and_then(|a| Ok(a == std::fs::read(&packaged)?));
        let (failed, list) = match same {
            Err(e) => (Some(format!("could not compare {name} with the packaged profile: {e}")), &mut report.kept),
            Ok(true) => (
                std::fs::remove_file(&own).err().map(|e| format!("could not remove the redundant copy {name}: {e}")),
                &mut report.removed,
            ),
            Ok(false) => {
                (disable(home_dir, &name).err().map(|e| format!("could not move {name} aside: {e}")), &mut report.disabled)
            }
        };
        match failed {
            None => list.push(name),
            Some(why) => {
                log::warn!("{why}");
                report.kept.push(name);
            }
        }
    }
    report
}

fn disable(home_dir: &Path, name: &str) -> io::Result<()> {
    let dir = disabled_dir(home_dir);
    std::fs::create_dir_all(&dir)?;
    std::fs::rename(home_dir.join(name), dir.join(name))
}

pub fn log_report(r: &Report, home_dir: &Path) {
    if !r.removed.is_empty() {
        let n = r.removed.len();
        log::info!(
            "Removed {n} redundant device profile cop{} from {} (identical to the packaged profiles, and \
             shadowing them would have pinned those headsets to an old protocol on the next upgrade): {}",
            if n == 1 { "y" } else { "ies" },
            home_dir.display(),
            r.removed.join(", ")
        );
    }
    for name in &r.disabled {
        log::warn!(
            "{name} differed from the packaged profile and was NOT being updated by upgrades, so it has been \
             moved to {} and is no longer loaded. ASM now uses its own profile for that headset. If you had \
             added a product id or changed a setting there, re-apply it to the moved copy and open an issue so \
             the change ships for everyone.",
            disabled_dir(home_dir).join(name).display()
        );
    }
    if !r.kept.is_empty() {
        log::info!("Device profiles kept as user-authored (no packaged counterpart): {}", r.kept.join(", "));
    }
}
