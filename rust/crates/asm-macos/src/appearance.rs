//! Light or dark, and the accent colour, as chosen in System Settings.

use objc2_foundation::{NSUserDefaults, ns_string};

/// Whether windows are dark, and the accent's red, green and blue (0–255).
pub fn current() -> (bool, [f64; 3]) {
    let defaults = NSUserDefaults::standardUserDefaults();
    let style = defaults.stringForKey(ns_string!("AppleInterfaceStyle"));
    let dark = style.is_some_and(|s| s.to_string() == "Dark");
    let key = ns_string!("AppleAccentColor");
    // Nothing is written for "Multicolour", which is blue.
    let accent = defaults.objectForKey(key).map_or(4, |_| defaults.integerForKey(key));
    (dark, accent_rgb(accent))
}

fn accent_rgb(id: isize) -> [f64; 3] {
    match id {
        -1 => [152.0, 152.0, 157.0],
        0 => [255.0, 69.0, 58.0],
        1 => [255.0, 149.0, 0.0],
        2 => [240.0, 180.0, 0.0],
        3 => [48.0, 179.0, 80.0],
        5 => [175.0, 82.0, 222.0],
        6 => [255.0, 55.0, 125.0],
        _ => [0.0, 122.0, 255.0],
    }
}
