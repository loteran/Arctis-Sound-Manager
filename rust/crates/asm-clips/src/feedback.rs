//! A shutter sound and a desktop notification on a save.

use crate::paths::name;
use crate::{find, spawn};
use asm_base::Runner;
use std::path::Path;

/// The shutter's name as an audio stream, which no capture is about.
pub(crate) const STREAM: &str = "ASM clip shutter";
const SOUNDS: [&str; 2] = [
    "/usr/share/sounds/freedesktop/stereo/camera-shutter.oga",
    "/usr/share/sounds/freedesktop/stereo/complete.oga",
];

/// How to play the shutter, None when nothing can.
///
/// The file players come first: canberra plays it with the "event" role, and
/// the desktop's "Notification sounds" mute or volume then silences the
/// shutter too. Under a name of its own the stream also keeps clear of the
/// volume, mute and routing saved for pw-play / paplay in general.
fn sound_command(run: &dyn Runner, sounds: &[&str]) -> Option<Vec<String>> {
    if let Some(sound) = sounds.iter().find(|s| Path::new(s).exists()) {
        if let Some(bin) = find(run, "pw-play") {
            let props =
                format!("{{ application.name = \"{STREAM}\" node.name = \"asm-clip-shutter\" }}");
            return Some(vec![bin, "-P".into(), props, sound.to_string()]);
        }
        if let Some(bin) = find(run, "paplay") {
            return Some(vec![bin, format!("--client-name={STREAM}"), sound.to_string()]);
        }
    }
    let canberra = find(run, "canberra-gtk-play")?;
    Some(vec![canberra, "-i".into(), "camera-shutter".into()])
}

fn notify_command(run: &dyn Runner, summary: &str, body: &str) -> Option<Vec<String>> {
    let bin = find(run, "notify-send")?;
    let args = [
        &bin, "--app-name", "Arctis Sound Manager", "--icon", "arctis-manager", "--hint",
        "string:x-canonical-private-synchronous:asm-clip", summary, body,
    ];
    Some(args.map(String::from).into())
}

/// Announces that `path` was written, without waiting for anything.
pub fn clip_saved(run: &dyn Runner, path: &Path) {
    let body = format!("{} — open Clips to trim and share it.", name(path));
    let commands = [sound_command(run, &SOUNDS), notify_command(run, "Clip saved", &body)];
    for cmd in commands.into_iter().flatten() {
        if let Err(e) = spawn(&cmd) {
            log::debug!("could not run {}: {e}", cmd[0]);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use asm_base::{Cmd, Output, RunError};

    struct Have(Vec<&'static str>);
    impl Runner for Have {
        fn run(&self, _: &Cmd) -> Result<Output, RunError> {
            Ok(Output::default())
        }
        fn look_path(&self, name: &str) -> bool {
            self.0.contains(&name)
        }
    }

    /// The desktop's "Notification sounds" mute must not take the shutter
    /// with it: canberra (event role) is only the last resort.
    #[test]
    fn avoids_the_notification_stream() {
        let file = tempfile::NamedTempFile::new().unwrap();
        let sound = file.path().to_str().unwrap();
        let mut have = Have(vec!["pw-play", "paplay", "canberra-gtk-play"]);
        let mut args = Vec::new();
        while let Some(cmd) = sound_command(&have, &["/nope.oga", sound]) {
            assert_eq!(Path::new(&cmd[0]).file_name().unwrap(), have.0[0]);
            args.push(cmd[1..].join(" "));
            have.0.remove(0);
        }
        assert_eq!(args, [
            format!("-P {{ application.name = \"ASM clip shutter\" node.name = \"asm-clip-shutter\" }} {sound}"),
            format!("--client-name=ASM clip shutter {sound}"),
            "-i camera-shutter".to_string(),
        ]);
        let cmd = sound_command(&Have(vec!["pw-play", "canberra-gtk-play"]), &["/nope.oga"]).unwrap();
        assert!(cmd[0].ends_with("canberra-gtk-play"), "{cmd:?} without a sound file");
    }
}
