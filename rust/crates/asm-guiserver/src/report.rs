//! The bug report dialog.

use crate::{Answer, Call, Ctx, lock};
use asm_base::{Value, dict};
use asm_bugreport::{Machine, Snapshot, SystemInfo, github_issue_url};
use std::path::Path;
use std::sync::{Arc, Mutex};

/// Longer addresses are refused.
const LONGEST_URL: usize = 7500;

/// What was playing when the dialog was opened, for all its reports; that of
/// the last dialog only.
#[derive(Default)]
pub(crate) struct Taken(Mutex<(u64, Option<Snapshot>)>);

impl Taken {
    fn get(&self, id: &str) -> Option<Snapshot> {
        let taken = lock(&self.0);
        taken.1.clone().filter(|_| taken.0.to_string() == id)
    }

    fn put(&self, snapshot: Snapshot) -> String {
        let mut taken = lock(&self.0);
        *taken = (taken.0 + 1, Some(snapshot));
        taken.0.to_string()
    }
}

fn text<'a>(a: &'a Value, key: &str) -> &'a str {
    a.get(key).as_str().unwrap_or_default()
}

/// What the user wrote.
fn description(a: &Value) -> String {
    match text(a, "description").trim() {
        "" => String::new(),
        text => format!("## What happened\n{text}\n\n"),
    }
}

fn title(a: &Value) -> String {
    let key = if a.get("is_crash").truthy() { "crash_report_title" } else { "bug_report_title" };
    let find = |s: &asm_i18n::Strings| s.get("ui").and_then(|ui| ui.get(key)).cloned();
    let (_, strings) = asm_i18n::load(&asm_i18n::current_lang());
    find(&strings).or_else(|| find(&asm_i18n::english())).unwrap_or_else(|| key.into())
}

/// The whole report in a file of its own.
struct Written {
    path: String,
    info: SystemInfo,
    snapshot: Option<Snapshot>,
}

/// Err is the answer that says why not.
fn write(ctx: &Ctx, machine: &Machine, a: &Value) -> Result<Written, Value> {
    let info = machine.collect();
    let snapshot = ctx.taken.get(text(a, "snapshot_id"));
    let report = description(a) + &info.report(text(a, "traceback"), snapshot.as_ref());
    match machine.write_report(&report) {
        Ok(path) => Ok(Written { path, info, snapshot }),
        Err(e) => {
            let e = crate::os_error(&e, Path::new(&machine.reports_dir()));
            Err(dict! {"write_error" => format!("Could not write diagnostic file: {e}")}.into())
        }
    }
}

/// `{traceback, live, snapshot_id}` -> `{text, gh_ready, snapshot_id}`. `live`
/// notes what is playing now, unless `snapshot_id` did already.
fn build(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let machine = Machine::new();
    let mut id = text(a, "snapshot_id").to_string();
    let mut snapshot = ctx.taken.get(&id);
    if snapshot.is_none() && a.get("live").truthy() {
        let new = machine.snapshot();
        id = ctx.taken.put(new.clone());
        snapshot = Some(new);
    }
    let (ready, report) = std::thread::scope(|s| {
        let ready = s.spawn(|| machine.gh_ready());
        let report = machine.collect().report(text(a, "traceback"), snapshot.as_ref());
        (ready.join().unwrap_or(false), report)
    });
    Ok(dict! {"text" => report, "gh_ready" => ready, "snapshot_id" => id}.into())
}

/// `{description, traceback, is_crash, snapshot_id}` -> `{url, path,
/// too_long, short}`, or `{write_error}`. A URL without the text, which would
/// make it `too_long`, needs `short` pasted.
fn open_github(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let w = match write(ctx, &Machine::new(), a) {
        Ok(w) => w,
        Err(answer) => return Ok(answer),
    };
    let short = description(a) + &w.info.short_report(text(a, "traceback"), &w.path, w.snapshot.as_ref());
    let title = title(a);
    let url = github_issue_url(&title, &short);
    let too_long = url.len() > LONGEST_URL;
    let url = if too_long { github_issue_url(&title, "") } else { url };
    Ok(dict! {"url" => url, "path" => w.path, "too_long" => too_long, "short" => short}.into())
}

/// The same with the GitHub CLI -> `{issue_url, path}`, no URL when it failed.
fn submit(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let machine = Machine::new();
    let w = match write(ctx, &machine, a) {
        Ok(w) => w,
        Err(answer) => return Ok(answer),
    };
    let short = description(a) + &w.info.short_report(text(a, "traceback"), "", w.snapshot.as_ref());
    let url = machine.submit(&title(a), &short, &w.path).unwrap_or_default();
    Ok(dict! {"issue_url" => url, "path" => w.path}.into())
}

/// `{path}`: shows a written report in the file manager.
fn open_folder(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let shown = text(a, "path");
    let path = Path::new(shown);
    let folder = Machine::new().reports_dir();
    // A plain name in that folder, with no way out of it.
    let ours = path.parent() == Some(Path::new(&folder)) && path.file_name().is_some();
    if !ours {
        return Err(format!("not a report: {}", Value::from(shown).dumps_js()));
    }
    if ctx.mac {
        let show = (ctx.spawn)(&["open", "-R", shown], "");
        return show.map(|()| true.into()).map_err(|e| e.to_string());
    }
    let show = [
        "dbus-send",
        "--session",
        "--print-reply",
        "--dest=org.freedesktop.FileManager1",
        "/org/freedesktop/FileManager1",
        "org.freedesktop.FileManager1.ShowItems",
        &format!("array:string:file://{shown}"),
        "string:",
    ];
    let shown = (ctx.spawn)(&show, "").or_else(|_| ctx.open(&folder));
    shown.map(|()| true.into()).map_err(|e| e.to_string())
}

/// The crash of an earlier run, or Null.
fn crash(_: &Arc<Ctx>, _: &Value) -> Answer {
    Ok(Machine::new().read_crash_report().unwrap_or_default())
}

fn clear_crash(_: &Arc<Ctx>, _: &Value) -> Answer {
    Machine::new().clear_crash_report();
    Ok(true.into())
}

pub(crate) const CALLS: &[Call] = &[
    Call::plain("report.build", build),
    Call::with_args("report.open_github", open_github),
    Call::with_args("report.submit_gh", submit),
    Call::with_args("report.open_folder", open_folder),
    Call::plain("report.crash", crash),
    Call::plain("report.clear_crash", clear_crash),
];

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testing;

    #[test]
    fn folders() {
        let (t, _home) = testing::at_home();
        let folder = Machine::new().reports_dir();
        let open = |path: String| t.call("report.open_folder", dict! {"path" => path});
        for bad in ["/etc/passwd".into(), String::new(), folder.clone(), format!("{folder}/.."), format!("{folder}/../x")] {
            assert!(open(bad.clone()).is_err(), "{bad}");
        }
        open(format!("{folder}/bug-report-1.md")).unwrap();
        assert!(t.spawned()[0].ends_with("/bug-report-1.md string:"));
    }

    #[test]
    fn crashes() {
        let (t, _home) = testing::at_home();
        assert_eq!(t.call("report.crash", Value::Null), Ok(Value::Null));
        Machine::new().write_crash_report("Traceback", "gui");
        let crash = t.call("report.crash", Value::Null).unwrap();
        assert_eq!(crash.get("traceback").as_str(), Some("Traceback"));
        t.call("report.clear_crash", Value::Null).unwrap();
        assert_eq!(t.call("report.crash", Value::Null), Ok(Value::Null));
    }

    #[test]
    fn texts() {
        let (_t, _home) = testing::at_home();
        assert_eq!(description(&dict! {"description" => " it broke\n"}.into()), "## What happened\nit broke\n\n");
        assert_eq!(description(&Value::Null), "");
        assert_ne!(title(&Value::Null), "bug_report_title");
        assert_ne!(title(&dict! {"is_crash" => true}.into()), title(&Value::Null));
        let taken = Taken::default();
        let snapshot = Snapshot { taken_at: "now".into(), playing: "x".into(), routing_log: String::new() };
        let id = taken.put(snapshot.clone());
        assert_eq!(taken.get(&id), Some(snapshot.clone()));
        let newer = taken.put(snapshot);
        assert!(taken.get(&id).is_none() && taken.get(&newer).is_some() && taken.get("").is_none());
    }
}
