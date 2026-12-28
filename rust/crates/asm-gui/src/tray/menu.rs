//! The context menu, top to bottom.

use super::presets;
use crate::i18n::I18n;
use asm_base::{Value, pyfmt};
use asm_gamepresets::{Association, Game};
use asm_pw::Sink;
use std::path::Path;

/// What a click does.
#[derive(Clone, Debug, PartialEq)]
pub enum Action {
    Open,
    Profile(String),
    CustomPreset(String),
    SonarPreset { channel: &'static str, name: String },
    GamePreset { game: Game, choice: Association },
    ReclaimAudio,
    /// None: the default output.
    ChannelOutput { channel: &'static str, sink: Option<String> },
    RestartAudioEngine,
    RestartAsm,
    RegenerateConfigs,
    DeviceShortcuts,
    Exit,
}

#[derive(Debug, Default, PartialEq)]
pub struct Item {
    pub id: i32,
    pub label: String,
    pub disabled: bool,
    pub kind: Kind,
}

#[derive(Debug, Default, PartialEq)]
pub enum Kind {
    #[default]
    Separator,
    /// None: only something to read.
    Entry(Option<Action>),
    Submenu(Vec<Item>),
}

fn separator() -> Item {
    Item::default()
}
fn entry(label: impl Into<String>, action: Action) -> Item {
    Item { label: label.into(), kind: Kind::Entry(Some(action)), ..Item::default() }
}
fn note(label: String) -> Item {
    Item { label, kind: Kind::Entry(None), ..Item::default() }
}
fn submenu(label: String, items: Vec<Item>) -> Item {
    Item { label, kind: Kind::Submenu(items), ..Item::default() }
}

/// An entry of a list where one is in use.
fn choice(label: &str, active: bool, action: Action) -> Item {
    entry(format!("{}{label}", if active { "● " } else { "    " }), action)
}

/// What the menu depends on besides the files in `cfg`.
pub struct Context<'a> {
    /// On a Mac: one sound without channels, and no services.
    pub mac: bool,
    pub cfg: &'a Path,
    pub i18n: &'a I18n,
    pub status: &'a Value,
    /// None: PulseAudio cannot be asked.
    pub sinks: Option<Vec<Sink>>,
    pub service_manager: bool,
    /// The Aux channel is in use.
    pub aux: bool,
    /// The game running, while presets follow games.
    pub game: Option<(Game, Association)>,
}

impl Context<'_> {
    pub fn build(&self) -> Vec<Item> {
        let tr = |k: &str| self.i18n.ui(k);
        let mut m = vec![entry(tr("open_app"), Action::Open), separator()];
        if self.mac {
            m.push(self.eq_presets());
            m.extend(self.game_presets());
            m.extend([separator(), self.maintenance()]);
            m.extend(self.power());
            m.extend([separator(), entry(tr("exit"), Action::Exit)]);
            return m;
        }

        let active = presets::active_profile(self.cfg);
        let profiles = presets::profiles(self.cfg);
        if profiles.is_empty() {
            m.push(note(format!("— {} —", tr("no_profiles_saved"))));
        }
        m.extend(profiles.into_iter().map(|p| {
            choice(&p, active.as_ref() == Some(&p), Action::Profile(p.clone()))
        }));

        m.extend([separator(), self.eq_presets()]);
        m.extend(self.game_presets());
        m.extend([separator(), entry(tr("reclaim_audio"), Action::ReclaimAudio)]);
        m.extend(self.sinks.as_ref().map(|s| self.output_routing(s)).into_iter().flatten());
        m.push(entry(format!("{}…", tr("device_shortcuts")), Action::DeviceShortcuts));
        m.extend([separator(), self.maintenance()]);

        m.extend(self.power());
        m.extend([separator(), entry(tr("exit"), Action::Exit)]);
        m
    }

    /// Whether the headset is on.
    fn power(&self) -> Vec<Item> {
        let categories = self.status.as_dict().into_iter().flat_map(|d| d.values());
        let powers = categories.map(|c| c.get("headset_power_status"));
        let powers = powers.filter(|p| p.as_dict().is_some_and(|d| !d.is_empty()));
        let line = |power: &Value| {
            let value = self.i18n.t("status_values", &pyfmt::str(power.get("value")));
            [separator(), note(format!("{}: {value}", self.i18n.ui("headset_status")))]
        };
        powers.flat_map(line).collect()
    }

    fn eq_presets(&self) -> Item {
        let none = || vec![note(format!("— {} —", self.i18n.ui("no_presets_saved")))];
        let or_none = |l: Vec<Item>| if l.is_empty() { none() } else { l };
        let sonar = presets::sonar_mode(self.cfg);
        let items = if sonar {
            let channels = presets::SONAR_CHANNELS.into_iter();
            channels
                .filter(|c| !self.mac || matches!(*c, "game" | "micro"))
                .map(|channel| {
                    let active = presets::active_sonar_preset(self.cfg, channel);
                    let names = presets::sonar_presets(self.cfg, channel);
                    let items = names.into_iter().map(|name| {
                        let on = active.as_ref() == Some(&name);
                        choice(&name.clone(), on, Action::SonarPreset { channel, name })
                    });
                    submenu(self.i18n.ui(channel), or_none(items.collect()))
                })
                .collect()
        } else {
            let names = presets::custom_presets(self.cfg).into_iter();
            or_none(names.map(|n| choice(&n.clone(), false, Action::CustomPreset(n))).collect())
        };
        let mode = if sonar { "Sonar" } else { "Custom EQ" };
        submenu(format!("{} ({mode})", self.i18n.ui("eq_presets")), items)
    }

    /// "Preset for <game>".
    fn game_presets(&self) -> Option<Item> {
        let (game, current) = self.game.as_ref()?;
        let item = |label: &str, choice_: Association| {
            let action = Action::GamePreset { game: game.clone(), choice: choice_.clone() };
            choice(label, choice_ == *current, action)
        };
        let mut items = vec![
            item(&self.i18n.ui("preset_automatic"), Association::Automatic),
            item(&self.i18n.ui("preset_do_not_change"), Association::Keep),
        ];
        let favourites = presets::sonar_presets(self.cfg, "game");
        if !favourites.is_empty() {
            items.push(separator());
        }
        items.extend(favourites.into_iter().map(|n| item(&n.clone(), Association::Preset(n))));
        let label = self.i18n.ui("preset_for_game").replace("{game}", &game.title);
        Some(submenu(label, items))
    }

    fn output_routing(&self, sinks: &[Sink]) -> [Item; 2] {
        let outputs = presets::channel_outputs(self.cfg);
        let physical: Vec<(&str, &str)> = sinks
            .iter()
            .filter(|s| asm_pw::is_external_output_sink(s, false))
            .map(|s| {
                let names = [s.prop("node.description"), s.prop("node.nick"), &s.name];
                (s.name.as_str(), names.into_iter().find(|n| !n.is_empty()).unwrap_or(""))
            })
            .collect();
        let channels = ["game", "chat", "media"].into_iter().chain(self.aux.then_some("aux"));
        let menus = channels.map(|channel| {
            let current = outputs.get(channel).filter(|v| v.truthy()).map(pyfmt::str);
            let item = |label: &str, sink: Option<&str>| {
                let action = Action::ChannelOutput { channel, sink: sink.map(String::from) };
                choice(label, current.as_deref() == sink, action)
            };
            let mut items = vec![item(&self.i18n.ui("default_output"), None)];
            items.extend(physical.iter().map(|(name, label)| item(label, Some(name))));
            submenu(self.i18n.ui(channel), items)
        });
        [separator(), submenu(self.i18n.ui("output_routing"), menus.collect())]
    }

    fn maintenance(&self) -> Item {
        let service = |key: &str, action| Item {
            disabled: !self.service_manager,
            ..entry(self.i18n.ui(key), action)
        };
        let mut items = if self.mac {
            vec![entry(self.i18n.ui("restart_daemon"), Action::RestartAsm)]
        } else {
            vec![
                service("restart_audio_engine", Action::RestartAudioEngine),
                service("restart_asm", Action::RestartAsm),
                service("regenerate_audio_configs", Action::RegenerateConfigs),
            ]
        };
        // Both dialogs live in the window.
        items.push(entry(self.i18n.ui("report_problem_now"), Action::Open));
        items.push(entry(self.i18n.ui("probe_menu"), Action::Open));
        submenu(self.i18n.ui("maintenance_menu"), items)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testutil::python;
    use asm_base::dict;

    fn dump(items: &[Item]) -> Value {
        let one = |i: &Item| match &i.kind {
            Kind::Separator => dict! {"sep" => true},
            Kind::Entry(_) => dict! {"label" => &i.label, "enabled" => !i.disabled},
            Kind::Submenu(c) => {
                dict! {"label" => &i.label, "enabled" => !i.disabled, "children" => dump(c)}
            }
        };
        Value::List(items.iter().map(|i| Value::Dict(one(i))).collect())
    }

    const SINKS: &str = r#"[
        {"name": "alsa_output.pci-0000_00_1f.3.analog-stereo", "proplist": {"node.description": "Built-in Audio Analog Stereo"}},
        {"name": "bluez_output.AA_BB_CC_DD_EE_FF.1", "proplist": {"node.nick": "BT Headphones"}},
        {"name": "alsa_output.usb-SteelSeries_Arctis_Nova_7-00.analog-stereo", "proplist": {"node.description": "Arctis Nova 7"}},
        {"name": "alsa_output.usb-Other_Vendor-00.analog-stereo", "proplist": {"device.vendor.id": "0x1038", "node.description": "Hidden"}},
        {"name": "alsa_output.platform-hdmi.hdmi-stereo", "proplist": {}},
        {"name": "Arctis_Game", "proplist": {"node.description": "Arctis Game"}}]"#;

    fn write_fixture(home: &Path, eq_mode: &str) {
        let body = r#""presets": {}, "macros": {}, "spatial_audio": {}, "volumes": {}"#;
        let profile = |name: &str, extra: &str| format!(r#"{{"name": "{name}", {body}{extra}}}"#);
        for (file, text) in [
            ("profiles/a_gaming.json", profile("Gaming & Fun", "")),
            ("profiles/b_music.json", profile("Music_Mode", "")),
            ("profiles/c_broken.json", "{not json".into()),
            ("profiles/d_partial.json", r#"{"name": "Partial"}"#.into()),
            ("profiles/e_extra.json", profile("Extra", r#", "bogus": 1"#)),
            (
                "profiles/f_full.json",
                profile(
                    "Full",
                    r#", "eq_mode": "sonar", "dac": {}, "custom_eq_bands": [], "output_devices": {}, "channels": {}"#,
                ),
            ),
            (".active_profile", "Music_Mode\n".into()),
            (".eq_mode", eq_mode.into()),
            ("eq_presets.json", r#"{"Flat": [0,0], "Bass Boost": [6,4], "Vocal": [0,2]}"#.into()),
            (".sonar_favorites_game.json", r#"["Halo [Game]", "", "Doom"]"#.into()),
            (".sonar_favorites_chat.json", r#"["Clear Voice"]"#.into()),
            (".sonar_preset_game", "Doom\n".into()),
            ("settings/general_settings.yaml", "aux_enabled: true\n".into()),
            (
                "channel_output_devices.json",
                r#"{"chat": "bluez_output.AA_BB_CC_DD_EE_FF.1"}"#.into(),
            ),
        ] {
            let p = home.join(".config/arctis_manager").join(file);
            std::fs::create_dir_all(p.parent().unwrap()).unwrap();
            std::fs::write(p, text).unwrap();
        }
        std::fs::write(home.join("sinks.json"), SINKS).unwrap();
    }

    fn sinks() -> Vec<Sink> {
        let list = Value::loads(SINKS).unwrap();
        list.as_list()
            .unwrap()
            .iter()
            .map(|s| Sink {
                name: pyfmt::str(s.get("name")),
                props: s.get("proplist").as_dict().unwrap().clone(),
                ..Sink::default()
            })
            .collect()
    }

    #[test]
    fn a_mac_has_one_sound() {
        let home = tempfile::tempdir().unwrap();
        write_fixture(home.path(), "sonar");
        let status = r#"{"headset": {"headset_power_status": {"value": "online"}}}"#;
        let menu = Context {
            mac: true,
            cfg: &home.path().join(".config/arctis_manager"),
            i18n: &I18n::english(),
            status: &Value::loads(status).unwrap(),
            sinks: None,
            service_manager: false,
            aux: false,
            game: None,
        }
        .build();
        let text = dump(&menu).dumps();
        for there in ["Restart the daemon", "Halo [Game]", "Headset Status: Online"] {
            assert!(text.contains(there), "{there}: {text}");
        }
        for gone in ["Clear Voice", "Gaming & Fun", "Output routing", "Restart audio engine"] {
            assert!(!text.contains(gone), "{gone}: {text}");
        }
        assert!(!text.contains(r#""enabled": false"#), "{text}");
    }

    /// The Python tray's own menu over the same files, item by item.
    #[test]
    fn matches_python() {
        let Some(py) = python("PySide6.QtWidgets, pulsectl") else { return };
        let i18n = I18n::english();
        let statuses = [
            "{}",
            r#"{"headset": {"headset_power_status": {"value": "online", "type": "label"}, "headset_battery_charge": {"value": 80, "type": "percentage"}}}"#,
            r#"{"headset": {"headset_power_status": {"value": "offline"}}, "gamedac": {"x": {"value": 1}}, "base": {"headset_power_status": {"value": "cable_charging"}}}"#,
        ];
        std::thread::scope(|s| {
            for mode in ["sonar", "custom"] {
                for manager in [true, false] {
                    for status in statuses {
                        let (py, i18n) = (&py, &i18n);
                        s.spawn(move || {
                            let home = tempfile::tempdir().unwrap();
                            write_fixture(home.path(), mode);
                            let out = py
                                .script("internal/gui/tray/testdata/menu_dump.py", home.path())
                                .args([if manager { "1" } else { "0" }, status])
                                .output()
                                .unwrap();
                            let err = String::from_utf8_lossy(&out.stderr);
                            assert!(out.status.success(), "{err}");
                            let want = String::from_utf8(out.stdout).unwrap();
                            let got = Context {
                                mac: false,
                                cfg: &home.path().join(".config/arctis_manager"),
                                i18n,
                                status: &Value::loads(status).unwrap(),
                                sinks: Some(sinks()),
                                service_manager: manager,
                                aux: true,
                                game: None,
                            }
                            .build();
                            assert_eq!(dump(&got), Value::loads(&want).unwrap());
                        });
                    }
                }
            }
        });
    }
}
