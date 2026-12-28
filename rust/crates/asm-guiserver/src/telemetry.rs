//! The anonymous statistics, once a day and only for who agreed: the
//! distribution, the headset and the version.

use crate::Ctx;
use asm_base::{Value, dict, pyfmt};
use sha2::{Digest, Sha256};
use std::sync::Arc;
use std::time::Duration;

const ENDPOINT: &str = "https://asm-telemetry.arctis-asm.workers.dev/collect";
const LOOK_EVERY: Duration = Duration::from_secs(300);

/// The same after a new installation; nobody can tell the machine from it.
fn installation_id(machine_id: &str) -> String {
    let hash = Sha256::digest(format!("arctis-sound-manager:{machine_id}"));
    hash.iter().take(16).map(|b| format!("{b:02x}")).collect()
}

fn machine_id() -> Option<String> {
    let read = |path| std::fs::read_to_string(path).ok().map(|id| pyfmt::strip(&id).to_string());
    ["/etc/machine-id", "/var/lib/dbus/machine-id"].into_iter().filter_map(read).find(|id| !id.is_empty())
}

fn distribution(os_release: &str) -> String {
    let field = |name: &str| {
        let value = os_release.lines().find_map(|l| l.split_once('=').filter(|(k, _)| k.trim() == name))?.1;
        Some(value.trim().trim_matches('"')).filter(|v| !v.is_empty())
    };
    let version = || field("VERSION").or_else(|| field("VERSION_ID"));
    match (field("PRETTY_NAME"), field("NAME"), version()) {
        (Some(name), ..) | (_, Some(name), None) => name.into(),
        (_, Some(name), Some(version)) => format!("{name} {version}"),
        _ => "Unknown".into(),
    }
}

fn post(body: &str) -> Result<(), String> {
    let agent: ureq::Agent = ureq::Agent::config_builder()
        .timeout_global(Some(Duration::from_secs(5)))
        .user_agent(format!("arctis-sound-manager/{}", asm_base::VERSION))
        .build()
        .into();
    let sent = agent.post(ENDPOINT).header("Content-Type", "application/json").send(body);
    sent.map(drop).map_err(|e| e.to_string())
}

impl Ctx {
    /// Sends them unless that was done `today` ("2026-12-28").
    fn send_statistics(
        &self, today: &str, id: &str, distro: &str, post: impl Fn(&str) -> Result<(), String>,
    ) -> Result<(), String> {
        let mut state = self.telemetry();
        let sent = state.get("last_sent").and_then(Value::as_str).unwrap_or_default();
        // The dates of ISO 8601 sort as text.
        let done = sent.len() == today.len() && sent >= today;
        if !state.get("consent").is_some_and(Value::truthy) || done {
            return Ok(());
        }
        let settings = self.daemon.json("Settings", "GetSettings", 5.0, &[])?;
        let headset = settings.get("device_name");
        if !settings.get("generic_device").is_null() || !headset.truthy() {
            return Ok(());
        }
        let product = settings.get("product_id");
        let product = if product.truthy() { pyfmt::str(product) } else { "Unknown".into() };
        let body = dict! {
            "installation_id" => id, "distro" => distro, "headset" => pyfmt::str(headset),
            "product_id" => product, "version" => asm_base::VERSION,
        };
        post(&Value::from(body).dumps())?;
        state.insert("last_sent".into(), today.into());
        self.save_telemetry(state).map_err(|e| e.to_string())
    }

    /// Looks every few minutes, on a thread of its own, whether they are due.
    pub(crate) fn start_statistics(self: &Arc<Self>) {
        // A developer's build is no installation.
        if cfg!(debug_assertions) {
            return;
        }
        let Some(id) = machine_id().map(|id| installation_id(&id)) else { return };
        let distro = distribution(&std::fs::read_to_string("/etc/os-release").unwrap_or_default());
        let ctx = self.clone();
        let look = move || {
            loop {
                let today: String = asm_base::logging::timestamp().chars().take(10).collect();
                if let Err(e) = ctx.send_statistics(&today, &id, &distro, post) {
                    log::debug!("statistics: {e}");
                }
                std::thread::sleep(LOOK_EVERY);
            }
        };
        if let Err(e) = std::thread::Builder::new().name("asm-telemetry".into()).spawn(look) {
            log::debug!("statistics: {e}");
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testing;
    use std::cell::RefCell;

    #[test]
    fn once_a_day_for_who_agreed() {
        let t = testing::ctx();
        let settings = |json: &str| {
            t.daemon.answers.lock().unwrap().insert("Settings.GetSettings".into(), Ok(json.into()));
        };
        settings(r#"{"device_name": "Arctis Nova", "product_id": 4836}"#);
        let sent = RefCell::new(Vec::new());
        let send = |today: &str, ok: bool| {
            let post = |body: &str| {
                sent.borrow_mut().push(body.to_string());
                if ok { Ok(()) } else { Err("offline".into()) }
            };
            let _ = t.ctx.send_statistics(today, "id", "Arch", post);
            sent.take().len()
        };
        assert_eq!(send("2026-12-28", true), 0, "never asked");
        t.write_config("telemetry.yaml", "{consent: false}\n");
        assert_eq!(send("2026-12-28", true), 0);
        t.write_config("telemetry.yaml", "{consent: true, last_sent: '2026-12-27'}\n");
        assert_eq!(send("2026-12-28", false), 1);
        assert_eq!(send("2026-12-28", true), 1, "again after a failure");
        assert_eq!(send("2026-12-28", true), 0);
        assert_eq!(t.config("telemetry.yaml"), "{consent: true, last_sent: '2026-12-28'}\n");
        let kept = |body: &str| {
            sent.borrow_mut().push(body.to_string());
            Ok(())
        };
        t.ctx.send_statistics("2026-12-29", "id", "Arch", kept).unwrap();
        let body = Value::loads(&sent.take()[0]).unwrap();
        let want = dict! {
            "installation_id" => "id", "distro" => "Arch", "headset" => "Arctis Nova", "product_id" => "4836",
            "version" => asm_base::VERSION,
        };
        assert_eq!(body, want.into());
        settings(r#"{"device_name": "x", "generic_device": {}}"#);
        assert_eq!(send("2026-12-30", true), 0, "no headset of SteelSeries");
    }

    #[test]
    fn says_little_of_the_machine() {
        // hashlib.sha256(b"arctis-sound-manager:0123").hexdigest()[:32]
        assert_eq!(installation_id("0123"), "77fefc950bd9a64203254dff8a537315");
        assert_eq!(distribution("NAME=\"Arch\"\nPRETTY_NAME=\"Arch Linux\"\n"), "Arch Linux");
        assert_eq!(distribution("NAME=Ubuntu\nVERSION=\"24.04 LTS\"\n"), "Ubuntu 24.04 LTS");
        assert_eq!(distribution(""), "Unknown");
    }
}
