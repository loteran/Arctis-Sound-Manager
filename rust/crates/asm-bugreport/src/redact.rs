//! Takes out of a report what says who its author is. It ends up in a
//! public issue.

use crate::Machine;
use crate::machine::file_name;
use regex::Regex;
use std::collections::HashMap;
use std::sync::LazyLock;

/// Account names that say nothing, and are words of the reports.
const PLAIN_USERS: [&str; 6] = ["root", "user", "audio", "arctis", "pipewire", "steelseries"];
/// Host names that are a distribution's default, or words of the reports.
const PLAIN_HOSTS: [&str; 12] = [
    "localhost", "linux", "fedora", "ubuntu", "debian", "archlinux", "cachyos", "nixos", "steamdeck", "bazzite",
    "arctis", "pipewire",
];

#[derive(Default)]
pub(crate) struct Redactor {
    home: String,
    user: String,
    host: String,
    serials: Vec<String>,
}

impl Redactor {
    pub fn of(machine: &Machine) -> Self {
        let home = machine.home.trim_end_matches('/');
        let user = file_name(home);
        let usb = machine.list("/sys/bus/usb/devices").unwrap_or_default();
        // The serial of a root hub is the address of its controller.
        let devices = usb.iter().filter(|d| !file_name(d).starts_with("usb"));
        let read = devices.filter_map(|d| machine.read_line(&format!("{d}/serial")).ok());
        let mut serials = Vec::new();
        for serial in read.filter(|s| s.len() >= 6 && s.bytes().any(|b| b != s.as_bytes()[0])) {
            // How udev spells it in the names of sound cards.
            serials.push(serial.replace(|c: char| !c.is_ascii_alphanumeric() && !"#+-.:=@_".contains(c), "_"));
            serials.push(serial);
        }
        serials.sort_by_key(|s| std::cmp::Reverse(s.len()));
        let known = user.chars().count() < 2 || PLAIN_USERS.contains(&user);
        let host = machine.read_line("/proc/sys/kernel/hostname").unwrap_or_default();
        let host = host.trim();
        let plain = host.chars().count() < 3 || PLAIN_HOSTS.contains(&host) || PLAIN_USERS.contains(&host);
        Redactor {
            home: home.into(),
            host: if plain { String::new() } else { host.into() },
            user: if known { String::new() } else { user.into() },
            serials,
        }
    }

    pub fn redact(&self, text: &str) -> String {
        let mut text = replace_words(text, &self.home, "~");
        for serial in &self.serials {
            text = text.replace(serial, "<serial>");
        }
        // Before the user name, which is often part of it.
        text = replace_words(&text, &self.host, "<host>");
        text = replace_words(&text, &self.user, "<user>");
        static SERIAL: LazyLock<Regex> =
            LazyLock::new(|| Regex::new(r"(SerialNumber: )\S.*").expect("a valid regex"));
        redact_addresses(&SERIAL.replace_all(&text, "$1<serial>"))
    }
}

/// Replaces a word that is not part of a longer one.
fn replace_words(text: &str, word: &str, with: &str) -> String {
    if word.is_empty() {
        return text.into();
    }
    let mut out = String::with_capacity(text.len());
    let mut done = 0;
    for (at, _) in text.match_indices(word) {
        let end = at + word.len();
        let joined = |c: Option<char>| c.is_some_and(char::is_alphanumeric);
        if !joined(text[..at].chars().next_back()) && !joined(text[end..].chars().next()) {
            out.push_str(&text[done..at]);
            out.push_str(with);
            done = end;
        }
    }
    out.push_str(&text[done..]);
    out
}

/// Numbers the hardware addresses, so that two devices stay two.
fn redact_addresses(text: &str) -> String {
    static MAC: LazyLock<Regex> = LazyLock::new(|| {
        let address = "[0-9a-f]{2}(?:[:_-][0-9a-f]{2}){5}";
        Regex::new(&format!("(?i)(^|[^0-9a-z])({address})($|[^0-9a-z])")).expect("a valid regex")
    });
    let mut known = HashMap::new();
    let mut out = text.to_string();
    // Two addresses may share the character between them.
    while MAC.is_match(&out) {
        let replaced = MAC.replace_all(&out, |c: &regex::Captures| {
            let address = c[2].to_lowercase().replace(['_', '-'], ":");
            let next = known.len() + 1;
            let number = known.entry(address).or_insert(next);
            format!("{}<mac {number}>{}", &c[1], &c[3])
        });
        out = replaced.into_owned();
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn redactor() -> Redactor {
        Redactor {
            home: "/home/alice".into(),
            user: "alice".into(),
            host: "bedroom".into(),
            serials: vec!["4C530001 77".into(), "4C530001_77".into()],
        }
    }

    #[test]
    fn user_names() {
        let r = redactor();
        assert_eq!(r.redact("acl user:alice:rw-"), "acl user:<user>:rw-");
        assert_eq!(r.redact("Dec 07 alice-pc x: /run/media/alice/disk"), "Dec 07 <user>-pc x: /run/media/<user>/disk");
        assert_eq!(r.redact("Dec 07 bedroom asm[1]: alice@bedroom"), "Dec 07 <host> asm[1]: <user>@<host>");
        assert_eq!(r.redact("malice, alices"), "malice, alices");
    }

    #[test]
    fn homes() {
        let r = redactor();
        assert_eq!(r.redact("at /home/alice/.config, /home/alice"), "at ~/.config, ~");
        assert_eq!(r.redact("/home/alicent/x"), "/home/alicent/x");
    }

    #[test]
    fn serials() {
        let r = redactor();
        assert_eq!(r.redact("alsa_output.usb-Maker_Stick_4C530001_77-00"), "alsa_output.usb-Maker_Stick_<serial>-00");
        assert_eq!(r.redact("usb 1-2: SerialNumber: 0123 AB\nnext"), "usb 1-2: SerialNumber: <serial>\nnext");
        assert_eq!(r.redact("Mfr=1, Product=2, SerialNumber=3"), "Mfr=1, Product=2, SerialNumber=3");
    }

    #[test]
    fn hardware_addresses() {
        let r = redactor();
        assert_eq!(
            r.redact("bluez_output.AA_BB_CC_DD_EE_F0.1 aa:bb:cc:dd:ee:f0 11:22:33:44:55:66"),
            "bluez_output.<mac 1>.1 <mac 1> <mac 2>"
        );
        let others = "0003:1038:12E0.0005 10:00:00 2026-12-07-10-11-12";
        assert_eq!(r.redact(others), others);
    }
}
