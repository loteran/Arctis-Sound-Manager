use asm_base::{Value, dict, logging::capture};
use asm_general::*;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::Arc;

struct Home {
    _dir: tempfile::TempDir,
    file: PathBuf,
}

fn home() -> Home {
    let dir = tempfile::tempdir().unwrap();
    let file = dir.path().join("arctis_manager/settings/general_settings.yaml");
    Home { _dir: dir, file }
}

impl Home {
    fn with(text: &str) -> Home {
        let h = home();
        fs::create_dir_all(h.file.parent().unwrap()).unwrap();
        fs::write(&h.file, text).unwrap();
        h
    }
    fn load(&self) -> Settings {
        Settings::load_from(&self.file, Some(|id| matches!(id, "atmos" | "ssc_hu")))
    }
    fn leftovers(&self) -> Vec<String> {
        names(self.file.parent().unwrap()).into_iter().filter(|n| n.ends_with(".tmp")).collect()
    }
}

fn names(dir: &Path) -> Vec<String> {
    fs::read_dir(dir).unwrap().map(|e| e.unwrap().file_name().into_string().unwrap()).collect()
}

/// The daemon keeps its settings in memory; the GUI writes the same file.
#[test]
fn set_keeps_what_another_process_wrote() {
    let h = home();
    let daemon = h.load();
    daemon.set("redirect_audio_on_connect", true).unwrap();
    h.load().set("theme", "aurora").unwrap();
    daemon.set("output_volume_left", 90).unwrap();
    let after = h.load();
    assert_eq!(after.get_str("theme"), "aurora");
    assert_eq!(after.get_int("output_volume_left"), 90);
    assert!(after.get_bool("redirect_audio_on_connect"));
    assert_eq!(daemon.get_str("theme"), "aurora", "the writer picks up the other's value");
}

#[test]
fn parallel_sets_all_land() {
    let h = home();
    let values = dict! {"theme" => "aurora", "output_volume_left" => 90, "output_volume_right" => 80,
        "redirect_audio_on_connect" => true, "aux_enabled" => true, "streamer_mode" => true};
    let shared = Arc::new(h.load());
    std::thread::scope(|s| {
        for (i, (k, v)) in values.iter().enumerate() {
            // Half through one instance, half as other processes would.
            let (h, shared) = (&h, shared.clone());
            s.spawn(move || {
                for _ in 0..5 {
                    if i % 2 == 0 { shared.set(k, v.clone()) } else { h.load().set(k, v.clone()) }.unwrap();
                }
            });
        }
    });
    let after = h.load();
    for (k, v) in &values {
        assert_eq!(&after.get(k), v, "{k}");
    }
    assert!(h.leftovers().is_empty(), "{:?}", h.leftovers());
}

/// The same through real processes: this test binary, started again.
#[test]
fn processes_do_not_lose_each_others_settings() {
    if let (Some(file), Ok(key)) = (std::env::var_os("ASM_TEST_FILE"), std::env::var("ASM_TEST_KEY")) {
        for i in 0..20 {
            Settings::load_from(&file, None).set(&key, i).unwrap();
        }
        return;
    }
    let h = home();
    let kids: Vec<_> = (0..6)
        .map(|i| {
            std::process::Command::new(std::env::current_exe().unwrap())
                .args(["--exact", "processes_do_not_lose_each_others_settings"])
                .env("ASM_TEST_FILE", &h.file)
                .env("ASM_TEST_KEY", format!("key{i}"))
                .stdout(std::process::Stdio::null())
                .spawn()
                .unwrap()
        })
        .collect();
    for mut k in kids {
        assert!(k.wait().unwrap().success());
    }
    let after = h.load();
    for i in 0..6 {
        assert_eq!(after.get_int(&format!("key{i}")), 19);
    }
    assert!(h.leftovers().is_empty());
}

#[test]
fn defaults_and_order() {
    let s = home().load();
    let d = s.to_dict();
    assert_eq!(d.len(), 76);
    assert_eq!(d.keys().next().unwrap(), "redirect_audio_on_connect");
    assert_eq!(d.keys().last().unwrap(), "theme");
    assert_eq!(d["weather_lat"], Value::Float(0.0));
    assert_eq!(s.get("nope"), Value::Null);
    assert_eq!(s.chatmix_channels(), ["game"]);
    assert!(has("theme") && !has("nope"));
    // A default the file may not hold would be reset at every start.
    for c in SETTINGS_CONFIG.iter().chain(DAC_SETTINGS_CONFIG.iter()) {
        assert!(c.valid(&s.get(c.name)) && c.valid(&c.default), "{}", c.name);
    }
}

#[test]
fn writes_the_bytes_the_go_wrote() {
    let h = Home::with("unknown: {b: [1, x], a: ~}\nweather_lat: 41\n");
    let s = h.load();
    s.set("weather_lon", 29.0).unwrap();
    s.set("chatmix_channels", vec!["game", "media"]).unwrap();
    s.set("weather_location", "İstanbul: x").unwrap();
    s.set("clips_directory", Value::Null).unwrap();
    s.set("theme", "off").unwrap();
    assert_eq!(
        fs::read_to_string(&h.file).unwrap(),
        "chatmix_channels:\n  - game\n  - media\nclips_directory: null\noled_display_order:\n  - sonar_mode\n  \
         - profile\n  - eq\n  - eq_chat\n  - media\n  - spare_battery\n  - anc\n  - weather\ntheme: \"off\"\n\
         unknown:\n  a: null\n  b:\n    - 1\n    - x\nweather_lat: 41\nweather_location: 'İstanbul: x'\nweather_lon: 29.0\n"
    );
    use std::os::unix::fs::PermissionsExt;
    assert_eq!(fs::metadata(&h.file).unwrap().permissions().mode() & 0o777, 0o644);
}

#[test]
fn invalid_values_fall_back() {
    let h = Home::with(
        "oled_brightness: 11\naux_enabled: true\nmicro_autoswitch: 2.0\nsystray_show_battery: 1\nhrir_id: gone\n\
         oled_display_order: [eq, nope, 5, media]\npipewire_quantum: 1024\nexternal_output_device: 5\n",
    );
    let (s, logs) = capture(|| h.load());
    assert_eq!(logs.len(), 5, "{logs:?}");
    assert_eq!(s.get_int("oled_brightness"), 8);
    assert_eq!(s.get_int("micro_autoswitch"), 0);
    assert_eq!(s.get("systray_show_battery"), Value::Bool(true));
    assert_eq!(s.get_str("hrir_id"), "atmos");
    assert_eq!(s.get_int("pipewire_quantum"), 1024);
    assert!(s.get("external_output_device").is_null() && s.get_bool("aux_enabled"));
    assert_eq!(
        s.get("oled_display_order"),
        Value::from(vec!["eq", "media", "sonar_mode", "profile", "eq_chat", "spare_battery", "anc", "weather"])
    );
}

#[test]
fn migrations() {
    let h = Home::with("hrir_id: ssc_hù\nchatmix_extra_channels: [media, game]\n");
    let s = h.load();
    assert_eq!(s.get_str("hrir_id"), "ssc_hu");
    assert_eq!(s.chatmix_channels(), ["game", "media"]);
    assert!(s.get("chatmix_extra_channels").is_null());
}

#[test]
fn an_unreadable_file_is_set_aside() {
    for text in ["a: [", "", "- 1\n", "\u{1}"] {
        let h = Home::with(text);
        let (s, logs) = capture(|| h.load());
        assert_eq!((logs.len(), s.get_str("theme").as_str()), (1, "steelseries"), "{text:?}");
        assert_eq!(names(h.file.parent().unwrap()), ["general_settings.yaml.broken"]);
    }
}

/// A file damaged while the daemon runs costs none of what it holds.
#[test]
fn a_broken_file_does_not_reset_the_running_settings() {
    let h = home();
    let s = h.load();
    s.set("theme", "aurora").unwrap();
    fs::write(&h.file, "a: [").unwrap();
    capture(|| s.set("aux_enabled", true)).0.unwrap();
    assert_eq!(h.load().get_str("theme"), "aurora");
}

#[test]
fn a_failed_write_is_reported_and_leaves_nothing() {
    let h = home();
    fs::create_dir_all(&h.file).unwrap(); // a directory in the file's place
    fs::write(h.file.join("x"), "").unwrap();
    let s = h.load();
    assert!(s.set("theme", "aurora").is_err());
    assert_eq!(s.get_str("theme"), "aurora");
    assert!(h.leftovers().is_empty());
}

#[test]
fn descriptions() {
    let c = find_config("micro_autoswitch").unwrap();
    assert_eq!(
        Value::Dict(c.to_dict()).dumps(),
        r#"{"type": "button_group", "default_value": 0, "values_mapping": {"0": "micro_autoswitch_off", "1": "micro_autoswitch_connection", "2": "micro_autoswitch_mute", "3": "micro_autoswitch_both"}, "option_requires_status": {"2": "mic_status"}}"#
    );
    assert_eq!(
        Value::Dict(find_config("oled_screen_timeout").unwrap().to_dict()).dumps(),
        r#"{"type": "slider", "default_value": 30, "min": 0, "max": 300, "step": 10, "values_mapping": {"0": "never"}}"#
    );
    assert!(find_config("theme").is_none());
    assert!(!c.valid(&Value::Bool(true)) && !c.valid(&Value::Float(1.0)) && c.valid(&Value::Int(3)));
}

/// The port is all that tells two units of a model apart.
#[test]
fn the_preferred_headset_on_another_port() {
    let ids = |l: &[&str]| l.iter().map(|s| s.to_string()).collect::<Vec<_>>();
    let one = ids(&["1038:2202@1-4", "1038:12e0@1-2"]);
    assert_eq!(same_model_unit("1038:2202@3-1", &one), Some("1038:2202@1-4"));
    assert_eq!(same_model_unit("1038:2202@3-1", &ids(&["1038:2202@1-4", "1038:2202@1-5"])), None, "which?");
    assert_eq!(same_model_unit("1038:2202@3-1", &ids(&["1038:12e0@1-2"])), None);
    assert_eq!(same_model_unit("", &one), None);
}
