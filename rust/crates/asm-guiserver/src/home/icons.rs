//! The icon of the application behind a stream: found through the installed
//! .desktop files, taken from the icon theme.

use crate::{Answer, Ctx, links, lock};
use asm_base::Value;
use std::collections::{HashMap, VecDeque};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, OnceLock};

/// Programs that run others: they say nothing about the application.
const HOSTS: [&str; 14] = [
    "wine", "wine64", "wine-preloader", "wine64-preloader", "wineserver", "python", "python3", "java",
    "node", "electron", "bwrap", "flatpak", "steam", "",
];
const MAX_SIZE: u64 = 2 << 20;
const CACHED: usize = 500;

#[derive(Default)]
pub(crate) struct Icons {
    cache: Mutex<HashMap<String, Value>>,
    index: OnceLock<Index>,
    themes: OnceLock<Vec<String>>,
}

/// From what an application is known by to the name of its icon.
#[derive(Default)]
struct Index {
    ids: HashMap<String, String>,
    classes: HashMap<String, String>,
    programs: HashMap<String, String>,
    names: HashMap<String, String>,
}

/// Only the letters and digits.
fn loose(text: &str) -> String {
    let text = text.to_lowercase();
    let text = text.strip_suffix(".exe").unwrap_or(&text);
    text.chars().filter(|c| c.is_ascii_lowercase() || c.is_ascii_digit()).collect()
}

fn base(path: &str) -> &str {
    path.rsplit('/').next().unwrap_or(path)
}

/// The section `[Desktop Entry]`, the first value of each key.
fn desktop_entry(text: &str) -> HashMap<&str, &str> {
    let lines = text.lines().map(str::trim).skip_while(|l| *l != "[Desktop Entry]").skip(1);
    let mut entry = HashMap::new();
    for (k, v) in lines.take_while(|l| !l.starts_with('[')).filter_map(|l| l.split_once('=')) {
        entry.entry(k.trim()).or_insert(v.trim());
    }
    entry
}

/// The program an Exec line starts, or the id of its Flatpak.
fn program(exec: &str) -> &str {
    let is_prefix = |t: &&str| t.ends_with("/env") || *t == "env" || t.contains('=');
    let mut words = exec.split_whitespace().filter(|t| !t.starts_with('%')).skip_while(is_prefix);
    match words.next().map(base) {
        Some("flatpak") => words.find(|t| *t != "run" && !t.starts_with('-')).unwrap_or_default(),
        other => other.unwrap_or_default(),
    }
}

/// The .desktop files below a directory.
fn desktop_files(dir: &Path, depth: usize, found: &mut Vec<PathBuf>) {
    let mut entries: Vec<_> = std::fs::read_dir(dir).into_iter().flatten().flatten().collect();
    entries.sort_by_key(|e| e.file_name());
    for e in entries {
        let path = e.path();
        if e.file_type().is_ok_and(|t| t.is_dir()) {
            if depth > 0 {
                desktop_files(&path, depth - 1, found);
            }
        } else if path.extension().is_some_and(|x| x == "desktop") {
            found.push(path);
        }
    }
}

impl Index {
    fn read(dirs: &[PathBuf]) -> Index {
        let mut index = Index::default();
        let mut files = Vec::new();
        for dir in dirs {
            desktop_files(&dir.join("applications"), 5, &mut files);
        }
        for path in files {
            let Ok(bytes) = std::fs::read(&path) else { continue };
            let text = String::from_utf8_lossy(&bytes);
            let entry = desktop_entry(&text);
            let get = |k| entry.get(k).copied().unwrap_or_default();
            let icon = get("Icon");
            if icon.is_empty() {
                continue;
            }
            // The first one counts: the user's come before the system's.
            let add = |map: &mut HashMap<String, String>, key: String| {
                if !key.is_empty() {
                    map.entry(key).or_insert_with(|| icon.into());
                }
            };
            let stem = path.file_stem().unwrap_or_default().to_string_lossy().to_lowercase();
            add(&mut index.ids, stem.rsplit('.').next().unwrap_or_default().into());
            add(&mut index.ids, stem);
            add(&mut index.classes, get("StartupWMClass").to_lowercase());
            let program = program(get("Exec")).to_lowercase();
            if !HOSTS.contains(&program.as_str()) {
                add(&mut index.programs, program);
            }
            add(&mut index.names, loose(get("Name")));
        }
        index
    }
}

/// How well a file fits: applications' icons first, then the larger ones.
fn score(relative: &Path, svg: bool) -> u32 {
    let parts = || relative.iter().filter_map(|p| p.to_str());
    let size = |p: &str| p.split('x').next().and_then(|n| n.parse().ok()).map_or(0, |n: u32| n.min(256));
    let size = parts().map(size).max().unwrap_or(0).max(if svg { 500 } else { 0 });
    size + if parts().any(|p| p.eq_ignore_ascii_case("apps")) { 1000 } else { 0 }
}

fn subdirectories(dir: &Path) -> Vec<PathBuf> {
    let entries = std::fs::read_dir(dir).into_iter().flatten().flatten();
    let mut dirs: Vec<_> = entries.map(|e| e.path()).filter(|p| p.is_dir()).collect();
    dirs.sort();
    dirs
}

impl Ctx {
    fn data_dirs(&self) -> Vec<PathBuf> {
        let env = |k: &str| std::env::var(k).ok().filter(|v| !v.is_empty());
        let own = env("XDG_DATA_HOME").map_or_else(|| self.home.join(".local/share"), PathBuf::from);
        let system = env("XDG_DATA_DIRS").unwrap_or_else(|| "/usr/local/share:/usr/share".into());
        let mut dirs = vec![own];
        dirs.extend(system.split(':').filter(|d| !d.is_empty()).map(PathBuf::from));
        dirs.push(self.home.join(".local/share/flatpak/exports/share"));
        dirs.push("/var/lib/flatpak/exports/share".into());
        let mut unique: Vec<PathBuf> = Vec::new();
        for d in dirs {
            if !unique.contains(&d) {
                unique.push(d);
            }
        }
        unique
    }

    fn icon_dirs(&self) -> Vec<PathBuf> {
        let shared = self.data_dirs().into_iter().map(|d| d.join("icons"));
        [self.home.join(".icons")].into_iter().chain(shared).collect()
    }

    fn icon_theme(&self) -> String {
        if let Ok(text) = std::fs::read_to_string(self.home.join(".config/kdeglobals")) {
            let lines = text.lines().map(str::trim).skip_while(|l| *l != "[Icons]").skip(1);
            let theme = lines.take_while(|l| !l.starts_with('[')).find_map(|l| l.strip_prefix("Theme="));
            return theme.unwrap_or("breeze").into();
        }
        let ask = ["gsettings", "get", "org.gnome.desktop.interface", "icon-theme"];
        let out = self.run(&ask, Some(3.0)).ok().filter(|o| o.ok()).map(|o| o.out()).unwrap_or_default();
        match out.trim().trim_matches('\'') {
            "" => "hicolor".into(),
            theme => theme.into(),
        }
    }

    /// The theme and those it builds on.
    fn icon_themes(&self) -> &[String] {
        self.icons.themes.get_or_init(|| {
            let dirs = self.icon_dirs();
            let parents = |theme: &str| -> Vec<String> {
                let index = dirs.iter().find_map(|d| std::fs::read(d.join(theme).join("index.theme")).ok());
                let text = String::from_utf8_lossy(&index.unwrap_or_default()).into_owned();
                let line = text.lines().find_map(|l| l.strip_prefix("Inherits=")).unwrap_or_default();
                line.split(',').map(str::trim).filter(|p| !p.is_empty()).map(String::from).collect()
            };
            let mut queue = VecDeque::from([self.icon_theme()]);
            let mut themes: Vec<String> = Vec::new();
            while let Some(theme) = queue.pop_front().filter(|_| themes.len() < 12) {
                // It becomes a part of paths.
                if !themes.contains(&theme) && !theme.contains('/') && !theme.starts_with('.') {
                    queue.extend(parents(&theme));
                    themes.push(theme);
                }
            }
            if !themes.iter().any(|t| t == "hicolor") {
                themes.push("hicolor".into());
            }
            themes
        })
    }

    fn themed_icon(&self, name: &str) -> Option<PathBuf> {
        if name.is_empty() || name.contains('/') {
            return None;
        }
        let dirs = self.icon_dirs();
        for theme in self.icon_themes() {
            let mut best: Option<(u32, PathBuf)> = None;
            for root in dirs.iter().map(|d| d.join(theme)) {
                let top = subdirectories(&root);
                let below: Vec<_> = top.iter().flat_map(|d| subdirectories(d)).collect();
                for dir in below.iter().chain(&top) {
                    for ext in ["png", "svg"] {
                        let file = dir.join(format!("{name}.{ext}"));
                        let score = score(dir.strip_prefix(&root).unwrap_or(dir), ext == "svg");
                        if best.as_ref().is_none_or(|(b, _)| score > *b) && file.is_file() {
                            best = Some((score, file));
                        }
                    }
                }
            }
            if let Some((_, file)) = best {
                return Some(file);
            }
        }
        let loose = ["svg", "png"].map(|ext| Path::new("/usr/share/pixmaps").join(format!("{name}.{ext}")));
        loose.into_iter().find(|p| p.is_file())
    }

    /// An icon by its path or its name.
    fn icon_file(&self, icon: &str) -> Option<PathBuf> {
        if icon.starts_with('/') {
            return Some(PathBuf::from(icon)).filter(|p| p.is_file());
        }
        self.themed_icon(icon)
    }

    fn app_icon(&self, icon: &str, program: &str, id: &str, name: &str) -> Option<PathBuf> {
        if let Some(file) = self.icon_file(icon) {
            return Some(file);
        }
        let program = base(program).to_lowercase();
        let program = if HOSTS.contains(&program.as_str()) { "" } else { &program };
        let known_as = [id, program, name].map(|s| s.trim().to_lowercase());
        let index = self.icons.index.get_or_init(|| Index::read(&self.data_dirs()));
        let exact = [&index.ids, &index.classes, &index.programs];
        let exact = exact.into_iter().flat_map(|map| known_as.iter().filter_map(|k| map.get(k)));
        let loosely = known_as.iter().filter_map(|k| index.names.get(&loose(k)));
        let icons = exact.chain(loosely).map(String::as_str).chain(known_as.iter().map(String::as_str));
        icons.into_iter().find_map(|i| self.icon_file(i))
    }
}

/// `{hint: [icon name, program, application id], name}` -> a data: URL, ""
/// for none.
pub(crate) fn icon(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let hint = a.get("hint").as_list().unwrap_or_default();
    let hint = |i: usize| hint.get(i).and_then(Value::as_str).unwrap_or_default();
    let name = a.get("name").as_str().unwrap_or_default();
    let key = [hint(0), hint(1), hint(2), name].join("\0");
    if let Some(url) = lock(&ctx.icons.cache).get(&key) {
        return Ok(url.clone());
    }
    let file = ctx.app_icon(hint(0), hint(1), hint(2), name);
    let file = file.filter(|f| f.metadata().is_ok_and(|m| m.len() < MAX_SIZE));
    let url = file.and_then(|f| {
        let kind = if f.extension().is_some_and(|x| x == "svg") { "image/svg+xml" } else { "image/png" };
        Some(format!("data:{kind};base64,{}", links::base64(&std::fs::read(&f).ok()?)))
    });
    let url = Value::from(url.unwrap_or_default());
    let mut cache = lock(&ctx.icons.cache);
    if cache.len() >= CACHED {
        cache.clear();
    }
    cache.insert(key, url.clone());
    Ok(url)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testing;
    use asm_base::dict;

    #[test]
    fn exec_lines() {
        for (line, want) in [
            ("/usr/bin/firefox %u", "firefox"),
            ("env GDK_BACKEND=x11 /opt/x/app --flag", "app"),
            ("/usr/bin/flatpak run --branch=stable com.spotify.Client", "com.spotify.Client"),
            ("flatpak run", ""),
            ("%U", ""),
        ] {
            assert_eq!(program(line), want, "{line}");
        }
        assert_eq!(loose("Half-Life 2.EXE"), "halflife2");
    }

    #[test]
    fn finds_icons() {
        let t = testing::ctx();
        let share = t.ctx.home.join(".local/share");
        let put = |path: &str, text: &str| {
            let path = share.join(path);
            std::fs::create_dir_all(path.parent().unwrap()).unwrap();
            std::fs::write(path, text).unwrap();
        };
        put(
            "applications/org.asmtest.Player.desktop",
            "[Desktop Entry]\nName=Asm Player\nExec=env A=1 /opt/asmplayd %U\nIcon=asm-play\n[Desktop Action x]\nIcon=no\n",
        );
        put("icons/hicolor/16x16/apps/asm-play.png", "small");
        put("icons/hicolor/48x48/apps/asm-play.png", "large");
        put("icons/hicolor/64x64/mimetypes/asm-play.png", "no application");
        put("icons/hicolor/48x48/apps/asm-play.two.png", "another's");
        let url = |text: &str| Ok(format!("data:image/png;base64,{}", links::base64(text.as_bytes())).into());
        let icon = |hint: [&str; 3], name: &str| t.call("home.icon", dict! {"hint" => hint.to_vec(), "name" => name});
        assert_eq!(icon(["asm-play", "", ""], ""), url("large"));
        assert_eq!(icon(["", "/x/asmplayd", ""], "Chromium-asm-none"), url("large"));
        assert_eq!(icon(["", "", "org.asmtest.player"], ""), url("large"));
        assert_eq!(icon(["", "", ""], "ASM player"), url("large"));
        assert_eq!(icon(["../../asm-play", "", ""], "asm-none"), Ok("".into()));
        // A name is not the beginning of a longer one.
        assert_eq!(icon(["asm-play.t", "", ""], "asm-none"), Ok("".into()));
        // Not a file: reading a pipe would never end.
        assert_eq!(icon(["/dev/stdin", "", ""], "asm-none"), Ok("".into()));
    }
}
