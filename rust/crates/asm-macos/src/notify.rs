//! Notifications, in place of notify-send.

use std::process::{Command, Stdio};

fn quoted(text: &str) -> String {
    format!("\"{}\"", text.replace('\\', "\\\\").replace('"', "\\\""))
}

/// Shows one in the background; missing it is no error.
pub fn notify(title: &str, body: &str) {
    let script = format!("display notification {} with title {}", quoted(body), quoted(title));
    let mut command = Command::new("/usr/bin/osascript");
    command.args(["-e", &script]).stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null());
    match command.spawn() {
        Ok(mut child) => drop(std::thread::spawn(move || child.wait())),
        Err(e) => log::debug!("notification not shown: {e}"),
    }
}

#[cfg(test)]
mod tests {
    #[test]
    fn text_stays_text() {
        assert_eq!(super::quoted(r#"a "b" \c"#), r#""a \"b\" \\c""#);
    }
}
