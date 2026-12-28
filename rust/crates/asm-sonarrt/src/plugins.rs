//! Finding the LADSPA plugins the chains load. filter-chain runs on the host:
//! when ASM is in a container, the host's plugins come first, and one that
//! only the container has is copied into the shared home (#100, #181).

use asm_base::{Cmd, Runner, pyfmt};
use asm_svc::{Lookup, Which, container_env, host_exec, system_which};
use std::cmp::Reverse;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};

/// Where distributions put them.
pub const LADSPA_DIRS: [&str; 3] =
    ["/usr/lib64/ladspa", "/usr/lib/ladspa", "/usr/lib/x86_64-linux-gnu/ladspa"];
const DEEP_FILTER: &str = "libdeep_filter_ladspa*.so";

pub struct Plugins {
    pub home: PathBuf,
    pub lookup: Lookup,
    pub which: Which,
    pub runner: Arc<dyn Runner>,
    pub system_dirs: Vec<String>,
    /// A file only Docker containers have.
    pub docker_marker: PathBuf,
    /// The host's plugins, once listed.
    host_files: Mutex<Option<Vec<String>>>,
}

fn file_name(path: &str) -> &str {
    path.rsplit('/').next().unwrap_or(path)
}

/// Whether a name fits a pattern with at most one `*`.
fn matches(name: &str, pattern: &str) -> bool {
    match pattern.split_once('*') {
        None => name == pattern,
        Some((start, end)) => {
            name.len() >= start.len() + end.len() && name.starts_with(start) && name.ends_with(end)
        }
    }
}

/// A build without a version is taken for the newest.
fn deep_filter_version(name: &str) -> (bool, [u64; 3]) {
    let version = name.strip_prefix("libdeep_filter_ladspa-").unwrap_or_default();
    let numbers: Vec<u64> = version
        .splitn(3, '.')
        .map_while(|p| p[..p.bytes().take_while(u8::is_ascii_digit).count()].parse().ok())
        .collect();
    <[u64; 3]>::try_from(numbers).map_or((true, [0; 3]), |v| (false, v))
}

impl Plugins {
    pub fn new(home: impl Into<PathBuf>, runner: Arc<dyn Runner>) -> Self {
        Plugins {
            home: home.into(),
            lookup: Arc::new(|k| std::env::var(k).ok()),
            which: system_which(),
            runner,
            system_dirs: LADSPA_DIRS.map(String::from).into(),
            docker_marker: "/.dockerenv".into(),
            host_files: Mutex::default(),
        }
    }

    /// See [`asm_svc::container_env`].
    pub fn container_env(&self) -> Option<String> {
        container_env(&self.lookup, &self.docker_marker)
    }

    /// See [`asm_svc::host_exec`].
    pub fn host_exec(&self) -> Option<Vec<String>> {
        host_exec(self.container_env().is_some(), &self.which)
    }

    /// Lists the host's plugins again the next time.
    pub fn reset_host_cache(&self) {
        *self.host_files.lock().unwrap_or_else(|e| e.into_inner()) = None;
    }

    /// The plugins in the host's system directories, sorted; empty when not
    /// in a container.
    fn host_files(&self) -> Vec<String> {
        if self.container_env().is_none() {
            return Vec::new();
        }
        let cached = || self.host_files.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(files) = &*cached() {
            return files.clone();
        }
        let files = self.list_host_files().unwrap_or_default();
        *cached() = Some(files.clone());
        files
    }

    fn list_host_files(&self) -> Option<Vec<String>> {
        let mut argv = self.host_exec().filter(|e| !e.is_empty())?;
        let dirs: Vec<_> = self.system_dirs.iter().map(|d| pyfmt::repr_str(d)).collect();
        let script = format!(
            "for d in {}; do if [ -d \"$d\" ]; then find \"$d\" -maxdepth 1 -type f -name '*.so' \
             -printf '%p\\n' 2>/dev/null; fi; done",
            dirs.join(" ")
        );
        argv.extend(["sh".into(), "-c".into(), script]);
        let out = self.runner.run(&Cmd::new(&argv).timeout(5.0)).ok().filter(|o| o.ok())?;
        let text = out.out();
        let mut files: Vec<String> =
            text.lines().map(|l| pyfmt::strip(l).to_string()).filter(|l| !l.is_empty()).collect();
        files.sort();
        files.dedup();
        Some(files)
    }

    /// $LADSPA_PATH, ~/.ladspa and the system's directories.
    pub fn search_dirs(&self) -> Vec<PathBuf> {
        let path = (self.lookup)("LADSPA_PATH").unwrap_or_default();
        let own = path.split(':').filter(|d| !d.is_empty()).map(PathBuf::from);
        let system = self.system_dirs.iter().map(PathBuf::from);
        let mut dirs: Vec<PathBuf> = Vec::new();
        for dir in own.chain([self.home.join(".ladspa")]).chain(system) {
            // Without doubled or trailing slashes.
            let dir = dir.components().collect();
            if !dirs.contains(&dir) {
                dirs.push(dir);
            }
        }
        dirs
    }

    /// Everything here that fits the pattern, directory by directory.
    fn local_files(&self, pattern: &str) -> impl Iterator<Item = String> {
        self.search_dirs().into_iter().flat_map(move |dir| {
            let entries = std::fs::read_dir(&dir).into_iter().flatten().flatten();
            let paths = entries.map(|e| e.path()).filter(|p| p.is_file());
            let mut names: Vec<_> = paths
                .map(|p| p.to_string_lossy().into_owned())
                .filter(|p| matches(file_name(p), pattern))
                .collect();
            names.sort();
            names
        })
    }

    /// The first plugin whose file fits a name with at most one `*`.
    pub fn find_ladspa_plugin(&self, pattern: &str) -> Option<String> {
        let host = self.host_files().into_iter().find(|p| matches(file_name(p), pattern));
        host.or_else(|| self.local_files(pattern).next())
    }

    pub fn find_best_deep_filter(&self) -> Option<String> {
        // The first of the newest: min_by_key keeps the first of equals.
        self.local_files(DEEP_FILTER).min_by_key(|p| Reverse(deep_filter_version(file_name(p))))
    }

    /// What a chain names the library as; None when it is not installed.
    pub fn ladspa_ref(&self, library: &str) -> Option<String> {
        self.find_ladspa_plugin(library).map(|p| self.reference(p))
    }

    pub fn deep_filter_ref(&self) -> Option<String> {
        let best = self.find_best_deep_filter().or_else(|| self.find_ladspa_plugin(DEEP_FILTER));
        best.map(|p| self.reference(p))
    }

    /// The path filter-chain finds this file under.
    pub(crate) fn reference(&self, found: String) -> String {
        let path: PathBuf = Path::new(&found).components().collect();
        // What does not exist here is the host's.
        if self.container_env().is_none() || path.starts_with(&self.home) || !path.exists() {
            return found;
        }
        let Some(name) = path.file_name() else { return found };
        let staged = self.home.join(".ladspa").join(name);
        let size = |p: &Path| p.metadata().ok().map(|m| m.len());
        if size(&staged) != size(&path) {
            // Never written in place: filter-chain may have it loaded.
            let copied = asm_pwconf::replace_file(&staged, |tmp| std::fs::copy(&path, tmp).map(drop));
            if let Err(e) = copied {
                log::warn!("Could not copy {found} into ~/.ladspa, using its bare name: {e}");
                return path.file_stem().unwrap_or(name).to_string_lossy().into_owned();
            }
            log::info!("Copied {found} to {} for the host's filter-chain (#100)", staged.display());
        }
        staged.to_string_lossy().into_owned()
    }
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;

    #[test]
    fn versions_and_patterns() {
        assert!(matches("libdeep_filter_ladspa-0.5.6.so", DEEP_FILTER));
        assert!(!matches("libdeep_filter_ladspa.s", DEEP_FILTER));
        assert_eq!(
            deep_filter_version("libdeep_filter_ladspa-0.5.10-x86_64-unknown-linux-gnu.so"),
            (false, [0, 5, 10])
        );
        assert!(deep_filter_version("libdeep_filter_ladspa.so") > deep_filter_version("libdeep_filter_ladspa-9.9.9.so"));
    }
}
