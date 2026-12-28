//! Ubuntu releases that the PPA no longer serves: Launchpad refuses uploads
//! for them, so "apt upgrade" has nothing to do for ever.

use crate::version::Version;
use crate::{Checker, NOT_FOUND, PACKAGE, REPO, normalize_pkg_version, version_gt};
use std::collections::HashMap;
use std::io::Read;

const PPA: &str = "https://ppa.launchpadcontent.net/loteran/arctis-sound-manager/ubuntu";
/// The PPA takes a while to build a release.
const GRACE_S: f64 = 3.0 * 86400.0;
const LIMIT: u64 = 64 << 20;

/// The PPA cannot bring the newest version to this system.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PpaStuck {
    /// "Ubuntu 25.10"
    pub series: String,
    /// Installs the .deb of the newest release.
    pub deb_command: String,
    pub releases_url: String,
}

impl PpaStuck {
    fn new(series: String) -> PpaStuck {
        let deb_command = format!(
            "cd \"$(mktemp -d)\" && curl -fsSL https://api.github.com/repos/{REPO}/releases/latest \
             | grep -o 'https://[^\"]*_all\\.deb' | head -1 | xargs curl -fLO && \
             sudo apt install ./{PACKAGE}_*.deb && asm-setup"
        );
        let releases_url = format!("https://github.com/{REPO}/releases/latest");
        PpaStuck { series, deb_command, releases_url }
    }
}

/// The name of the Ubuntu release underneath; None on other systems.
fn codename(os_release: &str) -> Option<String> {
    let fields: HashMap<_, _> = os_release
        .lines()
        .filter_map(|l| l.trim().split_once('='))
        .map(|(k, v)| (k, v.trim().trim_matches(['"', '\''])))
        .collect();
    let get = |key| fields.get(key).copied().filter(|v| !v.is_empty());
    let own = if get("ID")?.eq_ignore_ascii_case("ubuntu") {
        get("VERSION_CODENAME")
    } else {
        // Mint and others have a name of their own there.
        get("ID_LIKE")?.split_whitespace().find(|id| id.eq_ignore_ascii_case("ubuntu"))?;
        None
    };
    own.or_else(|| get("UBUNTU_CODENAME")).map(str::to_lowercase)
}

/// What distro-info-data says of a release: (version, last day).
fn series(csv: &str, codename: &str) -> Option<(String, String)> {
    let mut lines = csv.lines().map(|l| l.split(',').map(str::trim).collect::<Vec<_>>());
    let header = lines.next()?;
    let column = |name| header.iter().position(|h| *h == name);
    let (version, name, eol) = (column("version")?, column("series")?, column("eol")?);
    let row = lines.find(|row| row.get(name).is_some_and(|n| n.eq_ignore_ascii_case(codename)))?;
    let text = |i: usize| row.get(i).copied().unwrap_or_default().to_string();
    Some((text(version).replace(" LTS", ""), text(eol)))
}

/// The newest version of ASM in a Packages index.
fn newest(index: &str) -> Option<String> {
    let of_package = |stanza: &str| {
        let field = |name| stanza.lines().find_map(|l| l.strip_prefix(name)).map(str::trim);
        (field("Package:")? == PACKAGE).then_some(())?;
        // Without "~noble1" and the like.
        let version = field("Version:")?.split(['~', '+']).next()?;
        Some(normalize_pkg_version(version)).filter(|v| Version::parse(v).is_some())
    };
    let versions = index.split("\n\n").filter_map(of_package);
    versions.reduce(|a, b| if version_gt(&b, &a) { b } else { a })
}

impl Checker {
    fn read(&self, path: &str) -> String {
        let bytes = std::fs::read(self.root.join(path)).unwrap_or_default();
        String::from_utf8_lossy(&bytes).into_owned()
    }

    /// Whether this is an Ubuntu release that the PPA no longer serves: past
    /// its end of life, or left without a release that has been out for days.
    /// `latest` is that release, (version, when it was published).
    pub(crate) fn ppa_stuck(
        &self, latest: impl FnOnce() -> Option<(String, String)>,
    ) -> Option<PpaStuck> {
        let codename = codename(&self.read("etc/os-release"))?;
        let known = series(&self.read("usr/share/distro-info/ubuntu.csv"), &codename);
        let name = known.as_ref().map(|(version, _)| version).filter(|v| !v.is_empty());
        let stuck = PpaStuck::new(format!("Ubuntu {}", name.unwrap_or(&codename)));
        let now = self.clock.wall();
        let last_day = known.and_then(|(_, eol)| asm_health::parse_iso(&format!("{eol}T00:00:00")));
        if last_day.is_some_and(|day| now >= day + 86400.0) {
            return Some(stuck);
        }
        let (version, published) = latest()?;
        // It may just not be built yet.
        if now - asm_health::parse_iso(published.trim_end_matches('Z'))? < GRACE_S {
            return None;
        }
        let behind = match self.ppa_version(&codename) {
            Ok(served) => served.is_none_or(|v| version_gt(&version, &v)),
            Err(e) => {
                log::debug!("PPA lookup failed: {e}");
                false
            }
        };
        behind.then_some(stuck)
    }

    /// The version the PPA has for a release, None without any.
    fn ppa_version(&self, codename: &str) -> Result<Option<String>, String> {
        let url = format!("{PPA}/dists/{codename}/main/binary-amd64/Packages.gz");
        let packed = match (self.fetch)(&url, &[("User-Agent", "arctis-sound-manager-update-check")], 5.0) {
            Err(e) if e == NOT_FOUND => return Ok(None),
            r => r?,
        };
        let mut index = Vec::new();
        let unpacked = flate2::read::MultiGzDecoder::new(&packed[..]).take(LIMIT).read_to_end(&mut index);
        unpacked.map_err(|e| e.to_string())?;
        Ok(newest(&String::from_utf8_lossy(&index)))
    }
}
