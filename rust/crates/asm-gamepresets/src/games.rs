//! Which game is running, and what it is called.

use crate::parse_vdf;
use asm_base::{Dict, Value, assets};
use asm_clips::{Detector, GameName, Program, is_not_a_game};
use asm_pw::Tools;
use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::Arc;

const STEAM_IDS: [&str; 3] = ["SteamAppId", "SteamGameId", "STEAM_COMPAT_APP_ID"];

/// Launcher helpers that connect to the audio server but are never the game.
const HELPERS: [&str; 5] =
    ["eosoverlayrenderer", "epicwebhelper", "epicgameslauncher", "crashhandler", "gameoverlayui"];

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Game {
    /// `steam:<appid>`, `lutris:<name>`, `heroic:<app>`, `exe:<name>` or
    /// `app:<bundle id>`.
    pub key: String,
    pub title: String,
    pub pid: Option<i64>,
}

/// Finds the running game; the launchers' folders name it.
pub struct Games {
    pub detector: Detector,
    pub steam_roots: Vec<PathBuf>,
    pub heroic_roots: Vec<PathBuf>,
}

type Env = HashMap<String, String>;

fn text(path: &Path) -> Option<String> {
    Some(String::from_utf8_lossy(&std::fs::read(path).ok()?).into_owned())
}

/// The value of `key`, trimmed, unless empty.
fn set<'a>(env: &'a Env, key: &str) -> Option<&'a str> {
    env.get(key).map(|v| v.trim()).filter(|v| !v.is_empty())
}

/// The Steam app the process belongs to; 0 is "none".
fn steam_id(env: &Env) -> Option<u64> {
    STEAM_IDS.iter().find_map(|k| {
        let v = set(env, k).filter(|v| v.bytes().all(|b| b.is_ascii_digit()))?;
        v.parse().ok().filter(|id| *id != 0)
    })
}

/// The contents of a VDF file's one root key.
pub(crate) fn vdf_root(path: &Path) -> Option<Dict> {
    parse_vdf(&text(path)?).into_iter().next()?.1.as_dict().cloned()
}

impl Games {
    pub fn new(tools: Arc<Tools>) -> Games {
        let under = |parts: &[&str]| parts.iter().map(|p| assets::home().join(p)).collect();
        Games {
            detector: Detector::new(tools),
            steam_roots: under(&[
                ".local/share/Steam", ".steam/steam",
                ".var/app/com.valvesoftware.Steam/.local/share/Steam",
            ]),
            heroic_roots: under(&[
                ".config/heroic", ".var/app/com.heroicgameslauncher.hgl/config/heroic",
            ]),
        }
    }

    /// The name in the app's manifest, in any Steam library.
    fn steam_title(&self, id: u64) -> Option<String> {
        self.steam_roots.iter().find_map(|root| {
            let folders = vdf_root(&root.join("steamapps/libraryfolders.vdf")).unwrap_or_default();
            let mut listed: Vec<(&String, &Value)> = folders.iter().collect();
            listed.sort_by_key(|(k, _)| k.parse().unwrap_or(u32::MAX));
            let listed = listed.iter().filter_map(|(_, v)| v.get("path").as_str());
            std::iter::once(root.clone()).chain(listed.map(PathBuf::from)).find_map(|library| {
                let manifest = library.join(format!("steamapps/appmanifest_{id}.acf"));
                title(vdf_root(&manifest)?.get("name")?)
            })
        })
    }

    /// The title in Heroic's library caches.
    fn heroic_title(&self, app: &str) -> Option<String> {
        let files = [
            "store_cache/legendary_library.json", "store_cache/gog_library.json",
            "store_cache/nile_library.json", "sideload_apps/library.json",
        ];
        self.heroic_roots.iter().flat_map(|r| files.map(|f| r.join(f))).find_map(|file| {
            let data = Value::loads(&text(&file)?).ok()?;
            // One list, or several under keys such as "library" or "games".
            let lists: Vec<&Value> = match &data {
                Value::Dict(d) => d.values().collect(),
                other => vec![other],
            };
            let mut games = lists.iter().filter_map(|l| l.as_list()).flatten();
            games.find_map(|g| {
                (g.get("app_name").as_str() == Some(app)).then(|| title(g.get("title"))).flatten()
            })
        })
    }

    /// A game process's key and title.
    pub fn identify(&self, program: Program, env: &Env) -> Game {
        let Program { name, pid } = program;
        let (key, title) = if let Some(id) = steam_id(env) {
            (format!("steam:{id}"), self.steam_title(id).unwrap_or(name))
        } else if let Some(g) = set(env, "GAME_NAME") {
            (format!("lutris:{g}"), g.to_string())
        } else if let Some(app) = set(env, "HEROIC_APP_NAME") {
            (format!("heroic:{app}"), self.heroic_title(app).unwrap_or(name))
        } else {
            (format!("exe:{}", name.to_lowercase()), name)
        };
        Game { key, title, pid }
    }

    /// Whether a launcher or a game runtime started the process.
    fn launched(&self, pid: i64) -> bool {
        self.detector.runs_under_game_runtime(pid) || {
            let env = self.detector.environ(pid);
            steam_id(&env).is_some()
                || set(&env, "GAME_NAME").is_some()
                || set(&env, "HEROIC_APP_NAME").is_some()
        }
    }

    /// A launched game that is connected to the audio server, playing or
    /// not: a title connects long before its first sound.
    fn launched_client(&self) -> Option<Program> {
        self.detector.clients().into_iter().find(|p| {
            let low = p.name.to_lowercase();
            !low.is_empty()
                && !is_not_a_game(&p.name)
                && !HELPERS.iter().any(|h| low.contains(h))
                && p.pid.is_some_and(|pid| self.launched(pid))
        })
    }

    /// The game running now. A stream that only counts for playing on the
    /// Game channel (a voice app routed there, while the game itself plays
    /// elsewhere) gives way to a client a launcher started.
    pub fn current(&self) -> Option<Game> {
        let playing = self.detector.detect_game_process(true);
        let program = match playing {
            Some(p) if p.pid.is_some_and(|pid| self.launched(pid)) => p,
            other => self.launched_client().or(other)?,
        };
        let env = program.pid.map(|pid| self.detector.environ(pid)).unwrap_or_default();
        Some(self.identify(program, &env))
    }

    /// The name to give a clip: the game's title or program; unless `strict`,
    /// of whatever plays sound when no game does.
    pub fn name(&self, strict: bool) -> Option<String> {
        let (name, pid) = match self.current() {
            Some(g) if !g.key.starts_with("exe:") => return Some(g.title),
            Some(g) => (g.title, g.pid),
            None if strict => return None,
            None => {
                let p = self.detector.detect_game_process(false)?;
                (p.name, p.pid)
            }
        };
        let program = pid.filter(|_| names_the_audio_layer(&name)).and_then(|p| self.program(p));
        Some(program.unwrap_or(name))
    }

    /// The process's own file name, without folder or ".exe": "PetitPlanet"
    /// for `X:\Games\PetitPlanet.exe` under Wine.
    fn program(&self, pid: i64) -> Option<String> {
        let args = self.detector.cmdline(pid);
        let file = args.first()?.rsplit(['/', '\\']).next()?.trim();
        let stem = match file.len().checked_sub(4).and_then(|i| file.split_at_checked(i)) {
            Some((stem, ext)) if ext.eq_ignore_ascii_case(".exe") => stem,
            _ => file,
        };
        (!stem.is_empty()).then(|| stem.to_string())
    }
}

fn title(v: &Value) -> Option<String> {
    v.as_str().map(str::trim).filter(|t| !t.is_empty()).map(str::to_string)
}

/// "ALSA plug-in [wine64-preloader]": how the program plays, not which it is.
fn names_the_audio_layer(name: &str) -> bool {
    let low = name.to_lowercase();
    low.starts_with("alsa plug-in")
        || low.contains("wine64-preloader")
        || low.contains("wine-preloader")
}

/// The clips' way to name the running game.
pub fn game_name(tools: Arc<Tools>) -> GameName {
    let games = Games::new(tools);
    Arc::new(move |strict| games.name(strict))
}

#[cfg(test)]
mod tests {
    use super::*;
    use asm_base::{Cmd, Output, RealClock, RunError, Runner, dict};
    use std::sync::Mutex;

    /// The audio server's answers: (name, pid, sink) of streams and clients.
    #[derive(Default)]
    struct Pactl(Mutex<(Vec<Value>, Vec<Value>)>);

    impl Runner for Pactl {
        fn run(&self, cmd: &Cmd) -> Result<Output, RunError> {
            let (streams, clients) = self.0.lock().unwrap().clone();
            let sink = dict! {"index" => 5, "name" => "Arctis_Game", "properties" => Dict::new()};
            let list = match cmd.argv.last().map(String::as_str) {
                Some("sinks") => vec![sink.into()],
                Some("sink-inputs") => streams,
                Some("clients") => clients,
                _ => panic!("unexpected {:?}", cmd.argv),
            };
            Ok(Output { stdout: Value::List(list).dumps().into_bytes(), ..Default::default() })
        }
    }

    struct World {
        dir: tempfile::TempDir,
        pactl: Arc<Pactl>,
        games: Games,
    }

    impl World {
        fn new() -> World {
            let dir = tempfile::tempdir().unwrap();
            let pactl = Arc::new(Pactl::default());
            let tools = Tools::with(pactl.clone(), Arc::new(RealClock), dir.path());
            let detector = Detector { tools: Arc::new(tools), proc_root: dir.path().join("proc") };
            let games = Games {
                detector,
                steam_roots: vec![dir.path().join("steam")],
                heroic_roots: vec![dir.path().join("heroic")],
            };
            World { dir, pactl, games }
        }
        fn write(&self, path: &str, text: &str) {
            let p = self.dir.path().join(path);
            std::fs::create_dir_all(p.parent().unwrap()).unwrap();
            std::fs::write(p, text).unwrap();
        }
        fn process(&self, pid: i64, cmdline: &str, environ: &str) {
            self.write(&format!("proc/{pid}/cmdline"), &format!("{cmdline}\0"));
            self.write(&format!("proc/{pid}/environ"), &format!("LANG=C\0{environ}\0"));
        }
        fn streams(&self, all: &[(&str, i64, i64)]) {
            let one = |(name, pid, sink): &(&str, i64, i64)| {
                let props = dict! {"application.name" => *name, "application.process.id" => pid.to_string()};
                dict! {"index" => 1, "sink" => *sink, "corked" => false, "properties" => props}.into()
            };
            self.pactl.0.lock().unwrap().0 = all.iter().map(one).collect();
        }
        fn clients(&self, all: &[(&str, i64)]) {
            let one = |(name, pid): &(&str, i64)| {
                let props = dict! {"application.name" => *name, "application.process.id" => pid.to_string()};
                dict! {"index" => 1, "properties" => props}.into()
            };
            self.pactl.0.lock().unwrap().1 = all.iter().map(one).collect();
        }
        /// (key, title) of a program with this environment.
        fn identify(&self, name: &str, env: &[(&str, &str)]) -> (String, String) {
            let env = env.iter().map(|(k, v)| (k.to_string(), v.to_string())).collect();
            let g = self.games.identify(Program { name: name.into(), pid: Some(1) }, &env);
            assert_eq!(g.pid, Some(1));
            (g.key, g.title)
        }
        fn current(&self) -> Option<(String, Option<i64>)> {
            self.games.current().map(|g| (g.key, g.pid))
        }
    }

    fn pair(a: &str, b: &str) -> (String, String) {
        (a.into(), b.into())
    }

    #[test]
    fn steam() {
        let w = World::new();
        let library = w.dir.path().join("lib2");
        w.write(
            "steam/steamapps/libraryfolders.vdf",
            &format!(
                "\"libraryfolders\"\n{{\n\t\"0\"\n\t{{\n\t\t\"path\"\t\t\"/nowhere\"\n\t}}\n\
                 \t\"1\"\n\t{{\n\t\t\"path\"\t\t\"{}\"\n\t\t\"apps\" {{ \"1245620\" \"1\" }}\n\t}}\n}}\n",
                library.display()
            ),
        );
        w.write(
            "lib2/steamapps/appmanifest_1245620.acf",
            "\"AppState\"\n{\n\t\"appid\"\t\"1245620\"\n\t\"name\"\t\"ELDEN RING\"\n}\n",
        );
        for k in STEAM_IDS {
            assert_eq!(w.identify("er.exe", &[(k, "1245620")]), pair("steam:1245620", "ELDEN RING"));
        }
        assert_eq!(w.identify("Hades", &[("SteamAppId", "1145360")]), pair("steam:1145360", "Hades"));
        for none in ["0", "", "x1", "99999999999999999999999"] {
            assert_eq!(w.identify("Foo", &[("SteamAppId", none)]), pair("exe:foo", "Foo"));
        }
    }

    #[test]
    fn lutris_and_heroic() {
        let w = World::new();
        assert_eq!(
            w.identify("wine", &[("GAME_NAME", "Diablo II")]), pair("lutris:Diablo II", "Diablo II")
        );
        w.write("heroic/store_cache/legendary_library.json", r#"{"library": [1, 2]}"#);
        w.write("heroic/store_cache/gog_library.json", "not json");
        assert_eq!(w.identify("x", &[("HEROIC_APP_NAME", "abc")]), pair("heroic:abc", "x"));
        w.write(
            "heroic/store_cache/legendary_library.json",
            r#"{"library": [{"app_name": "Sugar", "title": "Fortnite"}, {"app_name": "abc", "title": "Rocket League"}]}"#,
        );
        w.write(
            "heroic/store_cache/nile_library.json", r#"[{"app_name": "123", "title": " Witcher "}]"#,
        );
        assert_eq!(w.identify("x", &[("HEROIC_APP_NAME", "abc")]).1, "Rocket League");
        assert_eq!(w.identify("x", &[("HEROIC_APP_NAME", "123")]).1, "Witcher");
        assert_eq!(w.identify("x", &[("HEROIC_APP_NAME", "nope")]).1, "x");
    }

    #[test]
    fn a_game_before_its_first_sound() {
        let w = World::new();
        w.process(1, "/steam/steam", "");
        w.process(2, "wine eosoverlayrenderer proton", "");
        w.process(3, "/steam/x", "");
        w.process(4, "z:/steamapps/common/rocketleague.exe", "SteamAppId=252950");
        w.process(5, "/usr/bin/spotify", "SteamAppId=0");
        w.clients(&[("Spotify", 5), ("Steam", 1), ("EOSOverlayRenderer", 2), ("Steam Voice Settings", 3)]);
        assert_eq!(w.current(), None);
        w.clients(&[("Steam", 1), ("EOSOverlayRenderer", 2), ("Rocket League", 4)]);
        assert_eq!(w.current(), Some(("steam:252950".into(), Some(4))));
        w.process(9, "/games/celeste", "GAME_NAME=Celeste");
        w.clients(&[("Celeste", 9)]);
        assert_eq!(w.current(), Some(("lutris:Celeste".into(), Some(9))));
    }

    /// A remote desktop on the Game channel while the game is on another.
    #[test]
    fn a_launched_game_beats_the_game_channel() {
        let w = World::new();
        w.process(7, "/usr/bin/voiceapp", "");
        w.process(8, "x:\\games\\heroic\\petitplanet.exe proton", "HEROIC_APP_NAME=abc");
        w.streams(&[("VoiceApp", 7, 5)]);
        w.clients(&[("VoiceApp", 7), ("PetitPlanet.exe", 8)]);
        assert_eq!(w.current(), Some(("heroic:abc".into(), Some(8))));
        assert_eq!(w.games.name(true).as_deref(), Some("PetitPlanet"));
        w.write(
            "heroic/store_cache/legendary_library.json",
            r#"{"library": [{"app_name": "abc", "title": "Petit Planet"}]}"#,
        );
        assert_eq!(w.games.name(true).as_deref(), Some("Petit Planet"));
        w.clients(&[]);
        assert_eq!(w.current(), Some(("exe:voiceapp".into(), Some(7))));
        // One that plays is known by its process.
        w.process(24576, "b1", "SteamAppId=2358720");
        w.streams(&[("b1", 24576, 5)]);
        assert_eq!(w.current(), Some(("steam:2358720".into(), Some(24576))));
    }

    #[test]
    fn names_for_clips() {
        let w = World::new();
        w.process(9, r"X:\Games\Some Game\Game-Win64.exe", "WINEPREFIX=/x/proton");
        w.streams(&[("ALSA plug-in [wine64-preloader]", 9, 5)]);
        assert_eq!(w.games.name(false).as_deref(), Some("Game-Win64"));
        // Any sound will do for a clip that nothing better is known about.
        w.process(3, "/usr/bin/something", "");
        w.streams(&[("Something", 3, 6)]);
        assert_eq!(w.games.name(true), None);
        assert_eq!(w.games.name(false).as_deref(), Some("Something"));
        w.streams(&[]);
        assert_eq!(w.games.name(false), None);
    }
}
