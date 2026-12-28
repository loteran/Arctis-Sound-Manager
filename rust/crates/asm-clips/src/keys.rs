//! Key combinations as the settings have them, in Qt's portable text.

const MODIFIERS: [(&str, &str); 4] = [("ctrl", "CTRL"), ("alt", "ALT"), ("shift", "SHIFT"), ("meta", "LOGO")];

/// Keys the kernel's names of F13 to F24 can arrive as: free to use alone.
const SPECIAL: [(&str, &str); 5] = [
    ("tools", "XF86Tools"),
    ("microphone mute", "XF86AudioMicMute"),
    ("touchpad toggle", "XF86TouchpadToggle"),
    ("touchpad on", "XF86TouchpadOn"),
    ("touchpad off", "XF86TouchpadOff"),
];

const NAMED: [(&str, &str); 16] = [
    ("space", "space"),
    ("return", "Return"),
    ("home", "Home"),
    ("end", "End"),
    ("up", "Up"),
    ("down", "Down"),
    ("left", "Left"),
    ("right", "Right"),
    ("pgup", "Prior"),
    ("pgdown", "Next"),
    ("ins", "Insert"),
    ("del", "Delete"),
    ("-", "minus"),
    ("=", "equal"),
    (",", "comma"),
    (".", "period"),
];

fn find(table: &[(&str, &'static str)], key: &str) -> Option<String> {
    table.iter().find(|(k, _)| *k == key).map(|(_, symbol)| symbol.to_string())
}

/// A key that may be taken without a modifier: none that types.
fn function_key(key: &str) -> Option<String> {
    if let Some(n) = key.strip_prefix('f').filter(|n| !n.starts_with(['0', '+'])) {
        return n.parse().ok().filter(|n: &u8| *n <= 35).map(|n| format!("F{n}"));
    }
    if let Some(n) = key.strip_prefix("launch (").and_then(|k| k.strip_suffix(')')) {
        // What F14 to F18 usually are on Linux.
        let digit = n.len() == 1 && n.bytes().all(|b| b.is_ascii_hexdigit());
        return digit.then(|| format!("XF86Launch{}", n.to_uppercase()));
    }
    find(&SPECIAL, key)
}

/// `Ctrl+Alt+F9` as the portal writes it, `CTRL+ALT+F9`; "" for what is no
/// single combination, or would take a key that types.
pub fn portal_trigger(text: &str) -> String {
    let text = text.trim().to_lowercase();
    let (mut key, mut held) = (text.as_str(), [false; 4]);
    while let Some((first, rest)) = key.split_once('+') {
        let Some(i) = MODIFIERS.iter().position(|(name, _)| *name == first.trim()) else { break };
        held[i] = true;
        key = rest.trim();
    }
    let combined = || {
        let typed = key.len() == 1 && key.bytes().all(|b| b.is_ascii_alphanumeric());
        let commands = held[0] || held[1] || held[3];
        if typed { Some(key.to_string()) } else { find(&NAMED, key) }.filter(|_| commands)
    };
    let Some(symbol) = function_key(key).or_else(combined) else { return String::new() };
    let mut parts: Vec<_> = MODIFIERS.iter().zip(held).filter(|(_, on)| *on).map(|((_, m), _)| *m).collect();
    parts.push(&symbol);
    parts.join("+")
}

#[cfg(test)]
mod tests {
    use super::portal_trigger;

    /// What the Python version makes of them.
    #[test]
    fn triggers() {
        for (text, trigger) in [
            ("", ""),
            ("F9", "F9"),
            ("Shift+F13", "SHIFT+F13"),
            ("F35", "F35"),
            ("F36", ""),
            ("F0", ""),
            ("launch (7)", "XF86Launch7"),
            ("Launch (B)", "XF86LaunchB"),
            ("Meta+Tools", "LOGO+XF86Tools"),
            ("Microphone Mute", "XF86AudioMicMute"),
            ("A", ""),
            ("Shift+A", ""),
            ("Ctrl + A", "CTRL+a"),
            ("Alt+Shift+Meta+Ctrl+z", "CTRL+ALT+SHIFT+LOGO+z"),
            ("Ctrl+1", "CTRL+1"),
            ("Ctrl+Space", "CTRL+space"),
            ("Space", ""),
            ("Meta+PgUp", "LOGO+Prior"),
            ("Ctrl+-", "CTRL+minus"),
            ("Ctrl+,", "CTRL+comma"),
            ("Ctrl++", ""),
            ("Ctrl+Num+1", ""),
            ("Num+F9", ""),
            ("Ctrl+K, Ctrl+B", ""),
            ("Ctrl+Return", "CTRL+Return"),
            ("Ctrl+Enter", ""),
            ("Ctrl+É", ""),
            ("Ctrl", ""),
        ] {
            assert_eq!(portal_trigger(text), trigger, "{text}");
        }
    }
}
