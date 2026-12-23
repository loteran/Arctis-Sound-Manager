//! The translations: `lang/<code>.ini` shipped with ASM, overridden by the
//! community files in `~/.config/arctis_manager/lang`.

use asm_base::assets;
use indexmap::IndexMap;
use std::collections::BTreeSet;
use std::path::{Path, PathBuf};

/// Section -> key (lower case) -> text, in file order.
pub type Strings = IndexMap<String, IndexMap<String, String>>;

/// `[\w.-]+` and then `=` or `:`, blanks allowed around the key.
fn has_key(line: &str) -> bool {
    line.split_once(['=', ':']).is_some_and(|(key, _)| {
        let key = key.trim();
        !key.is_empty() && key.chars().all(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '.' | '-'))
    })
}

/// Translators' editors wrap long texts: a line at column 0 that is no key,
/// comment or section belongs to the line before it.
fn unwrap_lines(text: &str) -> Vec<String> {
    let mut out: Vec<String> = Vec::new();
    for line in text.split_terminator('\n').map(|l| l.trim_end_matches('\r')) {
        let spilled = !line.trim().is_empty()
            && !line.starts_with([' ', '\t'])
            && !line.trim_start().starts_with([';', '#', '['])
            && !has_key(line);
        match out.last_mut() {
            Some(last) if spilled => {
                last.truncate(last.trim_end_matches([' ', '\t']).len());
                last.push(' ');
                last.push_str(line);
            }
            _ => out.push(line.to_string()),
        }
    }
    out
}

/// Parses an ini text as Python's RawConfigParser does; None when it is not
/// one. A `#` inside a value is kept.
pub fn parse_raw_ini(text: &str) -> Option<Strings> {
    let mut sections = Strings::new();
    // The section and, for continuation lines, the key being read.
    let mut at: Option<(usize, Option<usize>)> = None;
    for line in unwrap_lines(text) {
        let stripped = line.trim();
        if stripped.is_empty() || stripped.starts_with([';', '#']) {
            at = at.map(|(s, _)| (s, None));
            continue;
        }
        if line.starts_with([' ', '\t'])
            && let Some((s, Some(k))) = at
        {
            let value = &mut sections[s][k];
            value.push('\n');
            value.push_str(stripped);
            continue;
        }
        if let Some(name) = stripped.strip_prefix('[').and_then(|s| s.strip_suffix(']')) {
            let section = sections.entry(name.to_string());
            at = Some((section.index(), None));
            section.or_default();
            continue;
        }
        let (s, _) = at?;
        let (key, value) = line.split_once(['=', ':'])?;
        let (k, _) = sections[s].insert_full(key.trim().to_lowercase(), value.trim().to_string());
        at = Some((s, Some(k)));
    }
    Some(sections)
}

/// `parse_raw_ini` with each value cut at `#`, as the interface shows it.
pub fn parse_ini(text: &str) -> Option<Strings> {
    let mut sections = parse_raw_ini(text)?;
    for value in sections.values_mut().flat_map(|s| s.values_mut()) {
        if let Some((text, _)) = value.split_once('#') {
            *value = text.trim().to_string();
        }
    }
    Some(sections)
}

fn read_ini(path: &Path) -> Option<Strings> {
    parse_ini(&String::from_utf8_lossy(&std::fs::read(path).ok()?))
}

fn bundled_dir() -> PathBuf {
    assets::dir("ASM_LANG_DIR", "lang")
}

fn community_dir() -> PathBuf {
    let config = std::env::var_os("XDG_CONFIG_HOME").filter(|d| !d.is_empty());
    config
        .map_or_else(|| assets::home().join(".config"), PathBuf::from)
        .join("arctis_manager/lang")
}

fn lang_file() -> PathBuf {
    assets::config_dir().join(".language")
}

/// The language the user chose, "en" by default.
pub fn current_lang() -> String {
    let saved = std::fs::read_to_string(lang_file()).unwrap_or_default();
    match saved.trim() {
        "" => "en".into(),
        s => s.into(),
    }
}

pub fn save_lang(code: &str) -> std::io::Result<()> {
    std::fs::create_dir_all(assets::config_dir())?;
    std::fs::write(lang_file(), code)
}

/// The shipped English strings, the fallback of every language.
pub fn english() -> Strings {
    read_ini(&bundled_dir().join("en.ini")).unwrap_or_default()
}

/// The strings of `code`, a community file completed by the shipped one, and
/// the language to call them: "en" when the files of `code` are broken, still
/// `code` (with English strings) when it has none yet.
pub fn load(code: &str) -> (String, Strings) {
    load_from(&bundled_dir(), &community_dir(), code)
}

fn load_from(bundled: &Path, community: &Path, code: &str) -> (String, Strings) {
    // The code names a file: nothing that could leave the directory.
    let code = if code.is_empty() || code.contains('/') { "en" } else { code };
    let file = format!("{code}.ini");
    let files = [bundled.join(&file), community.join(&file)];
    let mut layers = files.iter().filter_map(|p| read_ini(p));
    let Some(mut merged) = layers.next() else {
        let lang = if files.iter().any(|p| p.is_file()) { "en" } else { code };
        return (lang.into(), read_ini(&bundled.join("en.ini")).unwrap_or_default());
    };
    for (section, strings) in layers.flatten() {
        merged.entry(section).or_default().extend(strings);
    }
    (code.into(), merged)
}

/// The languages at least a tenth translated, sorted, English always there.
pub fn available_languages() -> Vec<String> {
    languages_in(&[bundled_dir(), community_dir()])
}

fn languages_in(dirs: &[PathBuf]) -> Vec<String> {
    let count = |s: &Strings| s.values().map(IndexMap::len).sum::<usize>();
    let english = dirs.first().and_then(|d| read_ini(&d.join("en.ini")));
    let enough = english.as_ref().map_or(0, count) / 10;
    let mut codes = BTreeSet::from(["en".to_string()]);
    for path in dirs.iter().flat_map(std::fs::read_dir).flatten().flatten().map(|e| e.path()) {
        if path.extension().is_some_and(|e| e == "ini")
            && let Some(code) = path.file_stem().and_then(|s| s.to_str())
            && read_ini(&path).is_some_and(|s| count(&s) >= enough)
        {
            codes.insert(code.to_string());
        }
    }
    codes.into_iter().collect()
}

/// Looks texts up in one language, then in English.
#[derive(Clone, Debug, Default)]
pub struct Translator {
    pub lang: String,
    pub strings: Strings,
    pub english: Strings,
}

impl Translator {
    pub fn load(code: &str) -> Self {
        let (lang, strings) = load(code);
        Translator { lang, strings, english: english() }
    }

    /// The text of `key`, or `key` itself when no language has it.
    pub fn t<'a>(&'a self, section: &str, key: &'a str) -> &'a str {
        let lower = key.to_lowercase();
        [&self.strings, &self.english]
            .into_iter()
            .find_map(|s| s.get(section)?.get(&lower))
            .map_or(key, String::as_str)
    }
}

/// A translator into the user's language.
pub fn translator() -> Translator {
    Translator::load(&current_lang())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn get<'a>(s: &'a Strings, section: &str, key: &str) -> Option<&'a str> {
        Some(s.get(section)?.get(key)?.as_str())
    }

    #[test]
    fn ini() {
        let text = "; note\r\n[a]\r\nKey.One = first # note\r\n  second\r\nlong: starts\r\nand spills\r\n\r\n  stray = 1\r\n[b]\nx=y=z\n[a]\nz=\n";
        let raw = parse_raw_ini(text).unwrap();
        assert_eq!(get(&raw, "a", "key.one"), Some("first # note\nsecond"));
        assert_eq!(get(&raw, "a", "long"), Some("starts and spills"));
        assert_eq!(get(&raw, "a", "stray"), Some("1"));
        assert_eq!(get(&raw, "b", "x"), Some("y=z"));
        assert_eq!(get(&raw, "a", "z"), Some(""));
        let cut = parse_ini(text).unwrap();
        assert_eq!(get(&cut, "a", "key.one"), Some("first"));
        assert!(parse_ini("key = no section").is_none());
        assert!(parse_ini("[a]\n  no value").is_none());
    }

    #[test]
    fn languages() {
        let d = tempfile::tempdir().unwrap();
        let (sys, home) = (d.path().join("sys"), d.path().join("home"));
        for (path, text) in [
            (sys.join("en.ini"), "[s]\na=A\nb=B\n"),
            (sys.join("tr.ini"), "[s]\na=tr\nb=sys\n"),
            (home.join("tr.ini"), "[s]\na=home\n[t]\nc=new\n"),
            (home.join("bad.ini"), "no section"),
            (home.join("xx.ini"), "[s]\na=x\n"),
        ] {
            std::fs::create_dir_all(path.parent().unwrap()).unwrap();
            std::fs::write(path, text).unwrap();
        }
        let load = |code| load_from(&sys, &home, code);
        let (lang, s) = load("tr");
        assert_eq!((lang.as_str(), get(&s, "s", "a"), get(&s, "s", "b")), ("tr", Some("home"), Some("sys")));
        assert_eq!(get(&s, "t", "c"), Some("new"));
        for (code, want) in [("", "en"), ("zz", "zz"), ("bad", "en"), ("../home/xx", "en")] {
            let (lang, s) = load(code);
            assert_eq!((lang.as_str(), get(&s, "s", "a")), (want, Some("A")), "{code}");
        }
        assert_eq!(load("xx").0, "xx");
        assert_eq!(languages_in(&[sys.clone(), home.clone()]), ["en", "tr", "xx"]);
        let t = Translator { lang: "tr".into(), strings: s, english: load("en").1 };
        assert_eq!((t.t("s", "A"), t.t("s", "b"), t.t("s", "Nope")), ("home", "sys", "Nope"));
        let t = Translator { strings: Strings::new(), ..t };
        assert_eq!(t.t("s", "a"), "A");
    }

    #[test]
    fn shipped_files_parse() {
        assert!(available_languages().len() >= 8);
        assert!(english().len() > 5);
    }
}
