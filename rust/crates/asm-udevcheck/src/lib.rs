//! Whether the installed udev rules give the user access to every headset
//! ASM knows.

use asm_base::{Cmd, ExecRunner, Runner, Value};
use regex::Regex;
use std::collections::BTreeSet;
use std::path::PathBuf;
use std::sync::{Arc, LazyLock};

/// Where the rules may be.
pub const RULES_PATHS: [&str; 4] = [
    "/etc/udev/rules.d/91-steelseries-arctis.rules",
    "/usr/lib/udev/rules.d/91-steelseries-arctis.rules",
    "/lib/udev/rules.d/91-steelseries-arctis.rules",
    "/run/udev/rules.d/91-steelseries-arctis.rules",
];
/// The same for the rules that grant access early enough for logind.
pub const UACCESS_RULES_PATHS: [&str; 4] = [
    "/etc/udev/rules.d/70-steelseries-arctis-uaccess.rules",
    "/usr/lib/udev/rules.d/70-steelseries-arctis-uaccess.rules",
    "/lib/udev/rules.d/70-steelseries-arctis-uaccess.rules",
    "/run/udev/rules.d/70-steelseries-arctis-uaccess.rules",
];

/// The asm-cli arguments that install the rules, and that only reload them.
pub const WRITE_ARGS: [&str; 4] = ["udev", "write-rules", "--force", "--reload"];
pub const RELOAD_ARGS: [&str; 2] = ["udev", "reload-rules"];

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Status {
    Ok,
    /// There are rules, but not for every headset.
    Outdated,
    Missing,
}

impl Status {
    pub fn as_str(self) -> &'static str {
        match self {
            Status::Ok => "ok",
            Status::Outdated => "outdated",
            Status::Missing => "missing",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Subsystem {
    Usb,
    Hidraw,
}

/// The product ids a rules file gives the user access to.
pub fn pids_in_rules(text: &str, subsystem: Subsystem) -> BTreeSet<i64> {
    fn regex(subsystem: &str) -> Regex {
        let ids = r#".*?ATTRS\{idVendor\}=="1038".*?ATTRS\{idProduct\}=="([0-9a-f|]+)""#;
        Regex::new(&format!(r#"(?i)SUBSYSTEM=="{subsystem}"{ids}"#)).expect("a valid regex")
    }
    static USB: LazyLock<Regex> = LazyLock::new(|| regex("usb"));
    static HIDRAW: LazyLock<Regex> = LazyLock::new(|| regex("hidraw"));
    let re = if subsystem == Subsystem::Usb { &USB } else { &HIDRAW };
    let mut pids = BTreeSet::new();
    for line in text.lines() {
        let line = line.split('#').next().unwrap_or_default();
        if !line.contains("uaccess") && !line.contains("MODE=\"0666\"") {
            continue;
        }
        if let Some(c) = re.captures(line) {
            pids.extend(c[1].split('|').filter_map(|p| i64::from_str_radix(p, 16).ok()));
        }
    }
    pids
}

/// The product ids of every known headset, and of the charging cases.
pub fn expected_pids() -> BTreeSet<i64> {
    let (profiles, _) = asm_profile::load_all(&asm_profile::default_dirs(asm_base::assets::devices()));
    let mut pids = BTreeSet::new();
    for profile in profiles {
        pids.extend(profile.product_ids.iter().copied());
        let text = std::fs::read_to_string(&profile.file).unwrap_or_default();
        let Ok(yaml) = asm_yaml::load(&text) else { continue };
        let case = yaml.get("device").get("charging_case").get("product_ids");
        pids.extend(case.as_list().unwrap_or_default().iter().filter_map(Value::as_i64));
    }
    pids
}

/// The system whose rules are looked at.
pub struct System {
    /// Put before the paths read.
    root: PathBuf,
    runner: Arc<dyn Runner>,
    /// `distrobox-host-exec` when running in a container: the rules that
    /// count are the host's then.
    host_exec: Option<String>,
}

impl System {
    fn real() -> Self {
        let lookup: asm_svc::Lookup = Arc::new(|k| std::env::var(k).ok());
        let container = asm_svc::container_env(&lookup, "/.dockerenv".as_ref()).is_some();
        let exec = asm_svc::host_exec(container, &asm_svc::system_which());
        System {
            root: "/".into(),
            runner: Arc::new(ExecRunner),
            host_exec: exec.and_then(|e| e.into_iter().next()),
        }
    }

    fn read_local(&self, path: &str) -> Option<String> {
        let bytes = std::fs::read(self.root.join(path.trim_start_matches('/'))).ok()?;
        Some(String::from_utf8_lossy(&bytes).into_owned())
    }

    fn read_host(&self, path: &str) -> Option<String> {
        let out = self.runner.run(&Cmd::new(&[self.host_exec.as_deref()?, "cat", path]).timeout(5.0)).ok()?;
        out.ok().then(|| out.out()).filter(|t| !t.trim().is_empty())
    }

    fn status(&self, expected: &BTreeSet<i64>) -> Status {
        if expected.is_empty() {
            return Status::Missing;
        }
        let covers = |text: &str, subsystem| expected.is_subset(&pids_in_rules(text, subsystem));
        let mut found = false;
        for read in [Self::read_local, Self::read_host] {
            // udev takes the first of a name: /etc, /run, then the rest.
            let effective = |paths: [&str; 4]| [0, 3, 1, 2].into_iter().find_map(|i| read(self, paths[i]));
            let Some(rules) = effective(RULES_PATHS) else { continue };
            found = true;
            if covers(&rules, Subsystem::Usb)
                && covers(&rules, Subsystem::Hidraw)
                && effective(UACCESS_RULES_PATHS).is_some_and(|t| covers(&t, Subsystem::Usb))
            {
                return Status::Ok;
            }
        }
        if found { Status::Outdated } else { Status::Missing }
    }
}

pub fn status() -> Status {
    System::real().status(&expected_pids())
}

#[cfg(test)]
mod tests {
    use super::*;
    use asm_base::{Output, RunError};

    /// Reads the host's files from another directory.
    struct Host(PathBuf);
    impl Runner for Host {
        fn run(&self, cmd: &Cmd) -> Result<Output, RunError> {
            assert_eq!(cmd.argv[..2], ["/usr/bin/distrobox-host-exec", "cat"]);
            let stdout = std::fs::read(self.0.join(&cmd.argv[2][1..]));
            let code = i32::from(stdout.is_err());
            Ok(Output { code, stdout: stdout.unwrap_or_default(), stderr: Vec::new() })
        }
    }

    fn rule(subsystem: &str, pids: &str) -> String {
        format!(
            "SUBSYSTEM==\"{subsystem}\", ATTRS{{idVendor}}==\"1038\", ATTRS{{idProduct}}==\"{pids}\", TAG+=\"uaccess\"\n"
        )
    }

    #[test]
    fn product_ids_in_rules() {
        let text = rule("usb", "12e0|12E5") + &rule("hidraw", "12e0") + "# " + &rule("usb", "1111")
            + "SUBSYSTEM==\"usb\", ATTRS{idVendor}==\"1038\", ATTRS{idProduct}==\"2222\"\n"
            + "SUBSYSTEM==\"usb\", ATTRS{idVendor}==\"1038\", ATTRS{idProduct}==\"3333\", MODE=\"0666\"\n";
        assert_eq!(pids_in_rules(&text, Subsystem::Usb), [0x12e0, 0x12e5, 0x3333].into());
        assert_eq!(pids_in_rules(&text, Subsystem::Hidraw), [0x12e0].into());
    }

    #[test]
    fn rules_are_found_and_judged() {
        let dir = tempfile::tempdir().unwrap();
        let mut system = System {
            root: dir.path().join("local"),
            runner: Arc::new(Host(dir.path().join("host"))),
            host_exec: None,
        };
        let put = |side: &str, path: &str, text: &str| {
            let path = dir.path().join(side).join(&path[1..]);
            std::fs::create_dir_all(path.parent().unwrap()).unwrap();
            std::fs::write(path, text).unwrap();
        };
        let expected = [0x12e0, 0x12e5].into();
        let all = rule("usb", "12e0|12e5") + &rule("hidraw", "12e0|12e5");

        assert_eq!(system.status(&expected), Status::Missing);
        put("local", RULES_PATHS[1], &all);
        // Without the early rules access may come too late.
        assert_eq!(system.status(&expected), Status::Outdated);
        put("local", UACCESS_RULES_PATHS[1], &all);
        assert_eq!(system.status(&expected), Status::Ok);
        assert_eq!(system.status(&BTreeSet::new()), Status::Missing);
        // /etc hides the package's file.
        put("local", RULES_PATHS[0], &rule("usb", "12e0|12e5"));
        assert_eq!(system.status(&expected), Status::Outdated);
        // In a container the host's are fine.
        put("host", RULES_PATHS[3], &all);
        put("host", UACCESS_RULES_PATHS[0], &all);
        system.host_exec = Some("/usr/bin/distrobox-host-exec".into());
        assert_eq!(system.status(&expected), Status::Ok);
    }

    #[test]
    fn the_bundled_profiles_have_ids() {
        let pids = expected_pids();
        // Arctis Nova Pro Wireless, and the case of the GameBuds.
        assert!(pids.contains(&0x12e0) && pids.contains(&0x230c), "{pids:x?}");
    }
}
