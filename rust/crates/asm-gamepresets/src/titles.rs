//! Game titles: comparing them with preset names, and reading them from the
//! launchers' files.

use asm_base::{Dict, Value};
use regex::Regex;
use std::sync::LazyLock;
use unicode_general_category::{GeneralCategory as G, get_general_category};
use unicode_normalization::UnicodeNormalization;

/// The comparable form of a title: no accents, case, punctuation or spacing.
pub fn normalize_title(title: &str) -> String {
    use G::*;
    let mut out = String::new();
    for c in title.chars() {
        // Before decomposing, which turns ™ into "TM".
        if matches!(
            get_general_category(c),
            ConnectorPunctuation | DashPunctuation | OpenPunctuation | ClosePunctuation
                | InitialPunctuation | FinalPunctuation | OtherPunctuation | MathSymbol
                | CurrencySymbol | ModifierSymbol | OtherSymbol
        ) {
            out.push(' ');
            continue;
        }
        let letters = std::iter::once(c)
            .nfkd()
            .filter(|c| !matches!(get_general_category(*c), NonspacingMark | SpacingMark | EnclosingMark));
        for c in letters {
            match c {
                'ı' => out.push(c), // a letter of its own, not a small I
                // By way of capitals, for ß and the like.
                c => out.extend(c.to_uppercase().flat_map(char::to_lowercase)),
            }
        }
    }
    out.split_whitespace().collect::<Vec<_>>().join(" ")
}

/// The preset named like the game once both are normalized: never a guess.
pub fn match_preset<'a>(title: &str, presets: &'a [String]) -> Option<&'a str> {
    let wanted = normalize_title(title);
    let found = presets.iter().find(|p| normalize_title(p) == wanted)?;
    (!wanted.is_empty()).then_some(found)
}

/// Valve's KeyValues: quoted tokens and braces only, as texts and dicts.
pub fn parse_vdf(text: &str) -> Dict {
    static TOKEN: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r#"(?s)"((?:[^"\\]|\\.)*)"|[{}]"#).expect("valid pattern"));
    static ESCAPE: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"(?s)\\(.)").expect("valid pattern"));

    let mut open: Vec<(Option<String>, Dict)> = Vec::new();
    let mut top = Dict::new();
    let mut key: Option<String> = None;
    let close = |top: &mut Dict, open: &mut Vec<(Option<String>, Dict)>| {
        let Some((key, parent)) = open.pop() else { return false };
        let child = std::mem::replace(top, parent);
        if let Some(k) = key {
            top.insert(k, Value::Dict(child));
        }
        true
    };
    for m in TOKEN.captures_iter(text) {
        match (m.get(1), &m[0]) {
            (Some(s), _) => {
                let s = ESCAPE.replace_all(s.as_str(), "$1").into_owned();
                match key.take() {
                    Some(k) => drop(top.insert(k, s.into())),
                    None => key = Some(s),
                }
            }
            (None, "{") => open.push((key.take(), std::mem::take(&mut top))),
            (None, _) => {
                close(&mut top, &mut open);
                key = None;
            }
        }
    }
    while close(&mut top, &mut open) {}
    top
}

#[cfg(test)]
mod tests {
    use super::*;
    use asm_base::dict;

    #[test]
    fn normalized() {
        for (title, want) in [
            ("The Witcher® 3: Wild Hunt™", "the witcher 3 wild hunt"),
            ("  Pokémon   Légendes - Arceus ", "pokemon legendes arceus"),
            ("", ""),
            ("Straße ΣΑΣ", "strasse σασ"),
            ("İstanbul ışık", "istanbul ısık"),
        ] {
            assert_eq!(normalize_title(title), want);
        }
        assert_eq!(normalize_title("Baldur's Gate"), normalize_title("baldur s gate"));
    }

    #[test]
    fn only_exact_matches() {
        let presets = ["Flat", "™", "Elden Ring", "Doom Eternal"].map(String::from);
        assert_eq!(match_preset("ELDEN RING™", &presets), Some("Elden Ring"));
        for t in ["Elden", "Doom", "", "®"] {
            assert_eq!(match_preset(t, &presets), None, "{t}");
        }
    }

    #[test]
    fn vdf() {
        let want = dict! {
            "a" => dict! {"b" => "c d", "e" => dict! {"f" => r"g\h"}}, "z" => "1",
        };
        assert_eq!(parse_vdf(r#""a" { "b" "c d" "e" { "f" "g\\h" } } "z" "1""#), want);
        // Cut short, or closed too often: what there is.
        assert_eq!(parse_vdf(r#""a" { "b" "c" "e" { "#), dict! {"a" => dict! {"b" => "c", "e" => dict! {}}});
        assert_eq!(parse_vdf(r#"} "a" "b" } "c"#), dict! {"a" => "b"});
    }
}
