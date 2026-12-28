/// Quotes a word for the shell, only when it needs it.
pub fn shlex_quote(word: &str) -> String {
    let safe = |c: char| c.is_ascii_alphanumeric() || "_@%+=:,./-".contains(c);
    if !word.is_empty() && word.chars().all(safe) {
        return word.into();
    }
    format!("'{}'", word.replace('\'', r#"'"'"'"#))
}

pub fn shlex_join(argv: &[String]) -> String {
    argv.iter().map(|a| shlex_quote(a)).collect::<Vec<_>>().join(" ")
}
