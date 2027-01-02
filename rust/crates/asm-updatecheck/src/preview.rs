//! Updates of this build. It is released apart from the Python version, as
//! GitHub pre-releases tagged `V.R.x.y`, and has no package repository.

use crate::{Checker, Offer, REPO, Release};
use asm_base::Value;

const ASSETS: &str = "https://github.com/loteran/Arctis-Sound-Manager/releases/download/";

/// `V.R.0.2` -> (0, 2). The Python version's tags (`v1.7.25`) are no match.
fn parse(tag: &str) -> Option<(u32, u32)> {
    let (major, minor) = tag.strip_prefix("V.R.")?.split_once('.')?;
    Some((major.parse().ok()?, minor.parse().ok()?))
}

/// A package manager: its program, the end of its packages' names, and what
/// installs the file `$f`. Ours are not signed.
struct Manager(&'static str, &'static str, &'static str);

const MANAGERS: [Manager; 4] = [
    Manager("pacman", ".pkg.tar.zst", "pacman -U"),
    Manager("zypper", ".rpm", "zypper install --allow-unsigned-rpm"),
    Manager("dnf", ".rpm", "dnf install --allowerasing"),
    Manager("apt", ".deb", "apt install"),
];

/// The package ending in `suffix` among a release's files; "" without one.
fn package(release: &Value, suffix: &str) -> String {
    let assets = release.get("assets").as_list().unwrap_or_default().iter();
    let mut urls = assets.filter_map(|a| a.get("browser_download_url").as_str());
    // It ends up in a shell command.
    let plain = |c: char| c.is_ascii_alphanumeric() || "/._-:%+".contains(c);
    let ours = |u: &&str| {
        let name = u.rsplit('/').next().unwrap_or_default();
        u.starts_with(ASSETS)
            && (name.starts_with("arctis-sound-manager-rs-") || name.starts_with("arctis-sound-manager-rs_"))
            && name.ends_with(suffix)
            && u.chars().all(plain)
    };
    urls.find(ours).unwrap_or_default().into()
}

impl Checker {
    fn manager(&self) -> Option<&'static Manager> {
        MANAGERS.iter().find(|m| (self.which)(m.0).is_some())
    }

    /// The newer release of this build, if any; its `wheel_url` is the
    /// package. `force` ignores what GitHub said today.
    pub fn check_preview(&self, current: &str, force: bool) -> Option<Offer> {
        let running = parse(current)?;
        let cached = self.read_cache().filter(|_| !force).map(|r| r.offer);
        let offer = cached.or_else(|| {
            let offer = self
                .newest_preview()
                .inspect_err(|e| log::debug!("Update check failed: {e}"))
                .ok()??;
            self.write_cache(&Release { offer: offer.clone(), published: String::new() });
            Some(offer)
        })?;
        (parse(&offer.version)? > running).then_some(offer)
    }

    fn newest_preview(&self) -> Result<Option<Offer>, String> {
        let url = format!("https://api.github.com/repos/{REPO}/releases?per_page=100");
        let body = (self.fetch)(&url, &[("Accept", "application/vnd.github+json")], 5.0)?;
        let body = Value::loads(&String::from_utf8_lossy(&body)).map_err(|e| e.to_string())?;
        let releases = body.as_list().ok_or("not a list of releases")?.iter();
        let newest = releases
            .filter(|r| !r.get("draft").truthy())
            .filter_map(|r| Some((parse(r.get("tag_name").as_str()?)?, r)))
            .max_by_key(|(version, _)| *version);
        Ok(newest.map(|(_, r)| Offer {
            version: r.get("tag_name").as_str().unwrap_or_default().into(),
            url: r.get("html_url").as_str().unwrap_or_default().into(),
            wheel_url: self.manager().map(|m| package(r, m.1)).unwrap_or_default(),
        }))
    }

    /// The command that installs what [`Self::check_preview`] found last; None
    /// where there is no package for this system.
    pub fn preview_command(&self) -> Option<String> {
        let Manager(_, suffix, install) = self.manager()?;
        let url = self.read_cache()?.offer.wheel_url;
        // Downloaded first: pacman wants a signature for a remote file.
        url.ends_with(suffix).then(|| {
            format!("f=$(mktemp -d)/asm{suffix} && curl -fL -o \"$f\" '{url}' && sudo {install} \"$f\" && asm-setup")
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use asm_base::{ExecRunner, RealClock, dict};
    use std::sync::Arc;

    fn release(tag: &str, draft: bool) -> Value {
        let asset = |name: &str| Value::from(dict! {"browser_download_url" => format!("{ASSETS}{tag}/{name}")});
        let assets = vec![
            asset("notes.txt"),
            asset("arctis-sound-manager-rs-0.2-1-x86_64.pkg.tar.zst"),
            asset("arctis-sound-manager-rs-0.2-1.fc43.x86_64.rpm"),
            asset("arctis-sound-manager-rs_0.2-1_amd64.deb"),
        ];
        dict! {"tag_name" => tag, "html_url" => format!("https://x/{tag}"), "draft" => draft, "assets" => assets}.into()
    }

    fn checker(dir: &std::path::Path, releases: Vec<Value>) -> Checker {
        let body = Value::from(releases).dumps();
        Checker {
            runner: Arc::new(ExecRunner),
            which: Arc::new(|p: &str| (p == "pacman").then(|| "/usr/bin/pacman".into())),
            fetch: Arc::new(move |_, _, _| Ok(body.clone().into_bytes())),
            clock: Arc::new(RealClock),
            module_path: "/usr/bin/asm-gui".into(),
            cache_file: dir.join("cache"),
            root: "/".into(),
        }
    }

    #[test]
    fn only_newer_releases_of_this_build_are_offered() {
        let dir = tempfile::tempdir().unwrap();
        let all = || vec![release("v1.7.25", false), release("V.R.0.9", true), release("V.R.0.2", false), release("V.R.0.10", false)];
        let offer = checker(dir.path(), all()).check_preview("V.R.0.1", true).unwrap();
        assert_eq!(offer.version, "V.R.0.10");
        assert_eq!(checker(dir.path(), all()).check_preview("V.R.0.10", true), None);
        let python = checker(dir.path(), vec![release("v1.7.25", false)]);
        assert_eq!(python.check_preview("V.R.0.1", true), None);
    }

    #[test]
    fn the_package_is_what_gets_installed() {
        let dir = tempfile::tempdir().unwrap();
        let c = checker(dir.path(), vec![release("V.R.0.2", false)]);
        assert_eq!(c.preview_command(), None);
        c.check_preview("V.R.0.1", false).unwrap();
        let cmd = c.preview_command().unwrap();
        assert!(cmd.contains("V.R.0.2/arctis-sound-manager-rs-0.2-1-x86_64.pkg.tar.zst'"), "{cmd}");
        let evil = dict! {"assets" => vec![Value::from(dict! {
            "browser_download_url" => format!("{ASSETS}arctis-sound-manager-rs-';id;'.pkg.tar.zst")})]};
        assert_eq!(package(&evil.into(), ".pkg.tar.zst"), "");
    }

    /// Only Arch had a command: elsewhere the button did nothing (#493).
    #[test]
    fn every_packaged_system_gets_its_command() {
        for (program, file, install) in [
            ("apt", "arctis-sound-manager-rs_0.2-1_amd64.deb", "sudo apt install \"$f\""),
            ("dnf", "arctis-sound-manager-rs-0.2-1.fc43.x86_64.rpm", "sudo dnf install --allowerasing \"$f\""),
            ("zypper", "arctis-sound-manager-rs-0.2-1.fc43.x86_64.rpm", "sudo zypper install --allow-unsigned-rpm \"$f\""),
        ] {
            let dir = tempfile::tempdir().unwrap();
            let c = checker(dir.path(), vec![release("V.R.0.2", false)]);
            // What the previous version left in the cache is no use here.
            c.check_preview("V.R.0.1", false).unwrap();
            let c = Checker { which: Arc::new(move |p: &str| (p == program).then(|| program.into())), ..c };
            assert_eq!(c.preview_command(), None, "{program}");
            c.check_preview("V.R.0.1", true).unwrap();
            let cmd = c.preview_command().unwrap();
            assert!(cmd.contains(&format!("/{file}'")) && cmd.contains(install), "{cmd}");
        }
    }

    #[test]
    fn this_build_has_a_version_of_its_own() {
        assert!(parse(asm_base::VERSION).is_some(), "{}", asm_base::VERSION);
    }
}
