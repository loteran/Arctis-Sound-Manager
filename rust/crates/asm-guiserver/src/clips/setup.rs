//! Installing what Clips needs, and removing it again. The page writes the
//! words; these are the answers.

use super::sync;
use crate::{Answer, Ctx};
use asm_base::{Value, dict};
use asm_clips::{BatchError, DepCheck, PackageManager};
use std::sync::Arc;

/// The components and the command that installs those missing.
pub(super) fn probe(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    let checks = asm_clips::probe(ctx.tools.runner.as_ref());
    let row = |(check, present): &(DepCheck, bool)| {
        let argv = check.install_command().unwrap_or_default();
        let packages = asm_clips::packages_in(&argv).join(", ");
        dict! {
            "name" => check.name, "present" => *present, "packages" => packages, "has_argv" => !argv.is_empty(),
        }
    };
    let rows: Vec<_> = checks.iter().map(row).collect();
    let missing: Vec<_> = checks.iter().filter(|(_, ok)| !ok).map(|(c, _)| *c).collect();
    let manual = asm_clips::manual_command(&asm_clips::install_argvs(&missing));
    Ok(dict! {
        "rows" => rows,
        "manual" => manual.unwrap_or_default(),
        "remove_visible" => missing.len() < checks.len(),
        "missing" => missing.len(),
        // Asked by the page since the Python version, which could be in a
        // virtualenv without them.
        "bindings_unreachable" => false,
    }
    .into())
}

/// `{status, …}` when the installation failed, else as [`finish`]
pub(super) fn install(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let run = ctx.tools.runner.as_ref();
    let argvs = asm_clips::install_argvs(&asm_clips::missing_checks(run));
    match asm_clips::run_batch(run, &argvs, false) {
        Ok(()) => finish(ctx, a),
        Err(BatchError::NoPkexec) => Ok(dict! {"status" => "no_pkexec"}.into()),
        Err(BatchError::Failed(said)) => {
            let last = asm_clips::last_line(&said);
            if asm_clips::looks_like_dependency_conflict(&said) {
                let upgrade = PackageManager::detect().map_or("", PackageManager::upgrade_command);
                return Ok(dict! {"status" => "partial_upgrade", "upgrade" => upgrade, "last" => last}.into());
            }
            Ok(dict! {"status" => "failed", "last" => last}.into())
        }
    }
}

/// Switches Clips on once it can run.
pub(super) fn finish(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    if !asm_clips::runtime_ready(ctx.tools.runner.as_ref()) {
        return Ok(dict! {"ready" => false}.into());
    }
    asm_clips::set_enabled(true);
    Ok(dict! {"ready" => true, "active" => sync(ctx)}.into())
}

/// What the question about removing the packages shows.
pub(super) fn remove_preview(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    let (argvs, packages) = asm_clips::remove_argvs();
    let mut out = dict! {"has_argvs" => !argvs.is_empty(), "packages" => packages.clone()};
    let Some(first) = argvs.first() else { return Ok(out.into()) };
    let (removable, blocked) = asm_clips::removal_preview(ctx.tools.runner.as_ref(), &packages);
    let is_present = |p: &&String| removable.contains(p) || blocked.iter().any(|(b, _)| b == *p);
    let present: Vec<String> = packages.iter().filter(is_present).cloned().collect();
    let command = if present.is_empty() {
        asm_clips::manual_command(&argvs)
    } else {
        asm_clips::manual_command(&[first.iter().take(2).cloned().chain(present).collect()])
    };
    let held = blocked.into_iter().map(|(package, holders)| dict! {"package" => package, "holders" => holders});
    out.extend(dict! {
        "removable" => removable,
        "blocked" => held.collect::<Vec<_>>(),
        "command" => command.unwrap_or_default(),
    });
    Ok(out.into())
}

/// `{answer: yes|no}` -> `{gone, kept, active}`. Switches Clips off either
/// way; "yes" is for the packages.
pub(super) fn remove(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let run = ctx.tools.runner.as_ref();
    asm_clips::set_enabled(false);
    let (mut gone, mut kept) = (Vec::new(), Vec::new());
    if a.get("answer").as_str() == Some("yes") {
        let mut before = asm_clips::present_names(run);
        match asm_clips::run_batch(run, &asm_clips::remove_argvs().0, true) {
            Ok(()) => {
                before.sort_unstable();
                let after = asm_clips::present_names(run);
                (kept, gone) = before.into_iter().partition(|n| after.contains(n));
            }
            Err(e) => log::info!("clip package removal did not run: {e:?}"),
        }
    }
    Ok(dict! {"gone" => gone, "kept" => kept, "active" => sync(ctx)}.into())
}
