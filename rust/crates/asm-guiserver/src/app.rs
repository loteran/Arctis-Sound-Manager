//! Calls every page needs: the program, its settings and its languages.

use crate::{Answer, Call, Ctx, daemon, lock};
use asm_base::{Value, dict};
use std::sync::Arc;

fn info(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    let start = lock(&ctx.start_page).clone();
    let theme = ctx.general().get_str("theme");
    let mut info = dict! {"version" => asm_base::VERSION, "theme" => theme, "start_page" => start};
    if ctx.mac {
        info.insert("platform".into(), "macos".into());
    }
    Ok(info.into())
}

/// The `arctis-asm://` link waiting to be imported, given out once.
fn pending_import(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    Ok(lock(&ctx.pending_import).take().unwrap_or_default().into())
}

fn general_get(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    Ok(ctx.general().to_dict().into())
}

/// `{name, value}`
fn general_set(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let name = a.get("name").as_str().unwrap_or_default();
    let value = match a.get("value") {
        Value::Float(f) if *f == f.trunc() && f.abs() < 1e15 => Value::Int(*f as i64),
        v => v.clone(),
    };
    ctx.general().set(name, value.clone()).map_err(|e| format!("general.set {name}: {e}"))?;
    ctx.hub.publish("settings", dict! {"name" => name, "value" => value});
    Ok(true.into())
}

fn strings(all: asm_i18n::Strings) -> Value {
    let section = |s: indexmap::IndexMap<String, String>| {
        Value::Dict(s.into_iter().map(|(k, v)| (k, v.into())).collect())
    };
    Value::Dict(all.into_iter().map(|(name, s)| (name, section(s))).collect())
}

/// `{lang?}` -> `{lang, strings, en}`
fn i18n_load(_: &Arc<Ctx>, a: &Value) -> Answer {
    let code = a.get("lang").as_str().filter(|c| !c.is_empty()).map(String::from);
    let (lang, texts) = asm_i18n::load(&code.unwrap_or_else(asm_i18n::current_lang));
    let english = strings(asm_i18n::english());
    Ok(dict! {"lang" => lang, "strings" => strings(texts), "en" => english}.into())
}

fn i18n_languages(_: &Arc<Ctx>, _: &Value) -> Answer {
    Ok(asm_i18n::available_languages().into())
}

fn i18n_set(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let (lang, _) = asm_i18n::load(a.get("lang").as_str().unwrap_or_default());
    asm_i18n::save_lang(&lang).map_err(|e| e.to_string())?;
    ctx.hub.publish("language", lang.as_str());
    Ok(lang.into())
}

pub(crate) const CALLS: &[Call] = &[
    Call::plain("app.info", info),
    Call::plain("app.pending_import", pending_import),
    Call::plain("general.get", general_get),
    Call::with_args("general.set", general_set),
    Call::plain("i18n.load", i18n_load),
    Call::plain("i18n.languages", i18n_languages),
    Call::with_args("i18n.set", i18n_set),
    Call::with_args("dbus", daemon::dbus),
    Call::with_args("dac.weather", daemon::weather),
];
