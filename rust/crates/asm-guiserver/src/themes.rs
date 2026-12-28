//! The interface's themes: the built-in ones, the one following the desktop's
//! colours, and the user's (`~/.config/arctis-sound-manager/themes/*.ini`).

use crate::links::{self, Link};
use crate::{Answer, Ctx, Call, os_error};
use asm_base::{Dict, Value, dict, pyfmt};
use indexmap::IndexMap;
use regex::Regex;
use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::{Arc, LazyLock};

pub(crate) const KEYS: [&str; 20] = [
    "BG_MAIN", "BG_SIDEBAR", "BG_CARD", "BG_BUTTON", "BG_BUTTON_HOVER", "BG_SIDEBAR_ACTIVE", "ACCENT",
    "ACCENT2", "TEXT_PRIMARY", "TEXT_SECONDARY", "BORDER", "COLOR_GAME", "COLOR_CHAT", "COLOR_AUX",
    "COLOR_HDMI", "COLOR_AUX2", "TOGGLE_ON", "TOGGLE_OFF", "COLOR_MASTER", "COLOR_MIC",
];

/// Newer than some of the themes around: these may be missing in one.
const OPTIONAL: [&str; 5] = ["COLOR_AUX2", "TOGGLE_ON", "TOGGLE_OFF", "COLOR_MASTER", "COLOR_MIC"];

/// Id, label and colours, in [`KEYS`] order.
const BUILTIN: [(&str, &str, [&str; 20]); 6] = [
    ("steelseries", "SteelSeries", [
        "#16191E", "#1B1E22", "#1C2026", "#2D363E", "#3A4550", "#262B30", "#FB4A00",
        "#FB4A00", "#C8C8C8", "#8D96AA", "#2A3038", "#04C5A8", "#2791CE", "#FB4A00",
        "#9B59B6", "#E4B53C", "#FB4A00", "#2D363E", "#9E9E9E", "#E05A8A",
    ]),
    ("aurora", "Aurora Glass", [
        "#0d0d1f", "#0a0a1a", "#121224", "#1a1a3a", "#252545", "#1e1040", "#7B2FFF",
        "#00D4FF", "#E0DEFF", "#6060AA", "#2a2050", "#7B2FFF", "#00D4FF", "#f472b6",
        "#34d399", "#facc15", "#7B2FFF", "#1a1a3a", "#9E9E9E", "#a3e635",
    ]),
    ("neon", "Neon Pulse", [
        "#07070f", "#050508", "#0b0b15", "#0f0f1e", "#141428", "#0d1f1a", "#00ffcc",
        "#ff00aa", "#C8FFF0", "#2a6655", "#0a2a20", "#00ffcc", "#ff00aa", "#ff6600",
        "#9b59b6", "#ffe600", "#00ffcc", "#0f0f1e", "#9E9E9E", "#00aaff",
    ]),
    ("premium", "Slate Premium", [
        "#131a24", "#0f1520", "#18202c", "#1e2938", "#263344", "#1a2535", "#F59E0B",
        "#EF4444", "#F0EDE8", "#5a6880", "#2a3040", "#F59E0B", "#EF4444", "#3b82f6",
        "#8b5cf6", "#10b981", "#F59E0B", "#1e2938", "#9E9E9E", "#f472b6",
    ]),
    ("arctic", "Arctic", [
        "#111d2c", "#0c1825", "#162030", "#1c2d40", "#24384e", "#142038", "#4cc9f0",
        "#1d6fa4", "#D8EFF8", "#3d6080", "#1a3050", "#4cc9f0", "#0ea5e9", "#06b6d4",
        "#6366f1", "#a78bfa", "#4cc9f0", "#1c2d40", "#9E9E9E", "#94e2d5",
    ]),
    ("matcha_sv", "Matcha SV", [
        "#141a16", "#0f1411", "#1a221c", "#243028", "#2e3d33", "#1f2e24", "#8fbf5a",
        "#c3dd9a", "#f1ecdf", "#7d8f7f", "#2a372d", "#8fbf5a", "#e8a0a8", "#d9b779",
        "#7fb7a4", "#b39ddb", "#8fbf5a", "#243028", "#b8b2a2", "#9ec1e0",
    ]),
];

/// The theme that takes the desktop's colours.
const SYSTEM: &str = "system";

const GROUPS: [(&str, &[&str]); 5] = [
    ("theme_group_backgrounds",
        &["BG_MAIN", "BG_SIDEBAR", "BG_CARD", "BG_BUTTON", "BG_BUTTON_HOVER", "BG_SIDEBAR_ACTIVE"]),
    ("theme_group_accents", &["ACCENT", "ACCENT2", "BORDER"]),
    ("theme_group_text", &["TEXT_PRIMARY", "TEXT_SECONDARY"]),
    ("theme_group_channels",
        &["COLOR_MIC", "COLOR_MASTER", "COLOR_GAME", "COLOR_CHAT", "COLOR_AUX", "COLOR_AUX2", "COLOR_HDMI"]),
    ("theme_group_toggles", &["TOGGLE_ON", "TOGGLE_OFF"]),
];

/// Key -> `#rrggbb`, in [`KEYS`] order.
type Colors = IndexMap<String, String>;

fn builtin(id: &str) -> Option<Colors> {
    let (_, _, colors) = BUILTIN.iter().find(|t| t.0 == id)?;
    Some(KEYS.iter().zip(colors).map(|(k, v)| (k.to_string(), v.to_string())).collect())
}

fn is_builtin(id: &str) -> bool {
    id == SYSTEM || BUILTIN.iter().any(|t| t.0 == id)
}

fn default_color(key: &str) -> &'static str {
    KEYS.iter().position(|k| *k == key).map_or("#000000", |i| BUILTIN[0].2[i])
}

/// What stands for a key a theme does not have.
fn missing_color(key: &str, colors: &Colors) -> String {
    let like = match key {
        "TOGGLE_ON" => "ACCENT",
        "TOGGLE_OFF" => "BG_BUTTON",
        "COLOR_MIC" => "COLOR_MASTER",
        _ => "",
    };
    colors.get(like).cloned().unwrap_or_else(|| default_color(key).into())
}

fn is_color(s: &str) -> bool {
    s.strip_prefix('#').is_some_and(|h| h.len() == 6 && h.bytes().all(|b| b.is_ascii_hexdigit()))
}

fn to_value(colors: &Colors) -> Value {
    Value::Dict(colors.iter().map(|(k, v)| (k.clone(), v.into())).collect())
}

/// macOS's own palette, for its light or dark appearance and the accent
/// colour chosen there.
#[cfg(target_os = "macos")]
fn mac_colors(dark: bool, accent: Rgb) -> Colors {
    let mut colors = builtin("steelseries").unwrap_or_default();
    let shades = if dark {
        ["#1e1e1e", "#181818", "#2a2a2a", "#3a3a3c", "#48484a", "#ffffff", "#a1a1a6", "#3f3f42"]
    } else {
        ["#f5f5f7", "#e8e8ed", "#ffffff", "#e5e5ea", "#d1d1d6", "#1d1d1f", "#6e6e73", "#d2d2d7"]
    };
    let keys = [
        "BG_MAIN", "BG_SIDEBAR", "BG_CARD", "BG_BUTTON", "BG_BUTTON_HOVER", "TEXT_PRIMARY", "TEXT_SECONDARY",
        "BORDER",
    ];
    for (key, shade) in keys.into_iter().zip(shades) {
        colors.insert(key.into(), shade.into());
    }
    let window = parse_rgb(shades[0]).unwrap_or_default();
    colors.insert("BG_SIDEBAR_ACTIVE".into(), mix(window, accent, 0.25));
    colors.insert("TOGGLE_OFF".into(), shades[4].into());
    for key in ["ACCENT", "ACCENT2", "TOGGLE_ON"] {
        colors.insert(key.into(), hex(accent));
    }
    colors
}

/// The colours of "Follow the system".
fn desktop_colors(ctx: &Ctx) -> Colors {
    #[cfg(target_os = "macos")]
    if ctx.mac {
        let (dark, accent) = asm_macos::appearance::current();
        return mac_colors(dark, accent);
    }
    system_colors(&ctx.xdg_config)
}

/// The colours a page sent.
fn from_value(v: &Value) -> Result<Colors, String> {
    let entries = v.as_dict().into_iter().flatten();
    entries
        .map(|(k, v)| match v {
            Value::Str(s) => Ok((k.clone(), s.clone())),
            v => Err(format!("Invalid color for {k}: {}", pyfmt::repr(v))),
        })
        .collect()
}

/// An ini whose keys keep their case; anything unreadable in it is skipped.
fn parse_ini(text: &str) -> HashMap<String, HashMap<String, String>> {
    let mut sections = HashMap::new();
    let mut section = None;
    for line in text.lines().map(str::trim).filter(|l| !l.is_empty() && !l.starts_with(['#', ';'])) {
        if let Some(name) = line.strip_prefix('[').and_then(|l| l.strip_suffix(']')) {
            sections.insert(name.to_string(), HashMap::new());
            section = Some(name);
        } else if let Some((k, v)) = line.split_once(['=', ':']).filter(|(k, _)| !k.is_empty())
            && let Some(s) = section.and_then(|s| sections.get_mut(s))
        {
            s.insert(k.trim().to_string(), v.trim().to_string());
        }
    }
    sections
}

// ── the desktop's colours ───────────────────────────────────────────────────

type Rgb = [f64; 3];

/// `#rrggbb`, or KDE's `r,g,b[,a]`.
fn parse_rgb(s: &str) -> Option<Rgb> {
    let s = s.trim();
    if is_color(s) {
        let v = u32::from_str_radix(&s[1..], 16).ok()?;
        return Some([v >> 16, v >> 8 & 0xff, v & 0xff].map(f64::from));
    }
    let mut parts = s.split(',').map(|p| p.trim().parse::<u8>().map(f64::from).ok());
    Some([parts.next()??, parts.next()??, parts.next()??])
}

fn hex(c: Rgb) -> String {
    let [r, g, b] = c.map(|v| v as u8);
    format!("#{r:02x}{g:02x}{b:02x}")
}

fn mix(a: Rgb, b: Rgb, amount: f64) -> String {
    let at = |i: usize| pyfmt::round_even(a[i] + (b[i] - a[i]) * amount);
    hex([at(0), at(1), at(2)])
}

fn system_colors(config: &Path) -> Colors {
    let mut colors = builtin("steelseries").unwrap_or_default();
    let Ok(text) = std::fs::read(config.join("kdeglobals")) else { return colors };
    let ini = parse_ini(&String::from_utf8_lossy(&text));
    let get = |section: &str, key: &str| parse_rgb(ini.get(section)?.get(key)?);
    let (Some(window), Some(text), Some(button), Some(accent)) = (
        get("Colors:Window", "BackgroundNormal"),
        get("Colors:Window", "ForegroundNormal"),
        get("Colors:Button", "BackgroundNormal"),
        get("Colors:Selection", "BackgroundNormal"),
    ) else {
        return colors;
    };
    let link = get("Colors:View", "ForegroundLink").unwrap_or(accent);
    let lightness = (window.into_iter().fold(0.0, f64::max) + window.into_iter().fold(255.0, f64::min)) / 2.0;
    let (black, white) = ([0.0; 3], [255.0; 3]);
    let (toward, away) = if lightness < 128.0 { (white, black) } else { (black, white) };
    for (key, color) in [
        ("BG_MAIN", hex(window)),
        ("BG_SIDEBAR", mix(window, away, 0.18)),
        ("BG_CARD", mix(window, toward, 0.05)),
        ("BG_BUTTON", hex(button)),
        ("BG_BUTTON_HOVER", mix(button, toward, 0.10)),
        ("BG_SIDEBAR_ACTIVE", mix(window, accent, 0.25)),
        ("ACCENT", hex(accent)),
        ("ACCENT2", hex(link)),
        ("TEXT_PRIMARY", hex(text)),
        ("TEXT_SECONDARY", mix(text, window, 0.40)),
        ("BORDER", mix(window, text, 0.15)),
        ("TOGGLE_ON", hex(accent)),
        ("TOGGLE_OFF", hex(button)),
    ] {
        colors.insert(key.into(), color);
    }
    colors
}

// ── the user's themes ───────────────────────────────────────────────────────

struct UserTheme {
    id: String,
    label: String,
    colors: Colors,
}

fn user_dir(config: &Path) -> PathBuf {
    config.join("arctis-sound-manager/themes")
}

/// The themes' files and ids, sorted; those named like a built-in one are not
/// themes.
fn user_files(dir: &Path) -> Vec<(PathBuf, String)> {
    let entries = std::fs::read_dir(dir).into_iter().flatten().flatten().map(|e| e.path());
    let mut files: Vec<_> = entries
        .filter_map(|p| {
            let id = p.file_name()?.to_str()?.strip_suffix(".ini")?.to_string();
            Some((p, id))
        })
        .collect();
    files.sort();
    files.retain(|(_, id)| {
        let ok = !is_builtin(id);
        if !ok {
            log::warn!("Skipping user theme {id}: conflicts with builtin");
        }
        ok
    });
    files
}

fn user_themes(dir: &Path) -> Vec<UserTheme> {
    let load = |(path, id): (PathBuf, String)| {
        let text = std::fs::read(&path)
            .inspect_err(|e| log::warn!("Failed to load user theme {}: {e}", path.display()))
            .ok()?;
        let ini = parse_ini(&String::from_utf8_lossy(&text));
        let get = |s: &str, k: &str| ini.get(s)?.get(k).cloned();
        let mut colors = Colors::new();
        for key in KEYS {
            let color = get("colors", key).filter(|c| is_color(c));
            let color = color.unwrap_or_else(|| missing_color(key, &colors));
            colors.insert(key.into(), color);
        }
        Some(UserTheme { label: get("theme", "name").unwrap_or_else(|| id.clone()), id, colors })
    };
    user_files(dir).into_iter().filter_map(load).collect()
}

fn slugify(label: &str) -> String {
    static OTHER: LazyLock<Regex> = LazyLock::new(|| Regex::new("[^a-z0-9]+").expect("a valid regex"));
    let lower = label.to_lowercase();
    match OTHER.replace_all(&lower, "-").trim_matches('-') {
        "" => "custom".into(),
        s => s.into(),
    }
}

/// The text of a theme's file. A `%` must be one that Python's ConfigParser
/// takes.
fn theme_ini(label: &str, color: impl Fn(&str) -> String) -> Result<String, String> {
    static ESCAPES: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"%\(([^)]+)\)s").expect("a valid regex"));
    let rest = label.replace("%%", "");
    if let Some(at) = ESCAPES.replace_all(&rest, "").chars().position(|c| c == '%') {
        let label = pyfmt::repr_str(label);
        return Err(format!("invalid interpolation syntax in {label} at position {at}"));
    }
    let colors: String = KEYS.iter().map(|k| format!("{k} = {}\n", color(k))).collect();
    Ok(format!("[theme]\nname = {}\n\n[colors]\n{colors}\n", label.replace('\n', "\n\t")))
}

/// The id names a file: nothing that could leave the directory.
fn check_id(id: &str) -> Result<(), String> {
    if id.is_empty() || id.starts_with('.') || id.contains(['/', '\0']) {
        return Err(format!("Invalid theme id: {}", pyfmt::repr_str(id)));
    }
    Ok(())
}

/// Writes a theme, a new one unless `id` names it, and returns its id.
fn save_theme(dir: &Path, label: &str, colors: &Colors, id: Option<&str>) -> Result<String, String> {
    if let Some((k, v)) = colors.iter().find(|(_, v)| !is_color(v)) {
        return Err(format!("Invalid color for {k}: {}", pyfmt::repr_str(v)));
    }
    let id = match id {
        Some(id) => {
            check_id(id)?;
            id.to_string()
        }
        None => {
            let taken: Vec<_> = user_files(dir).into_iter().map(|(_, id)| id).collect();
            let base = slugify(label);
            let numbered = (2..).map(|n| format!("{base}-{n}"));
            let mut ids = std::iter::once(base.clone()).chain(numbered);
            ids.find(|id| !is_builtin(id) && !taken.contains(id)).unwrap_or(base.clone())
        }
    };
    let text = theme_ini(label, |k| colors.get(k).cloned().unwrap_or_else(|| default_color(k).into()))?;
    let path = dir.join(format!("{id}.ini"));
    std::fs::create_dir_all(dir)
        .map_err(|e| os_error(&e, dir))
        .and_then(|()| std::fs::write(&path, text).map_err(|e| os_error(&e, &path)))
        .map_err(|e| format!("Cannot save theme: {e}"))?;
    Ok(id)
}

fn delete_theme(dir: &Path, id: &str) -> Result<(), String> {
    if is_builtin(id) {
        return Err(format!("Cannot delete builtin theme: {}", pyfmt::repr_str(id)));
    }
    check_id(id)?;
    let path = dir.join(format!("{id}.ini"));
    match std::fs::remove_file(&path) {
        Err(e) if e.kind() != std::io::ErrorKind::NotFound => Err(os_error(&e, &path)),
        _ => Ok(()),
    }
}

/// Saves the theme in a file's `text`; `stem`, the file's name, is its label
/// when it has none.
fn import_ini(dir: &Path, text: &str, stem: &str) -> Result<String, String> {
    let ini = parse_ini(text);
    let given = ini.get("colors").ok_or("Missing [colors] section")?;
    let mut colors = Colors::new();
    for key in KEYS {
        let color = match given.get(key).map_or("", String::as_str) {
            "" if OPTIONAL.contains(&key) => missing_color(key, &colors),
            c if is_color(c) => c.into(),
            _ => return Err(format!("Invalid or missing color for {key}")),
        };
        colors.insert(key.into(), color);
    }
    let label = ini.get("theme").and_then(|t| t.get("name")).map_or(stem, String::as_str);
    save_theme(dir, label, &colors, None)
}

// ── arctis-asm://import-theme links ─────────────────────────────────────────

fn shared_colors(v: &Value) -> Result<Colors, String> {
    let given = v.as_dict().ok_or("'colors' must be a JSON object")?;
    let ok = |s: &str| {
        // As a regex's `$` has it.
        let digits = s.strip_suffix('\n').unwrap_or(s).strip_prefix('#').unwrap_or_default();
        matches!(digits.len(), 3 | 6) && digits.bytes().all(|b| b.is_ascii_hexdigit())
    };
    let mut colors = Colors::new();
    for key in KEYS {
        let color = match given.get(key) {
            None if OPTIONAL.contains(&key) => missing_color(key, &colors),
            None => return Err(format!("colors missing key: {key}")),
            Some(Value::Str(s)) if ok(s) => s.clone(),
            Some(v) => return Err(format!("invalid color for {key}: {}", pyfmt::repr(v))),
        };
        colors.insert(key.into(), color);
    }
    Ok(colors)
}

fn is_theme_link(url: &str) -> bool {
    Link::parse(url).is_some_and(|l| l.scheme == links::SCHEME && l.host == "import-theme")
}

fn theme_link(name: &str, colors: &Colors) -> Result<String, String> {
    let colors = shared_colors(&to_value(colors))?;
    let payload = dict! {"v" => 1, "name" => name, "colors" => to_value(&colors)};
    Ok(links::build("import-theme", &payload.into()))
}

/// The name and colours in a link.
fn read_theme_link(url: &str) -> Result<(String, Colors), String> {
    let payload = links::payload(url, Some("import-theme"))?;
    let theme = payload.as_dict().ok_or("payload must be a JSON object")?;
    let name = theme.get("name").ok_or("payload missing 'name'")?;
    let colors = shared_colors(theme.get("colors").ok_or("payload missing 'colors'")?)?;
    Ok((pyfmt::str(name), colors))
}

// ── the API ─────────────────────────────────────────────────────────────────

fn label_of(ctx: &Ctx, id: &str) -> String {
    if id == SYSTEM {
        let (_, strings) = asm_i18n::load(&asm_i18n::current_lang());
        let label = strings.get("ui").and_then(|s| s.get("theme_follow_system"));
        return label.filter(|l| !l.is_empty()).map_or("Follow the system", |l| l).into();
    }
    if let Some((_, label, _)) = BUILTIN.iter().find(|t| t.0 == id) {
        return label.to_string();
    }
    let user = user_themes(&user_dir(&ctx.xdg_config)).into_iter().find(|t| t.id == id);
    user.map_or_else(|| id.into(), |t| t.label)
}

/// The colours of a theme, every key set; the default ones for an unknown
/// theme.
pub(crate) fn colors_of(ctx: &Ctx, id: &str) -> IndexMap<String, String> {
    if id == SYSTEM {
        return desktop_colors(ctx);
    }
    let user = || user_themes(&user_dir(&ctx.xdg_config)).into_iter().find(|t| t.id == id).map(|t| t.colors);
    builtin(id).or_else(user).or_else(|| builtin("steelseries")).unwrap_or_default()
}

fn list(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    let mut user = user_themes(&user_dir(&ctx.xdg_config));
    user.sort_by_key(|t| t.label.to_lowercase());
    let user: Vec<Dict> = user
        .iter()
        .map(|t| dict! {"id" => &t.id, "label" => &t.label, "colors" => to_value(&t.colors)})
        .collect();
    let ids = BUILTIN.map(|t| t.0);
    let mut themes = dict! {SYSTEM => to_value(&desktop_colors(ctx))};
    themes.extend(ids.iter().filter_map(|id| Some((id.to_string(), to_value(&builtin(id)?)))));
    let labels: Dict = BUILTIN.iter().map(|t| (t.0.to_string(), t.1.into())).collect();
    let order: Vec<_> = std::iter::once(SYSTEM).chain(ids).collect();
    Ok(dict! {
        "order" => order, "labels" => labels, "themes" => themes, "user" => user, "keys" => KEYS.to_vec(),
    }
    .into())
}

fn meta(_: &Arc<Ctx>, _: &Value) -> Answer {
    let groups: Vec<_> = GROUPS.iter().map(|(k, keys)| dict! {"key" => *k, "keys" => keys.to_vec()}).collect();
    let label = |k: &str| {
        let name = k.to_lowercase();
        format!("theme_color_{}", name.strip_prefix("color_").unwrap_or(&name))
    };
    let labels: Dict = KEYS.iter().map(|k| (k.to_string(), label(k).into())).collect();
    Ok(dict! {"groups" => groups, "labels" => labels}.into())
}

fn text<'a>(a: &'a Value, key: &str) -> &'a str {
    a.get(key).as_str().unwrap_or_default()
}

fn save(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let id = Some(text(a, "id")).filter(|id| !id.is_empty());
    let colors = from_value(a.get("colors"))?;
    Ok(save_theme(&user_dir(&ctx.xdg_config), text(a, "label"), &colors, id)?.into())
}

fn delete(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    delete_theme(&user_dir(&ctx.xdg_config), text(a, "id")).map(|()| true.into())
}

fn get(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let id = text(a, "id");
    Ok(dict! {"label" => label_of(ctx, id), "colors" => to_value(&colors_of(ctx, id))}.into())
}

fn export(_: &Arc<Ctx>, a: &Value) -> Answer {
    let (name, colors) = (text(a, "name"), from_value(a.get("colors"))?);
    let link = theme_link(name, &colors)?;
    let ini = theme_ini(name, |k| colors.get(k).cloned().unwrap_or_else(|| "#000000".into()))?;
    Ok(dict! {"link" => link, "ini" => ini}.into())
}

/// Writes what the export dialog saves, to the file the user picked.
fn write_file(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let path = ctx.expand(text(a, "path"));
    std::fs::write(&path, text(a, "text")).map_err(|e| os_error(&e, &path))?;
    Ok(path.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default().into())
}

/// A file by its `path`, or its `text` and `stem`.
fn import_file(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let dir = user_dir(&ctx.xdg_config);
    let path = Path::new(text(a, "path"));
    if path.as_os_str().is_empty() {
        return Ok(import_ini(&dir, text(a, "text"), text(a, "stem"))?.into());
    }
    let content = std::fs::read(path).map_err(|e| os_error(&e, path))?;
    let stem = path.file_stem().unwrap_or_default().to_string_lossy();
    Ok(import_ini(&dir, &String::from_utf8_lossy(&content), &stem)?.into())
}

/// `{id, name}`, or `{invalid: true}` for what is no theme link at all.
fn import_link(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let url = text(a, "url");
    if !is_theme_link(url) {
        return Ok(dict! {"invalid" => true}.into());
    }
    let (name, colors) = read_theme_link(url)?;
    let id = save_theme(&user_dir(&ctx.xdg_config), &name, &colors, None)?;
    Ok(dict! {"id" => id, "name" => name}.into())
}

pub(crate) const CALLS: &[Call] = &[
    Call::plain("theme.list", list),
    Call::plain("theme.meta", meta),
    Call::with_args("theme.save", save),
    Call::with_args("theme.delete", delete),
    Call::with_args("theme.get", get),
    Call::with_args("theme.export", export),
    Call::with_args("theme.write_file", write_file),
    Call::with_args("theme.import_file", import_file),
    Call::with_args("theme.import_link", import_link),
];

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testing::{self, parity};

    fn files(dir: &Path) -> Value {
        let read = |(p, id): (PathBuf, String)| (id + ".ini", std::fs::read_to_string(p).unwrap().into());
        Value::Dict(user_files(dir).into_iter().map(read).collect())
    }

    fn check(what: &str, got: Answer, want: &Value) {
        match want.get("err").as_str() {
            // "ValueError: message"
            Some(e) => assert_eq!(got.unwrap_err(), e.split_once(": ").unwrap().1, "{what}"),
            None => assert_eq!(testing::sorted(&got.expect(what)), testing::sorted(want.get("ok")), "{what}"),
        }
    }

    #[test]
    fn parity_with_python() {
        let p = parity("theme_editor");
        let list = |k: &str| p.get(k).as_list().unwrap();
        for s in list("slug") {
            let s = s.as_list().unwrap();
            assert_eq!(slugify(s[0].as_str().unwrap()), s[1].as_str().unwrap());
        }
        let tmp = tempfile::tempdir().unwrap();
        for (i, s) in list("saves").iter().enumerate() {
            let colors = from_value(s.get("colors")).unwrap();
            let got = save_theme(tmp.path(), text(s, "label"), &colors, s.get("id").as_str());
            check(&format!("save {i}"), got.map(Value::from), s.get("result"));
            assert_eq!(testing::sorted(&files(tmp.path())), testing::sorted(s.get("files")), "save {i}");
        }
        for (i, s) in list("imports").iter().enumerate() {
            let tmp = tempfile::tempdir().unwrap();
            let field = |low: &'static str, up: &'static str| s.get(low).as_str().or(s.get(up).as_str()).unwrap();
            let got = import_ini(tmp.path(), field("text", "Text"), field("stem", "Stem"));
            check(&format!("import {i}"), got.map(Value::from), s.get("result"));
            assert_eq!(testing::sorted(&files(tmp.path())), testing::sorted(s.get("files")), "import {i}");
        }
        for (i, l) in list("links").iter().enumerate() {
            let got = theme_link(text(l, "name"), &from_value(l.get("colors")).unwrap());
            check(&format!("link {i}"), got.map(Value::from), l.get("result"));
        }
        for (i, d) in list("decodes").iter().enumerate() {
            let url = text(d, "url");
            assert_eq!(Value::from(is_theme_link(url)), *d.get("is_link"), "decode {i}");
            let got = read_theme_link(url);
            let got = got.map(|(n, c)| dict! {"name" => n, "colors" => to_value(&c)}.into());
            check(&format!("decode {i}"), got, d.get("result"));
        }
    }

    #[test]
    fn ids_stay_in_the_directory() {
        let t = testing::ctx();
        let victim = t.ctx.xdg_config.join("victim.ini");
        std::fs::create_dir_all(user_dir(&t.ctx.xdg_config)).unwrap();
        std::fs::write(&victim, "keep").unwrap();
        for id in ["../../victim", "/etc/x", "..", ".hidden", "a/b", "nul\0"] {
            assert!(t.call("theme.delete", dict! {"id" => id}).is_err(), "{id}");
            let new = dict! {"id" => id, "label" => "x", "colors" => Dict::new()};
            assert!(t.call("theme.save", new).is_err(), "{id}");
        }
        assert_eq!(std::fs::read_to_string(victim).unwrap(), "keep");
    }

    #[test]
    fn follows_the_desktop() {
        let t = testing::ctx();
        let write = |s: &str| std::fs::write(t.ctx.xdg_config.join("kdeglobals"), s).unwrap();
        std::fs::create_dir_all(&t.ctx.xdg_config).unwrap();
        write("[Colors:Window]\nBackgroundNormal=#202020\n");
        assert_eq!(system_colors(&t.ctx.xdg_config), builtin("steelseries").unwrap());
        write("[Colors:Window]\nBackgroundNormal=32,32,32\nForegroundNormal=252,252,252\n\
               [Colors:Button]\nBackgroundNormal=#292c30\n[Colors:Selection]\nBackgroundNormal=61,174,233,255\n");
        let colors = system_colors(&t.ctx.xdg_config);
        for (k, v) in [
            ("BG_MAIN", "#202020"), ("BG_SIDEBAR", "#1a1a1a"), ("BG_CARD", "#2b2b2b"),
            ("ACCENT2", "#3daee9"), ("TEXT_SECONDARY", "#a4a4a4"), ("COLOR_GAME", "#04C5A8"),
        ] {
            assert_eq!(colors[k], v, "{k}");
        }
    }
}
