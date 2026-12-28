//! Looking for a newer version of ASM where it was installed from, and what
//! upgrades it.

mod ppa;
mod preview;
mod version;

pub use ppa::PpaStuck;
pub use version::{normalize_pkg_version, version_gt};

use asm_base::{Clock, Cmd, ExecRunner, Output, RealClock, RunError, Runner, Value, dict};
use asm_svc::Which;
use std::collections::HashSet;
use std::path::PathBuf;
use std::sync::Arc;
use version::Version;

const PACKAGE: &str = "arctis-sound-manager";
const REPO: &str = "loteran/Arctis-Sound-Manager";

/// How ASM got onto the system.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Method {
    Rpm,
    Pacman,
    Apt,
    Pipx,
    Pip,
}

impl Method {
    pub fn as_str(self) -> &'static str {
        match self {
            Method::Rpm => "RPM",
            Method::Pacman => "PACMAN",
            Method::Apt => "APT",
            Method::Pipx => "PIPX",
            Method::Pip => "PIP",
        }
    }
}

/// A version newer than the running one.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Offer {
    pub version: String,
    pub url: String,
    /// "" when it is not installed as a wheel.
    pub wheel_url: String,
}

/// Gets a URL: address, headers, seconds.
pub type Fetch = Arc<dyn Fn(&str, &[(&str, &str)], f64) -> Result<Vec<u8>, String> + Send + Sync>;

/// The error of a page that is not there.
pub const NOT_FOUND: &str = "404 not found";

/// [`Fetch`] for real. An HTTP error status is an error.
pub fn http_get(url: &str, headers: &[(&str, &str)], timeout: f64) -> Result<Vec<u8>, String> {
    const LIMIT: u64 = 256 << 20;
    let timeout = std::time::Duration::from_secs_f64(timeout);
    let agent: ureq::Agent = ureq::Agent::config_builder().timeout_global(Some(timeout)).build().into();
    let request = headers.iter().fold(agent.get(url), |r, (k, v)| r.header(*k, *v));
    let mut response = request.call().map_err(|e| match e {
        ureq::Error::StatusCode(404) => NOT_FOUND.into(),
        e => e.to_string(),
    })?;
    response.body_mut().with_config().limit(LIMIT).read_to_vec().map_err(|e| e.to_string())
}

pub struct Checker {
    pub runner: Arc<dyn Runner>,
    pub which: Which,
    pub fetch: Fetch,
    pub clock: Arc<dyn Clock>,
    /// The file whose package is ASM's: this program.
    pub module_path: PathBuf,
    /// What GitHub said last, good for a day.
    pub cache_file: PathBuf,
    /// "/", where the system describes itself.
    pub root: PathBuf,
}

/// The newest release on GitHub.
struct Release {
    offer: Offer,
    /// "" when not known.
    published: String,
}

impl Default for Checker {
    fn default() -> Self {
        Self::new()
    }
}

impl Checker {
    pub fn new() -> Self {
        let exe = std::env::current_exe().unwrap_or_default();
        Checker {
            runner: Arc::new(ExecRunner),
            which: asm_svc::system_which(),
            fetch: Arc::new(http_get),
            clock: Arc::new(RealClock),
            module_path: exe.canonicalize().unwrap_or(exe),
            cache_file: asm_base::assets::config_dir().join(".update_check_cache_rust"),
            root: "/".into(),
        }
    }

    fn run(&self, argv: &[&str], timeout: f64) -> Result<Output, RunError> {
        self.runner.run(&Cmd::new(argv).timeout(timeout))
    }

    // ── how it was installed ────────────────────────────────────────────────

    /// The name of the package this program belongs to; there are several
    /// (-bin, -git).
    pub fn installed_package_name(&self, method: Method) -> Option<String> {
        let query: &[&str] = match method {
            Method::Rpm => &["rpm", "-qf", "--qf", "%{NAME}"],
            Method::Pacman => &["pacman", "-Qoq"],
            Method::Apt => &["dpkg", "-S"],
            Method::Pipx | Method::Pip => return None,
        };
        let out = self.run(&[query, &[&self.module_path.to_string_lossy()]].concat(), 5.0).ok()?;
        let text = out.ok().then(|| out.out())?;
        let line = text.trim().lines().next()?;
        // dpkg: "package: file".
        let name = if method == Method::Apt { line.split(':').next()? } else { line };
        Some(name.trim().into())
    }

    fn package(&self, method: Method) -> String {
        self.installed_package_name(method).unwrap_or_else(|| PACKAGE.into())
    }

    /// Every way ASM is installed at once; more than one is a problem.
    pub fn detect_all_install_methods(&self) -> Vec<Method> {
        let mut found = Vec::new();
        for (query, method) in [
            (["rpm", "-q", PACKAGE], Method::Rpm),
            (["pacman", "-Q", PACKAGE], Method::Pacman),
            (["dpkg", "-s", PACKAGE], Method::Apt),
        ] {
            let Ok(out) = self.run(&query, 5.0) else { continue };
            if out.ok() || self.installed_package_name(method).is_some() {
                found.push(method);
            }
        }
        if (self.which)("pipx").is_some()
            && self.run(&["pipx", "list", "--short"], 5.0).is_ok_and(|o| o.out().contains(PACKAGE))
        {
            found.push(Method::Pipx);
        }
        if let Ok(out) = self.run(&["bash", "-c", "command -v -a asm-daemon 2>/dev/null"], 5.0) {
            let text = out.out();
            let paths = text.lines().map(str::trim).filter(|l| !l.is_empty()).map(PathBuf::from);
            let programs: HashSet<_> = paths.map(|p| p.canonicalize().unwrap_or(p)).collect();
            if programs.len() > 1 {
                found.push(Method::Pip);
            }
        }
        found
    }

    /// The shell command that upgrades the package; None when no package
    /// manager does.
    pub fn package_manager_command(&self, method: Method) -> Option<String> {
        let upgrade = match method {
            Method::Rpm => format!("sudo dnf upgrade --refresh {}", self.package(method)),
            // Does nothing where the PPA has nothing new to offer.
            Method::Apt if let Some(stuck) = self.ppa_stuck_now() => return Some(stuck.deb_command),
            Method::Apt => format!("sudo apt update && sudo apt upgrade {}", self.package(method)),
            Method::Pacman => {
                let package = self.package(method);
                if self.run(&["pacman", "-Si", &package], 5.0).is_ok_and(|o| o.ok()) {
                    format!("sudo pacman -Syu {package}")
                } else {
                    let helper = ["paru", "yay"].into_iter().find(|h| (self.which)(h).is_some());
                    format!("{} -S {package}", helper.unwrap_or("paru"))
                }
            }
            Method::Pipx | Method::Pip => return None,
        };
        Some(format!("{upgrade} && asm-setup"))
    }

    /// The version the package's repository has.
    pub fn repo_available_version(&self, method: Method) -> Option<String> {
        if matches!(method, Method::Pipx | Method::Pip) {
            return None;
        }
        let package = self.package(method);
        let argv: &[&str] = match method {
            Method::Rpm => &[
                "dnf", "repoquery", "--quiet", "--available", "--latest-limit", "1", "--queryformat",
                "%{version}", &package,
            ],
            Method::Apt => &["apt-cache", "policy", &package],
            _ => &["pacman", "-Si", &package],
        };
        let out = self
            .run(argv, 10.0)
            .inspect_err(|e| log::debug!("repo version query failed: {e}"))
            .ok()
            .filter(Output::ok)?
            .out();
        let field = |name: &str| {
            let mut fields = out.lines().filter_map(|l| l.split_once(':'));
            fields.find(|(k, _)| k.trim().eq_ignore_ascii_case(name)).map(|(_, v)| v.trim())
        };
        let version = match method {
            Method::Rpm => out.trim().lines().last(),
            // "(none)", or its translation.
            Method::Apt => field("candidate").filter(|v| !v.starts_with('(')),
            _ => field("version"),
        };
        version.map(normalize_pkg_version).filter(|v| !v.is_empty())
    }

    // ── what is newer ───────────────────────────────────────────────────────

    /// The version to update to, if any. The package's repository has the
    /// last word; GitHub is asked when there is none, for pacman, where the AUR
    /// may lag behind, and on an Ubuntu that the PPA no longer serves. `force` ignores what GitHub said today.
    pub fn check(&self, current: &str, force: bool) -> Option<Offer> {
        Version::parse(current)?;
        let release = || {
            self.github_release(current, force).unwrap_or_else(|e| {
                log::debug!("Update check failed: {e}");
                None
            })
        };
        let github = || release().map(|r| r.offer);
        let methods = self.detect_all_install_methods();
        let in_repo = methods
            .iter()
            .find_map(|m| self.repo_available_version(*m).filter(|v| Version::parse(v).is_some()));
        let offer = match in_repo {
            None => github()?,
            Some(version) => {
                let newer = || github().filter(|g| version_gt(&g.version, &version));
                match methods.contains(&Method::Pacman).then(newer).flatten() {
                    // Not a wheel: the package is what is installed.
                    Some(g) => Offer { wheel_url: String::new(), ..g },
                    None => {
                        let url = format!("https://github.com/{REPO}/releases/tag/v{version}");
                        Offer { version, url, wheel_url: String::new() }
                    }
                }
            }
        };
        if version_gt(&offer.version, current) {
            return Some(offer);
        }
        if !methods.contains(&Method::Apt) {
            return None;
        }
        let mut newest = None;
        self.ppa_stuck(|| {
            newest = release();
            newest.as_ref().map(Release::dated)
        })?;
        let newest = newest.or_else(release)?.offer;
        version_gt(&newest.version, current).then(|| Offer { wheel_url: String::new(), ..newest })
    }

    /// [`PpaStuck`] by the release the last check found.
    pub fn ppa_stuck_now(&self) -> Option<PpaStuck> {
        self.ppa_stuck(|| self.read_cache().as_ref().map(Release::dated))
    }

    fn github_release(&self, current: &str, force: bool) -> Result<Option<Release>, String> {
        if let Some(cached) = self.read_cache().filter(|_| !force) {
            return Ok(Some(cached));
        }
        let release = self.fetch_release(current)?;
        if let Some(release) = &release {
            self.write_cache(release);
        }
        Ok(release)
    }

    fn read_cache(&self) -> Option<Release> {
        let cache = Value::loads(&std::fs::read_to_string(&self.cache_file).ok()?).ok()?;
        let text = |k| cache.get(k).as_str().map(String::from);
        let age = self.clock.wall() - asm_health::parse_iso(cache.get("last_check").as_str()?)?;
        // A stamp from the future (the clock was wrong) would last for ever.
        (0.0..86400.0).contains(&age).then_some(())?;
        let offer = Offer {
            version: text("latest_version")?,
            url: text("release_url")?,
            wheel_url: text("wheel_url").unwrap_or_default(),
        };
        Some(Release { offer, published: text("published_at").unwrap_or_default() })
    }

    fn write_cache(&self, Release { offer, published }: &Release) {
        let mut cache = dict! {
            "last_check" => asm_health::iso_utc(self.clock.wall()),
            "latest_version" => &offer.version,
            "release_url" => &offer.url,
            "wheel_url" => &offer.wheel_url,
        };
        if !published.is_empty() {
            cache.insert("published_at".into(), published.into());
        }
        let cache = Value::from(cache);
        let dir = self.cache_file.parent().map_or(Ok(()), std::fs::create_dir_all);
        if let Err(e) = dir.and_then(|()| std::fs::write(&self.cache_file, cache.dumps())) {
            log::debug!("could not cache the update check: {e}");
        }
    }

    /// The newest release; a beta is offered betas as well.
    fn fetch_release(&self, current: &str) -> Result<Option<Release>, String> {
        let beta = current.contains('b') || current.contains("dev");
        let query = if beta { "?per_page=5" } else { "/latest" };
        let url = format!("https://api.github.com/repos/{REPO}/releases{query}");
        let body = (self.fetch)(&url, &[("Accept", "application/vnd.github+json")], 5.0)?;
        let body = Value::loads(&String::from_utf8_lossy(&body)).map_err(|e| e.to_string())?;
        let release = if beta {
            let releases = body.as_list().ok_or("not a list of releases")?;
            match releases.iter().find(|r| !r.get("draft").truthy()) {
                Some(r) => r,
                None => return Ok(None),
            }
        } else {
            &body
        };
        let tag = release.get("tag_name").as_str().filter(|t| !t.is_empty()).ok_or("no tag_name")?;
        let assets = release.get("assets").as_list().unwrap_or_default().iter();
        let wheel = assets
            .filter(|a| {
                let name = a.get("name").as_str().unwrap_or_default();
                name.ends_with(".whl") && name.contains("arctis_sound_manager")
            })
            .find_map(|a| a.get("browser_download_url").as_str());
        let text = |key| release.get(key).as_str().unwrap_or_default().to_string();
        let offer = Offer {
            version: tag.trim_start_matches('v').into(),
            url: text("html_url"),
            wheel_url: wheel.unwrap_or_default().into(),
        };
        Ok(Some(Release { offer, published: text("published_at") }))
    }

    // ── installing it ───────────────────────────────────────────────────────

    /// Downloads a wheel and installs it with pipx or pip.
    pub fn install_wheel(&self, url: &str) -> Result<(), String> {
        let result = self.download_and_install(url);
        match &result {
            Ok(()) => {
                // It named the version that is now installed.
                let _ = std::fs::remove_file(&self.cache_file);
            }
            Err(e) => log::error!("Update install failed: {e}"),
        }
        result
    }

    fn download_and_install(&self, url: &str) -> Result<(), String> {
        let dir = tempfile::Builder::new().prefix("asm_update_").tempdir().map_err(|e| e.to_string())?;
        let wheel = dir.path().join(url.rsplit('/').next().unwrap_or_default());
        log::info!("Downloading {url}");
        let data = (self.fetch)(url, &[], 30.0)?;
        std::fs::write(&wheel, data).map_err(|e| e.to_string())?;
        let wheel = wheel.to_string_lossy();
        let pip = || (self.which)("pip3").or_else(|| (self.which)("pip"));
        let out = if let Some(pipx) = (self.which)("pipx") {
            log::info!("Installing via pipx");
            self.run(&[&pipx, "install", &wheel, "--force"], 120.0)
        } else if let Some(pip) = pip() {
            log::info!("Installing via pip");
            self.run(&[&pip, "install", "--user", "--force-reinstall", &wheel], 120.0)
        } else {
            log::info!("Installing via python3 -m pip");
            self.run(&["python3", "-m", "pip", "install", "--user", "--force-reinstall", &wheel], 120.0)
        }
        .map_err(|e| e.to_string())?;
        if out.ok() {
            return Ok(());
        }
        let stderr = out.err();
        log::error!("Install failed: {stderr}");
        Err(stderr.trim().lines().last().unwrap_or("the installer failed").into())
    }
}

impl Release {
    /// (version, when it was published)
    fn dated(&self) -> (String, String) {
        (self.offer.version.clone(), self.published.clone())
    }
}

/// The command that runs `inner` in a terminal window and keeps it open;
/// None without a known terminal.
pub fn build_terminal_cmd(which: &Which, inner: &str) -> Option<Vec<String>> {
    // Whether it stays open is up to the shell for those marked true.
    const TERMINALS: [(&[&str], bool); 8] = [
        (&["konsole", "-e", "bash", "-c"], true),
        (&["gnome-terminal", "--", "bash", "-c"], false),
        (&["xfce4-terminal", "--hold", "-x", "bash", "-c"], false),
        (&["mate-terminal", "--", "bash", "-c"], false),
        (&["xterm", "-e", "bash", "-c"], true),
        (&["kitty", "bash", "-c"], true),
        (&["alacritty", "-e", "bash", "-c"], true),
        (&["foot", "bash", "-c"], true),
    ];
    let (argv, hold) = TERMINALS.into_iter().find(|(argv, _)| which(argv[0]).is_some())?;
    let hold = if hold { "; echo; read -rp \"Press Enter to close…\"" } else { "" };
    Some(argv.iter().map(|a| a.to_string()).chain([format!("{inner}{hold}")]).collect())
}

#[cfg(test)]
mod tests;
