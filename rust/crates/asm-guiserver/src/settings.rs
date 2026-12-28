//! The Settings page and the dialogs around it: consent to telemetry, start
//! at login, updates, the first-run setup, device permissions, file choosers.

use crate::{Answer, Call, Ctx};
use asm_autostart::Autostart;
use asm_base::{Dict, Output, RunError, Value, dict};
use asm_svc::Opts;
use asm_updatecheck::{Checker, build_terminal_cmd};
use regex::Regex;
use std::path::{Path, PathBuf};
use std::sync::{Arc, LazyLock};
use std::time::Duration;
// ── telemetry.yaml ──────────────────────────────────────────────────────────

/// A scalar as ruamel's safe dumper writes it.
fn yaml_scalar(v: &Value) -> String {
    // What would be read back as something else than text.
    static NOT_TEXT: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(concat!(
            r"^(?:\d{4}-\d\d?-\d\d?.*|[-+]?(?:\d[\d_]*)?(?:\.\d*)?(?:[eE][-+]?\d+)?|[-+]?\.(?:inf|Inf|INF)",
            r"|\.(?:nan|NaN|NAN)|null|Null|NULL|~|true|True|TRUE|false|False|FALSE|0x[0-9a-fA-F]+|0o[0-7]+)$"
        ))
        .expect("a valid regex")
    });
    let Value::Str(s) = v else { return v.dumps() };
    let quote = NOT_TEXT.is_match(s)
        || s.starts_with(|c| "!&*-?:,[]{}#|>@`\"'% ".contains(c))
        || [": ", " #"].iter().any(|x| s.contains(x))
        || s.ends_with([':', ' '])
        || s.contains(|c| "\n,[]{}".contains(c));
    if quote { format!("'{}'", s.replace('\'', "''")) } else { s.clone() }
}

impl Ctx {
    fn telemetry_file(&self) -> PathBuf {
        self.config.join("telemetry.yaml")
    }

    pub(crate) fn telemetry(&self) -> Dict {
        let text = std::fs::read_to_string(self.telemetry_file()).unwrap_or_default();
        asm_yaml::load(&text).ok().and_then(|v| v.as_dict().cloned()).unwrap_or_default()
    }

    /// Null when the user was never asked.
    fn telemetry_consent(&self) -> Value {
        match self.telemetry().get("consent") {
            None | Some(Value::Null) => Value::Null,
            Some(v) => v.truthy().into(),
        }
    }

    pub(crate) fn save_telemetry(&self, mut data: Dict) -> std::io::Result<()> {
        data.sort_keys();
        let items: Vec<_> = data.iter().map(|(k, v)| format!("{k}: {}", yaml_scalar(v))).collect();
        std::fs::create_dir_all(&self.config)?;
        std::fs::write(self.telemetry_file(), format!("{{{}}}\n", items.join(", ")))
    }

    fn setup_flag(&self) -> PathBuf {
        self.config.join(".setup_done")
    }
}

/// `{on, reachable, lines}`: what the behaviour watch noted.
fn watch_findings(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    let reply = ctx.daemon.call("Status", "GetWatchSummary", 5.0, &[]).ok();
    let reply = reply.and_then(|r| Value::loads(r.as_str()?).ok()).filter(|v| v.as_dict().is_some());
    let (on, findings) = match &reply {
        Some(d) => (d.get("enabled").truthy(), d.get("findings").clone()),
        None => (asm_watch::enabled(), asm_watch::Store::default().summary(asm_base::activity::now())),
    };
    let mut lines = asm_watch::format_summary(&findings);
    lines.retain(|l| !l.ends_with(": nothing flagged"));
    lines.truncate(30);
    Ok(dict! {"on" => on, "reachable" => reply.is_some(), "lines" => lines}.into())
}

fn telemetry_get(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    Ok(ctx.telemetry_consent())
}

fn telemetry_set(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let mut data = ctx.telemetry();
    data.insert("consent".into(), a.get("value").truthy().into());
    if let Err(e) = ctx.save_telemetry(data) {
        log::warn!("could not save the telemetry consent: {e}");
    }
    Ok(true.into())
}

// ── start at login ──────────────────────────────────────────────────────────

fn autostart_get(_: &Arc<Ctx>, _: &Value) -> Answer {
    Ok(Autostart::new().enabled().into())
}

fn autostart_set(_: &Arc<Ctx>, a: &Value) -> Answer {
    Autostart::new().choose(a.get("enabled").truthy());
    Ok(true.into())
}

// ── updates ─────────────────────────────────────────────────────────────────

/// `{force}` -> `{version, url, wheel_url}`, all empty when up to date; also
/// an "update" event for the banner on Home. Never a wheel: there is none.
fn update_check(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let offer = Checker::new().check_preview(asm_base::VERSION, a.get("force").truthy());
    let (version, url) = offer.map(|o| (o.version, o.url)).unwrap_or_default();
    let offer: Value = dict! {"version" => version, "url" => url, "wheel_url" => ""}.into();
    ctx.hub.publish("update", offer.clone());
    Ok(offer)
}

/// How to update: `{cmd, terminal}`; no `cmd` is for opening the release's page.
fn update_plan(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    let cmd = Checker::new().preview_command();
    let terminal = cmd.as_ref().is_some_and(|c| build_terminal_cmd(&ctx.which, c).is_some());
    Ok(dict! {"multi" => false, "cmd" => cmd.unwrap_or_default(), "terminal" => terminal}.into())
}

fn open_terminal(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let cmd = a.get("cmd").as_str().unwrap_or_default();
    let Some(argv) = build_terminal_cmd(&ctx.which, cmd) else { return Ok(false.into()) };
    let argv: Vec<_> = argv.iter().map(String::as_str).collect();
    (ctx.spawn)(&argv, "").map(|()| true.into()).map_err(|e| e.to_string())
}

/// `{url}` -> `{ok, error}`
fn install_wheel(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let result = Checker::new().install_wheel(a.get("url").as_str().unwrap_or_default());
    if result.is_ok() {
        // The setup runs again after an update.
        let _ = std::fs::remove_file(ctx.setup_flag());
    }
    Ok(dict! {"ok" => result.is_ok(), "error" => result.err().unwrap_or_default()}.into())
}

/// After an update: restarts the daemon and this program.
fn restart(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    #[cfg(target_os = "macos")]
    asm_macos::service::restart_daemon();
    if !ctx.mac {
        ctx.services.restart(Opts::default(), &["arctis-manager"]);
    }
    let exe = std::env::current_exe().map_err(|e| e.to_string())?;
    std::thread::spawn(move || {
        use std::os::unix::process::CommandExt;
        // Time for the answer to arrive.
        std::thread::sleep(Duration::from_millis(300));
        let mut cmd = std::process::Command::new(exe);
        let e = asm_base::run::unblock_signals_in(cmd.args(std::env::args_os().skip(1))).exec();
        log::error!("could not restart: {e}");
    });
    Ok(true.into())
}

// ── setup and permissions ───────────────────────────────────────────────────

/// Runs asm-setup: `{job}`, or `{missing: true}`.
fn first_run(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    Ok(match (ctx.which)("asm-setup") {
        None => dict! {"missing" => true}.into(),
        Some(setup) => dict! {"job" => &ctx.jobs.start(&[setup]).id}.into(),
    })
}

fn udev_status(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    if ctx.mac {
        return Ok("ok".into());
    }
    Ok(asm_udevcheck::status().as_str().into())
}

impl Ctx {
    /// Runs asm-cli to its end; None when it is not installed.
    fn asm_cli(&self, args: &[&str]) -> Option<Result<Output, RunError>> {
        let cli = (self.which)("asm-cli")?;
        let result = self.run(&[&[cli.as_str()], args].concat(), None);
        if let Ok(out) = &result {
            log::info!("asm-cli {} ended with {}: {}{}", args.join(" "), out.code, out.out(), out.err());
        }
        Some(result)
    }
}

/// `{mode}` -> `{ok, code, args}`, or `{missing: true, args}`
fn udev_run(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let args: &[&str] = match a.get("mode").as_str().unwrap_or_default() {
        "write" => &asm_udevcheck::WRITE_ARGS,
        "reload" => &asm_udevcheck::RELOAD_ARGS,
        other => return Err(format!("unknown mode {}", Value::from(other).dumps_js())),
    };
    let shown = args.join(" ");
    let Some(result) = ctx.asm_cli(args) else {
        return Ok(dict! {"missing" => true, "args" => shown}.into());
    };
    let code = result.map_err(|e| e.to_string())?.code;
    Ok(dict! {"ok" => code == 0, "code" => code, "args" => shown}.into())
}

/// Brings outdated rules up to date, unasked; false without asm-cli.
fn udev_rewrite(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    Ok(ctx.asm_cli(&asm_udevcheck::WRITE_ARGS).is_some().into())
}

/// What decides on the dialogs shown at the start.
fn startup(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    Ok(dict! {
        "setup_missing" => !ctx.mac && !ctx.setup_flag().exists(),
        "telemetry_unset" => ctx.telemetry_consent().is_null(),
    }
    .into())
}

// ── file chooser ────────────────────────────────────────────────────────────

/// A Qt name filter ("Theme Files (*.ini);;All (*)") in zenity's form
/// ("Theme Files | *.ini").
fn zenity_filters(filter: &str) -> Vec<String> {
    let convert = |f: &str| match f.strip_suffix(')').and_then(|f| f.rsplit_once('(')) {
        Some((name, patterns)) => {
            let (name, patterns) = (name.trim(), patterns.trim());
            format!("{} | {patterns}", if name.is_empty() { patterns } else { name })
        }
        None => f.into(),
    };
    filter.split(";;").map(str::trim).filter(|f| !f.is_empty()).map(convert).collect()
}

/// The same through the Mac's own panels. AppleScript cannot tell a file that
/// is there from one to replace, but its panel asks.
fn pick_on_mac(ctx: &Ctx, open: bool, title: &str, path: &Path, filter: &str) -> Value {
    // The texts are arguments, so that nothing in them is code.
    const OPEN: &str = "on run {title, folder, name, kinds}
        set AppleScript's text item delimiters to \" \"
        POSIX path of (choose file with prompt title of type (text items of kinds) ¬
            default location (POSIX file folder))
    end run";
    const SAVE: &str = "on run {title, folder, name, kinds}
        POSIX path of (choose file name with prompt title default name name ¬
            default location (POSIX file folder))
    end run";
    let is_folder = path.is_dir();
    let name = if is_folder { None } else { path.file_name() }.unwrap_or_default().to_string_lossy();
    let folder = if is_folder { Some(path) } else { path.parent().filter(|p| p.is_dir()) };
    let folder = folder.unwrap_or(&ctx.home).to_string_lossy();
    let kinds: Vec<_> = filter.split(['(', ')', ' ']).filter_map(|p| p.strip_prefix("*.")).collect();
    let kinds = if kinds.is_empty() { "public.item".into() } else { kinds.join(" ") };
    let script = if open { OPEN } else { SAVE };
    let argv = ["/usr/bin/osascript", "-e", script, title, &folder, &name, &kinds];
    match ctx.run(&argv, None) {
        Err(_) => dict! {"fallback" => true}.into(),
        Ok(out) if out.ok() => dict! {"path" => out.out().trim_end_matches('\n')}.into(),
        // -128: dismissed.
        Ok(out) if out.err().contains("-128") => dict! {"path" => ""}.into(),
        Ok(_) => dict! {"fallback" => true}.into(),
    }
}

/// `{mode: save|open, title, path, filter}` -> `{path}` ("" when dismissed),
/// or `{fallback: true}` when the desktop has no chooser to offer.
fn pick_file(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let text = |k: &str| a.get(k).as_str().unwrap_or_default();
    let (title, filter, open) = (text("title"), text("filter"), text("mode") == "open");
    let path = match text("path") {
        "" => ctx.home.clone(),
        p => ctx.expand(p),
    };
    if ctx.mac {
        return Ok(pick_on_mac(ctx, open, title, &path, filter));
    }
    let path = path.to_string_lossy().into_owned();
    let argv: Vec<String> = if let Some(kdialog) = (ctx.which)("kdialog") {
        let ask = if open { "--getopenfilename" } else { "--getsavefilename" };
        let filter = Some(filter).filter(|f| !f.is_empty());
        [&kdialog, "--title", title, ask, &path].into_iter().chain(filter).map(String::from).collect()
    } else if let Some(zenity) = (ctx.which)("zenity") {
        let save: &[&str] = if text("mode") == "save" { &["--save", "--confirm-overwrite"] } else { &[] };
        let base = [&zenity, "--file-selection", "--title", title, "--filename", &path];
        let filters = zenity_filters(filter).into_iter().flat_map(|f| ["--file-filter".into(), f]);
        base.iter().chain(save).map(|s| s.to_string()).chain(filters).collect()
    } else {
        return Ok(dict! {"fallback" => true}.into());
    };
    Ok(match ctx.run(&argv, None) {
        Err(_) => dict! {"fallback" => true}.into(),
        Ok(out) if !out.ok() => dict! {"path" => ""}.into(),
        Ok(out) => dict! {"path" => out.out().trim_end_matches(['\r', '\n'])}.into(),
    })
}

pub(crate) const CALLS: &[Call] = &[
    Call::plain("settings.watch.findings", watch_findings),
    Call::plain("settings.telemetry.get", telemetry_get),
    Call::plain("settings.telemetry.set", telemetry_set),
    Call::plain("settings.autostart.get", autostart_get),
    Call::plain("settings.autostart.set", autostart_set),
    Call::plain("settings.update.check", update_check),
    Call::plain("settings.update.plan", update_plan),
    Call::plain("settings.update.open_terminal", open_terminal),
    Call::plain("settings.update.install_wheel", install_wheel),
    Call::plain("settings.update.restart", restart),
    Call::plain("settings.firstrun.start", first_run),
    Call::plain("settings.udev.status", udev_status),
    Call::plain("settings.udev.run", udev_run),
    Call::plain("settings.udev.rewrite", udev_rewrite),
    Call::plain("settings.startup", startup),
    Call::plain("settings.pick_file", pick_file),
];

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testing::{self, parity};

    #[test]
    fn telemetry_parity_with_python() {
        let t = testing::ctx();
        for (i, c) in parity("settings").as_list().unwrap().iter().enumerate() {
            let data = c.get("data").as_dict().unwrap().clone();
            t.ctx.save_telemetry(data.clone()).unwrap();
            let text = std::fs::read_to_string(t.ctx.telemetry_file()).unwrap();
            assert_eq!(text, c.get("text").as_str().unwrap(), "case {i}");
            assert_eq!(ctx_consent(&t), data["consent"], "case {i}");
            // What the file says besides stays.
            t.call("settings.telemetry.set", dict! {"value" => data["consent"].clone()}).unwrap();
            assert_eq!(std::fs::read_to_string(t.ctx.telemetry_file()).unwrap(), text, "case {i}");
        }
        std::fs::write(t.ctx.telemetry_file(), ": [broken").unwrap();
        assert_eq!(ctx_consent(&t), Value::Null);
    }

    fn ctx_consent(t: &testing::Test) -> Value {
        t.call("settings.telemetry.get", Dict::new()).unwrap()
    }

    #[test]
    fn filters() {
        assert_eq!(
            zenity_filters("Theme Files (*.ini);;All files (*)"), ["Theme Files | *.ini", "All files | *"]
        );
        assert_eq!(zenity_filters(""), [""; 0]);
        assert_eq!(zenity_filters("*.ini"), ["*.ini"]);
        assert_eq!(zenity_filters("(*.ini)"), ["*.ini | *.ini"]);
    }

    #[test]
    fn choosers() {
        let ask = |mode| dict! {"mode" => mode, "title" => "T", "path" => "~/x.ini", "filter" => "F (*.ini)"};
        let t = testing::ctx();
        let home = t.ctx.home.display().to_string();
        assert_eq!(t.call("settings.pick_file", ask("open")), Ok(dict! {"fallback" => true}.into()));
        t.installed(&["zenity"]);
        t.runner.on("zenity", 0, "/tmp/a b.ini\n");
        assert_eq!(t.call("settings.pick_file", ask("save")), Ok(dict! {"path" => "/tmp/a b.ini"}.into()));
        t.installed(&["kdialog", "zenity"]);
        t.runner.on("kdialog", 1, "");
        assert_eq!(t.call("settings.pick_file", ask("open")), Ok(dict! {"path" => ""}.into()));
        assert_eq!(t.runner.commands(), [
            format!("/bin/zenity --file-selection --title T --filename {home}/x.ini --save \
                     --confirm-overwrite --file-filter F | *.ini"),
            format!("/bin/kdialog --title T --getopenfilename {home}/x.ini F (*.ini)"),
        ]);
    }

    #[test]
    fn permissions() {
        let t = testing::ctx();
        let run = |t: &testing::Test, mode| t.call("settings.udev.run", dict! {"mode" => mode});
        assert!(run(&t, "rm").is_err());
        assert_eq!(run(&t, "reload"), Ok(dict! {"missing" => true, "args" => "udev reload-rules"}.into()));
        assert_eq!(t.call("settings.udev.rewrite", Dict::new()), Ok(false.into()));
        t.installed(&["asm-cli"]);
        t.runner.on("asm-cli", 2, "");
        let args = "udev write-rules --force --reload";
        assert_eq!(run(&t, "write"), Ok(dict! {"ok" => false, "code" => 2, "args" => args}.into()));
        assert_eq!(t.runner.commands(), [format!("/bin/asm-cli {args}")]);
    }

    /// The manual the Help page shows.
    #[test]
    fn help_content() {
        let (_, text) = crate::FILES.iter().find(|(n, _)| *n == "pages/help_content.json").unwrap();
        let manual = Value::loads(std::str::from_utf8(text).unwrap()).unwrap();
        for (lang, m) in manual.as_dict().unwrap() {
            assert!(m.get("title").truthy() && m.get("sections").truthy(), "{lang}");
        }
        assert!(manual.get("en").truthy());
    }
}
