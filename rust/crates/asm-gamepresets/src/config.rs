//! `game_presets.json`: `{"enabled": bool, "games": {key: {"title", "preset"}}}`.

use crate::{Game, match_preset};
use asm_base::{Dict, Value, assets, dict};
use std::io;
use std::path::{Path, PathBuf};

/// This one file follows `$XDG_CONFIG_HOME`.
pub fn config_file() -> PathBuf {
    let base = std::env::var_os("XDG_CONFIG_HOME").filter(|v| !v.is_empty());
    base.map_or_else(|| assets::home().join(".config"), PathBuf::from)
        .join("arctis_manager/game_presets.json")
}

/// What the user chose for a game.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Association {
    /// Nothing: the preset named like the game, if there is one.
    Automatic,
    /// Do not change the preset.
    Keep,
    Preset(String),
}

#[derive(Debug, Default, PartialEq)]
pub struct Config {
    pub enabled: bool,
    games: Dict,
}

impl Config {
    /// The defaults when the file cannot be read.
    pub fn load(path: &Path) -> Config {
        let raw = std::fs::read_to_string(path).ok().and_then(|s| Value::loads(&s).ok());
        let raw = raw.unwrap_or(Value::Null);
        let mut games = raw.get("games").as_dict().cloned().unwrap_or_default();
        games.retain(|_, v| v.as_dict().is_some());
        Config { enabled: raw.get("enabled").truthy(), games }
    }

    /// Replaces the file in one go.
    pub fn save(&self, path: &Path) -> io::Result<()> {
        let mut text = String::new();
        let all = dict! {"enabled" => self.enabled, "games" => self.games.clone()};
        indented(&all.into(), "\n", &mut text);
        if let Some(dir) = path.parent() {
            std::fs::create_dir_all(dir)?;
        }
        let tmp = path.with_extension("json.tmp");
        std::fs::write(&tmp, text)?;
        std::fs::rename(&tmp, path)
    }

    pub fn association(&self, key: &str) -> Association {
        match self.games.get(key).map(|g| g.get("preset").as_str()) {
            None => Association::Automatic,
            Some(None) => Association::Keep,
            Some(Some(p)) => Association::Preset(p.into()),
        }
    }

    pub fn associate(&mut self, key: &str, title: &str, a: Association) {
        let preset = match a {
            Association::Automatic => {
                self.games.shift_remove(key);
                return;
            }
            Association::Keep => None,
            Association::Preset(p) => Some(p),
        };
        self.games.insert(key.into(), dict! {"title" => title, "preset" => preset}.into());
    }

    /// The preset for `game` among `presets`; None to leave it as it is.
    pub fn target_preset(&self, game: &Game, presets: &[String]) -> Option<String> {
        match self.association(&game.key) {
            Association::Preset(p) => Some(p),
            Association::Keep => None,
            Association::Automatic => match_preset(&game.title, presets).map(str::to_string),
        }
    }
}

/// `json.dumps(v, indent=2, ensure_ascii=False)`; `line` starts a line at
/// this depth.
fn indented(v: &Value, line: &str, out: &mut String) {
    let deeper = format!("{line}  ");
    let (open, close, items): (_, _, Vec<(Option<&String>, &Value)>) = match v {
        Value::Dict(d) => ('{', '}', d.iter().map(|(k, v)| (Some(k), v)).collect()),
        Value::List(l) => ('[', ']', l.iter().map(|v| (None, v)).collect()),
        Value::Str(_) => return out.push_str(&v.dumps_js()),
        v => return out.push_str(&v.dumps()),
    };
    out.push(open);
    for (i, (k, v)) in items.iter().enumerate() {
        if i > 0 {
            out.push(',');
        }
        out.push_str(&deeper);
        if let Some(k) = k {
            out.push_str(&Value::from(*k).dumps_js());
            out.push_str(": ");
        }
        indented(v, &deeper, out);
    }
    if !items.is_empty() {
        out.push_str(line);
    }
    out.push(close);
}

/// Whether games get their presets by themselves.
pub fn is_enabled() -> bool {
    Config::load(&config_file()).enabled
}

pub fn set_enabled(on: bool) -> io::Result<()> {
    let path = config_file();
    Config { enabled: on, ..Config::load(&path) }.save(&path)
}

pub fn association(key: &str) -> Association {
    Config::load(&config_file()).association(key)
}

pub fn set_association(key: &str, title: &str, a: Association) -> io::Result<()> {
    let path = config_file();
    let mut c = Config::load(&path);
    c.associate(key, title, a);
    c.save(&path)
}

/// See [`Config::target_preset`].
pub fn target_preset(game: &Game, presets: &[String]) -> Option<String> {
    Config::load(&config_file()).target_preset(game, presets)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn defaults() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("cfg/game_presets.json");
        assert_eq!(Config::load(&path), Config::default());
        Config { enabled: true, ..Default::default() }.save(&path).unwrap();
        assert!(Config::load(&path).enabled);
        assert_eq!(std::fs::read_dir(path.parent().unwrap()).unwrap().count(), 1, "left-overs");
        for broken in ["{broken", "[]", "3", ""] {
            std::fs::write(&path, broken).unwrap();
            assert_eq!(Config::load(&path), Config::default());
        }
    }

    /// The file stays what earlier versions write and read.
    #[test]
    fn file_format() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("game_presets.json");
        let old = r#"{"enabled": true, "games": {"steam:2": {"title": "B", "preset": "PB"}, "bad": 3}}"#;
        std::fs::write(&path, old).unwrap();
        let mut c = Config::load(&path);
        c.associate("steam:1", "Pokémon \"1\"", Association::Keep);
        c.save(&path).unwrap();
        let want = r#"{
  "enabled": true,
  "games": {
    "steam:2": {
      "title": "B",
      "preset": "PB"
    },
    "steam:1": {
      "title": "Pokémon \"1\"",
      "preset": null
    }
  }
}"#;
        assert_eq!(std::fs::read_to_string(&path).unwrap(), want);
        assert_eq!(Config::load(&path), c);
        c.associate("steam:2", "", Association::Automatic);
        c.associate("steam:1", "", Association::Automatic);
        c.save(&path).unwrap();
        let empty = "{\n  \"enabled\": true,\n  \"games\": {}\n}";
        assert_eq!(std::fs::read_to_string(&path).unwrap(), empty);
    }

    #[test]
    fn target() {
        let g = Game { key: "steam:1".into(), title: "Elden Ring".into(), pid: None };
        let presets = ["Elden Ring".to_string()];
        let mut c = Config::default();
        for (a, want) in [
            (Association::Automatic, Some("Elden Ring")),
            (Association::Preset("Footsteps".into()), Some("Footsteps")),
            (Association::Keep, None),
            (Association::Automatic, Some("Elden Ring")),
        ] {
            c.associate(&g.key, &g.title, a.clone());
            assert_eq!(c.association(&g.key), a);
            assert_eq!(c.target_preset(&g, &presets).as_deref(), want);
        }
    }
}
