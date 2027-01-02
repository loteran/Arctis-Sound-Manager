//! The translations of the tray and the OSD, following the saved language.

use asm_i18n::Strings;
use std::collections::HashSet;
use std::sync::{Mutex, MutexGuard};

struct Loaded {
    /// The code asked for, and the one in use when that could not be read.
    asked: String,
    lang: String,
    strings: Strings,
    english: Strings,
    missing: HashSet<(String, String)>,
}

fn load(asked: String) -> Loaded {
    let (lang, strings) = asm_i18n::load(&asked);
    Loaded { asked, lang, strings, english: asm_i18n::english(), missing: HashSet::new() }
}

pub struct I18n {
    loaded: Mutex<Loaded>,
    /// The language chosen in the window.
    chosen: fn() -> String,
}

impl Default for I18n {
    fn default() -> Self {
        let chosen = asm_i18n::current_lang;
        I18n { loaded: Mutex::new(load(chosen())), chosen }
    }
}

impl I18n {
    /// English, whatever the user chose.
    #[cfg(test)]
    pub fn english() -> I18n {
        let chosen = || "en".to_string();
        I18n { loaded: Mutex::new(load(chosen())), chosen }
    }

    fn lock(&self) -> MutexGuard<'_, Loaded> {
        self.loaded.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// Reloads the strings if another language was chosen meanwhile.
    pub fn refresh(&self) {
        let code = (self.chosen)();
        if self.lock().asked != code {
            let new = load(code);
            *self.lock() = new;
        }
    }

    /// The text in the chosen language, else in English, else the key.
    pub fn t(&self, section: &str, key: &str) -> String {
        let k = key.to_lowercase();
        let mut l = self.lock();
        let find = |s: &Strings| s.get(section).and_then(|s| s.get(&k)).cloned();
        if let Some(v) = find(&l.strings) {
            return v;
        }
        let fallback = find(&l.english);
        if l.missing.insert((section.to_string(), k)) {
            let used = if fallback.is_some() { "en fallback" } else { "key as label" };
            log::warn!("Missing translation [{}] {section}.{key} — using {used}.", l.lang);
        }
        fallback.unwrap_or_else(|| key.to_string())
    }

    pub fn ui(&self, key: &str) -> String {
        self.t("ui", key)
    }
}
