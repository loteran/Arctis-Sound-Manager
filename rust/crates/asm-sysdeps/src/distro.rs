use asm_base::pyfmt;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum PackageManager {
    Dnf,
    Apt,
    Pacman,
    Zypper,
}

use PackageManager::*;

const DISTROS: [(PackageManager, &[&str]); 4] = [
    (Dnf, &["fedora", "nobara", "rhel", "centos", "rocky", "almalinux"]),
    (Apt, &["debian", "ubuntu", "linuxmint", "pop", "elementary", "neon"]),
    (Pacman, &["arch", "cachyos", "endeavouros", "manjaro", "garuda", "artix"]),
    (Zypper, &["opensuse", "opensuse-tumbleweed", "opensuse-slowroll", "opensuse-leap", "suse", "sles"]),
];

impl PackageManager {
    /// The one a distribution uses, None for one ASM does not know.
    pub fn of(distro: &str) -> Option<Self> {
        DISTROS.iter().find(|(_, l)| l.contains(&distro)).map(|(m, _)| *m)
    }

    pub(crate) fn install(self) -> [&'static str; 3] {
        match self {
            Dnf => ["dnf", "install", "-y"],
            Apt => ["apt-get", "install", "-y"],
            Pacman => ["pacman", "-S", "--noconfirm"],
            Zypper => ["zypper", "install", "-y"],
        }
    }
}

/// A field of an os-release file, in lower case; "" when it is not there.
pub(crate) fn os_release_field(text: &str, key: &str) -> String {
    let fields = pyfmt::splitlines(text).into_iter().rev().filter_map(|l| l.split_once('='));
    let value = fields.map(|(k, v)| (pyfmt::strip(k), v)).find(|(k, _)| *k == key);
    value.map_or(String::new(), |(_, v)| pyfmt::strip(v).trim_matches(['"', '\'']).to_lowercase())
}

/// The distribution of an os-release file, or the first one it is like that
/// ASM knows; "unknown" otherwise.
pub(crate) fn from_os_release(text: &str) -> String {
    let id = os_release_field(text, "ID");
    let like = os_release_field(text, "ID_LIKE");
    let mut ids = std::iter::once(id.as_str()).chain(like.split_whitespace());
    ids.find(|d| PackageManager::of(d).is_some()).unwrap_or("unknown").into()
}
