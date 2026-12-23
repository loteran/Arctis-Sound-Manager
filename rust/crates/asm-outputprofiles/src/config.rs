use crate::{Output, read_json};
use asm_base::{Dict, Value, dict};
use indexmap::IndexMap;
use std::io;
use std::path::Path;

/// In `~/.config/arctis_manager`.
pub const CONFIG_FILE: &str = "output_profiles.json";

/// The profile of an output.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Tie {
    /// The output's name when it was tied.
    pub label: String,
    pub profile: String,
}

/// `output_profiles.json`: `{"enabled", "include_volumes", "fallback",
/// "outputs": {key: {"label", "profile"}}}`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Config {
    pub enabled: bool,
    /// Whether an automatic apply sets the profile's volumes.
    pub include_volumes: bool,
    /// The profile for outputs that have none.
    pub fallback: Option<String>,
    /// By the sink's name.
    pub outputs: IndexMap<String, Tie>,
}

impl Default for Config {
    fn default() -> Config {
        Config { enabled: false, include_volumes: true, fallback: None, outputs: IndexMap::new() }
    }
}

impl Config {
    /// The defaults when the file cannot be read.
    pub fn load(path: &Path) -> Config {
        let raw = read_json(path);
        let Some(all) = raw.as_dict() else { return Config::default() };
        let tie = |(key, v): (&String, &Value)| {
            let profile = v.get("profile").as_str()?.to_string();
            let label = v.get("label").as_str().filter(|l| !l.is_empty()).unwrap_or(key).to_string();
            Some((key.clone(), Tie { label, profile }))
        };
        Config {
            enabled: raw.get("enabled").truthy(),
            include_volumes: all.get("include_volumes").is_none_or(Value::truthy),
            fallback: raw.get("fallback").as_str().filter(|p| !p.is_empty()).map(Into::into),
            outputs: raw.get("outputs").as_dict().into_iter().flatten().filter_map(tie).collect(),
        }
    }

    pub fn save(&self, path: &Path) -> io::Result<()> {
        asm_general::atomic_write(path, self.to_value().dumps_indent2().as_bytes())
    }

    pub fn to_value(&self) -> Value {
        let tie = |(key, t): (&String, &Tie)| {
            (key.clone(), dict! {"label" => &t.label, "profile" => &t.profile}.into())
        };
        dict! {
            "enabled" => self.enabled,
            "include_volumes" => self.include_volumes,
            "fallback" => self.fallback.clone(),
            "outputs" => self.outputs.iter().map(tie).collect::<Dict>(),
        }
        .into()
    }

    /// Ties a profile to an output; None unties it.
    pub fn tie(&mut self, output: &Output, profile: Option<&str>) {
        match profile {
            Some(p) => {
                let tie = Tie { label: output.label.clone(), profile: p.into() };
                self.outputs.insert(output.key.clone(), tie);
            }
            None => drop(self.outputs.shift_remove(&output.key)),
        }
    }

    pub fn profile_for(&self, key: &str) -> Option<&str> {
        self.outputs.get(key).map(|t| &t.profile).or(self.fallback.as_ref()).map(String::as_str)
    }
}
