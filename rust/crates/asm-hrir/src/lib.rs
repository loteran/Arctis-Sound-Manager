//! The catalogue of bundled HeSuVi impulse responses: WAV files described by
//! an info.csv next to them.

use asm_base::{Dict, assets, dict};
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

const GROUPS: [(&str, &[&str]); 14] = [
    ("Dolby", &["atmos", "atmos-", "dh-", "dh+", "dh++", "dht", "dht-", "dvs", "dvs+"]),
    ("CMSS-3D", &["cmss_game", "cmss_game-", "cmss_ent", "cmss_ent-", "cmss_rx", "cmss_rx+"]),
    ("SBX Pro Studio", &["sbx100", "sbx100-", "sbx67", "sbx67-", "sbx33", "sbx33-"]),
    ("Sennheiser GSX", &["gsx", "gsx-", "gsx+", "gsx++"]),
    ("DTS Headphone:X", &["dtshx", "dtshx-"]),
    ("Windows Sonic", &["sonic", "sonic-", "sonic+"]),
    ("Razer Surround", &["razer", "razer_fix"]),
    ("Out Of Your Head", &["ooyh0", "ooyh1"]),
    ("Waves NX", &["waves", "waves-"]),
    ("Flux HEar", &["hear"]),
    (
        "OpenAL / DirectSound3D",
        &["oal_dflt", "oal_cia0", "oal_cia1", "oal+", "oal++", "oal+++", "ds3d", "ds3d+", "ds3d++", "ds3d+++"],
    ),
    ("Nahimic", &["nahimic", "nahimic-"]),
    ("Spatial Sound Card", &["ssc_dub", "ssc_hu", "ssc_hu+", "ssc_ny", "ssc_ny+", "ssc_syd", "ssc_syd+"]),
    ("None", &["none"]),
];

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct HrirOption {
    pub id: String,
    pub name: String,
    pub group: &'static str,
    /// "low", "medium" or "high"; None when the file is gone.
    pub cpu_cost: Option<&'static str>,
}

impl HrirOption {
    /// The entry as the D-Bus API lists it.
    pub fn to_dict(&self) -> Dict {
        dict! {"id" => &self.id, "name" => &self.name, "cpu_cost" => self.cpu_cost}
    }
}

/// Where the WAVs and info.csv live.
pub fn dir() -> &'static Path {
    static DIR: OnceLock<PathBuf> = OnceLock::new();
    DIR.get_or_init(|| assets::dir("ASM_HRIR_DIR", "hrir_assets"))
}

/// The file of an id, which must be [`valid`].
pub fn path(id: &str) -> PathBuf {
    wav(dir(), id)
}

fn wav(dir: &Path, id: &str) -> PathBuf {
    dir.join(format!("{id}.wav"))
}

fn cpu_cost(file: &Path) -> Option<&'static str> {
    Some(match file.metadata().ok()?.len() {
        524_288.. => "high",
        131_072.. => "medium",
        _ => "low",
    })
}

/// (id, description) of every entry of info.csv whose file exists.
fn entries(dir: &Path) -> Vec<(String, String)> {
    let csv = std::fs::read(dir.join("info.csv")).unwrap_or_default();
    let csv = String::from_utf8_lossy(&csv);
    let mut out: Vec<(String, String)> = Vec::new();
    for line in csv.trim_start_matches('\u{feff}').lines().filter(|l| !l.starts_with('*')) {
        let mut row = line.split(';').map(str::trim);
        let (Some(id), Some(name)) = (row.next(), row.next()) else { continue };
        if !wav(dir, id).exists() {
            continue;
        }
        match out.iter_mut().find(|(i, _)| i == id) {
            Some(e) => e.1 = name.into(),
            None => out.push((id.into(), name.into())),
        }
    }
    out
}

/// The catalogue, known groups first and the rest as "Other".
pub fn options() -> Vec<HrirOption> {
    options_in(dir())
}

fn options_in(dir: &Path) -> Vec<HrirOption> {
    let mut rest = entries(dir);
    let option = |(id, name): (String, String), group| {
        let cpu_cost = cpu_cost(&wav(dir, &id));
        HrirOption { id, name, group, cpu_cost }
    };
    let mut out = Vec::new();
    for (group, ids) in GROUPS {
        for id in ids {
            if let Some(i) = rest.iter().position(|(r, _)| r == id) {
                out.push(option(rest.remove(i), group));
            }
        }
    }
    out.extend(rest.into_iter().map(|e| option(e, "Other")));
    out
}

pub fn valid(id: &str) -> bool {
    entries(dir()).iter().any(|(i, _)| i == id)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn catalogue() {
        let d = tempfile::tempdir().unwrap();
        let csv = "\u{feff}atmos;Dolby Atmos;x\r\n*note;y\r\nmine; Mine \r\nnofile;z\r\nbroken\r\nnone;No\r\nmine;Mine 2\r\n";
        std::fs::write(d.path().join("info.csv"), csv).unwrap();
        for (id, size) in [("atmos", 600_000), ("mine", 131_072), ("none", 10)] {
            std::fs::write(wav(d.path(), id), vec![0; size]).unwrap();
        }
        let got = options_in(d.path());
        let got: Vec<_> =
            got.iter().map(|o| (o.id.as_str(), o.name.as_str(), o.group, o.cpu_cost.unwrap())).collect();
        assert_eq!(got, [
            ("atmos", "Dolby Atmos", "Dolby", "high"),
            ("none", "No", "None", "low"),
            ("mine", "Mine 2", "Other", "medium"),
        ]);
        assert!(options_in(&d.path().join("missing")).is_empty());
    }

    #[test]
    fn bundled() {
        assert!(options().len() > 50);
        assert!(valid("atmos") && path("atmos").exists());
        assert!(!valid("") && !valid("../hrir_assets/atmos"));
        assert_eq!(
            asm_base::Value::from(options()[0].to_dict()).dumps().split(',').next(),
            Some(r#"{"id": "atmos""#)
        );
    }
}
