//! The game running on the Mac. There is no audio stream per program to look
//! at, and no reading another program's environment, so this goes by where
//! the running programs are:
//!
//! - in the folder of a game Steam installed: `steam:<appid>`, as on Linux,
//!   so that a preset follows the game there and back;
//! - in an app that calls itself a game: `app:<bundle id>`.
//!
//! A Steam game goes first, then the one started last.

use crate::Game;
use crate::games::vdf_root;
use asm_base::{Value, assets};
use asm_macos::processes::{self, Bundle};
use std::collections::HashMap;
use std::path::{Path, PathBuf};

/// Apps that call themselves games, but start them or stream them from
/// elsewhere; some go on running in the background.
const LAUNCHERS: [&str; 12] = [
    "com.valvesoftware.steam",
    "com.apple.games",
    "com.epicgames.epicgameslauncher",
    "net.battle.app",
    "net.battle.bootstrapper",
    "com.blizzard.battle.net",
    "com.gog.galaxy",
    "com.heroicgameslauncher.hgl",
    "com.ea.app",
    "com.ubisoft.connect",
    "tv.parsec.www",
    "com.nvidia.gfnpc.mall",
];

/// Key and title.
type Known = (String, String);

pub struct Finder {
    steam: PathBuf,
    /// What the apps seen are: they do not change while they run.
    apps: HashMap<PathBuf, Option<Known>>,
}

impl Default for Finder {
    fn default() -> Self {
        Finder { steam: assets::home().join("Library/Application Support/Steam"), apps: HashMap::new() }
    }
}

impl Finder {
    /// Steam's library folders.
    fn libraries(&self) -> Vec<PathBuf> {
        let mut found = vec![self.steam.clone()];
        let folders = vdf_root(&self.steam.join("steamapps/libraryfolders.vdf")).unwrap_or_default();
        for folder in folders.values().filter_map(|f| f.get("path").as_str()) {
            let folder = PathBuf::from(folder);
            if !found.contains(&folder) {
                found.push(folder);
            }
        }
        found
    }

    /// The folder of each game Steam installed.
    fn installed(&self) -> Vec<(PathBuf, Known)> {
        let manifests = self.libraries().into_iter().flat_map(|library| {
            let apps = library.join("steamapps");
            let files = std::fs::read_dir(&apps).into_iter().flatten().flatten();
            files.map(move |f| (apps.clone(), f.path()))
        });
        let game = |(apps, file): (PathBuf, PathBuf)| {
            let name = file.file_name()?.to_str()?;
            if !name.starts_with("appmanifest_") || !name.ends_with(".acf") {
                return None;
            }
            let state = vdf_root(&file)?;
            let text = |key: &str| state.get(key).and_then(Value::as_str).map(str::trim).filter(|v| !v.is_empty());
            let id: u64 = text("appid")?.parse().ok()?;
            let folder = text("installdir")?;
            Some((apps.join("common").join(folder), (format!("steam:{id}"), text("name").unwrap_or(folder).into())))
        };
        manifests.filter_map(game).collect()
    }

    fn app(&mut self, executable: &Path) -> Option<Known> {
        let app = processes::bundle_of(executable)?;
        self.apps.entry(app).or_insert_with_key(|app| game_app(&Bundle::read(app)?)).clone()
    }

    pub fn current(&mut self) -> Option<Game> {
        self.among(processes::running())
    }

    fn among(&mut self, running: Vec<(i32, PathBuf)>) -> Option<Game> {
        let installed = self.installed();
        let game = |(pid, exe): (i32, PathBuf)| {
            let steam = installed.iter().find(|(folder, _)| exe.starts_with(folder)).map(|(_, g)| g.clone());
            let from_steam = steam.is_some();
            let (key, title) = steam.or_else(|| self.app(&exe))?;
            Some(((from_steam, pid), Game { key, title, pid: Some(pid.into()) }))
        };
        running.into_iter().filter_map(game).max_by_key(|(rank, _)| *rank).map(|(_, g)| g)
    }
}

fn game_app(b: &Bundle) -> Option<Known> {
    let category = b.category.strip_prefix("public.app-category.")?;
    let game = category == "games" || category.ends_with("-games");
    let launcher = LAUNCHERS.contains(&b.id.to_lowercase().as_str());
    (game && !launcher && !b.id.is_empty()).then(|| (format!("app:{}", b.id), b.name.trim().to_string()))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn app(dir: &Path, name: &str, id: &str, category: &str) -> PathBuf {
        let contents = dir.join(format!("{name}.app/Contents"));
        std::fs::create_dir_all(&contents).unwrap();
        let plist = format!(
            "<plist version=\"1.0\"><dict><key>CFBundleIdentifier</key><string>{id}</string>\
             <key>LSApplicationCategoryType</key><string>public.app-category.{category}</string></dict></plist>"
        );
        std::fs::write(contents.join("Info.plist"), plist).unwrap();
        contents.join("MacOS/run")
    }

    #[test]
    fn steam_games_and_game_apps() {
        let dir = tempfile::tempdir().unwrap();
        let (steam, other) = (dir.path().join("Steam"), dir.path().join("Disk"));
        for library in [&steam, &other] {
            std::fs::create_dir_all(library.join("steamapps")).unwrap();
        }
        let folders = format!(r#""libraryfolders" {{ "0" {{ "path" "{}" }} }}"#, other.display());
        std::fs::write(steam.join("steamapps/libraryfolders.vdf"), folders).unwrap();
        let manifest = r#""AppState" { "appid" "570" "name" "Dota 2" "installdir" "dota 2 beta" }"#;
        std::fs::write(other.join("steamapps/appmanifest_570.acf"), manifest).unwrap();
        let dota = other.join("steamapps/common/dota 2 beta/bin/dota2");
        let chess = app(dir.path(), "Chess", "a.chess", "board-games");
        let go = app(dir.path(), "Go", "a.go", "games");
        let launcher = app(dir.path(), "Steam", "com.valvesoftware.Steam", "games");
        let mail = app(dir.path(), "Mail", "a.mail", "productivity");

        let mut finder = Finder { steam, apps: HashMap::new() };
        let mut key = |running: &[(i32, &PathBuf)]| {
            finder.among(running.iter().map(|(pid, p)| (*pid, p.to_path_buf())).collect()).map(|g| (g.key, g.title))
        };
        let known = |k: &str, t: &str| Some((k.to_string(), t.to_string()));
        assert_eq!(key(&[(1, &launcher), (2, &mail)]), None);
        assert_eq!(key(&[(3, &chess), (4, &go), (5, &mail)]), known("app:a.go", "Go"));
        assert_eq!(key(&[(3, &dota), (4, &go)]), known("steam:570", "Dota 2"));
    }
}
