//! The command line: options (also shortened, `--out f`, `--out=f`, `-of`),
//! commands within commands, and words.

use crate::help::Screen;
use asm_base::pyfmt;

pub enum Kind {
    Help,
    Flag,
    Text,
    Path,
    Int,
    /// Also "0x1038".
    AnyInt,
    Seconds,
}

pub struct Opt {
    pub names: &'static [&'static str],
    /// What [`Matches`] calls it.
    pub key: &'static str,
    pub kind: Kind,
    pub help: &'static str,
}

pub struct Command {
    pub name: &'static str,
    pub help: &'static str,
    pub parser: Parser,
}

pub enum Rest {
    Nothing,
    Words { key: &'static str, metavar: &'static str, help: &'static str },
    /// Up to one word for each of these.
    Optional(&'static [Word]),
    /// One of these words must follow.
    Choice { key: &'static str, choices: &'static [&'static str] },
    /// One of these must follow.
    Commands { key: &'static str, commands: &'static [Command] },
}

pub struct Word {
    /// Also what the help calls it.
    pub key: &'static str,
    pub help: &'static str,
}

pub struct Parser {
    pub options: &'static [Opt],
    pub rest: Rest,
}

const HELP: Opt =
    Opt { names: &["-h", "--help"], key: "", kind: Kind::Help, help: "show this help message and exit" };

#[derive(Clone, Debug, PartialEq)]
pub enum Arg {
    Flag,
    Text(String),
    Int(i64),
    Number(f64),
    Words(Vec<String>),
}

/// What was asked for.
#[derive(Debug, Default)]
pub struct Matches {
    /// The commands, outermost first.
    pub commands: Vec<&'static str>,
    pub args: Vec<(&'static str, Arg)>,
}

impl Matches {
    fn last(&self, key: &str) -> Option<&Arg> {
        self.args.iter().rev().find(|(k, _)| *k == key).map(|(_, a)| a)
    }
    pub fn flag(&self, key: &str) -> bool {
        self.last(key).is_some()
    }
    pub fn text(&self, key: &str) -> Option<&str> {
        if let Some(Arg::Text(t)) = self.last(key) { Some(t) } else { None }
    }
    pub fn int(&self, key: &str) -> Option<i64> {
        if let Some(Arg::Int(n)) = self.last(key) { Some(*n) } else { None }
    }
    pub fn number(&self, key: &str) -> Option<f64> {
        if let Some(Arg::Number(n)) = self.last(key) { Some(*n) } else { None }
    }
    pub fn words(&self, key: &str) -> &[String] {
        if let Some(Arg::Words(w)) = self.last(key) { w } else { &[] }
    }
}

/// Why there is nothing to run.
#[derive(Debug, PartialEq, Eq)]
pub enum Stop {
    /// Help was asked for.
    Help(String),
    /// The usage, and what is wrong.
    Usage(String),
}

/// What an argument that starts with "-" may mean.
#[derive(Clone)]
struct Found {
    /// None for an unknown option.
    opt: Option<&'static Opt>,
    name: String,
    /// What follows the name in the same argument, and whether after "=".
    attached: Option<(bool, String)>,
}

fn invalid_choice(key: &str, given: &str, choices: impl Iterator<Item = &'static str>) -> String {
    let choices: Vec<_> = choices.map(pyfmt::repr_str).collect();
    let given = pyfmt::repr_str(given);
    format!("argument {key}: invalid choice: {given} (choose from {})", choices.join(", "))
}

/// `int(text, 0)`
pub fn any_int(text: &str) -> Option<i64> {
    let text = pyfmt::strip(text);
    let (sign, digits) = match text.as_bytes().first()? {
        b'-' => (-1, &text[1..]),
        b'+' => (1, &text[1..]),
        _ => (1, text),
    };
    let prefixed = |base, letters: [char; 2]| {
        let rest = digits.strip_prefix('0')?.strip_prefix(letters)?;
        Some((base, rest.strip_prefix('_').unwrap_or(rest)))
    };
    let prefix = prefixed(16, ['x', 'X']).or(prefixed(8, ['o', 'O'])).or(prefixed(2, ['b', 'B']));
    let (base, digits) = prefix.unwrap_or((10, digits));
    let grouped = digits.split('_').all(|g| !g.is_empty() && g.chars().all(|c| c.is_digit(base)));
    let digits = digits.replace('_', "");
    let octal_like = base == 10 && digits.starts_with('0') && digits.contains(|c| c != '0');
    if !grouped || octal_like {
        return None;
    }
    Some(sign * i64::from_str_radix(&digits, base).ok()?)
}

/// A path without its empty and "." parts.
fn tidy_path(path: &str) -> String {
    let root = match path.len() - path.trim_start_matches('/').len() {
        0 => "",
        2 => "//",
        _ => "/",
    };
    let parts: Vec<_> = path.split('/').filter(|p| !p.is_empty() && *p != ".").collect();
    let tidy = format!("{root}{}", parts.join("/"));
    if tidy.is_empty() { ".".into() } else { tidy }
}

fn looks_negative(arg: &str) -> bool {
    let rest = arg[1..].strip_prefix('.').unwrap_or(&arg[1..]);
    rest.starts_with(|c: char| c.is_ascii_digit())
}

impl Opt {
    pub fn takes_value(&self) -> bool {
        !matches!(self.kind, Kind::Help | Kind::Flag)
    }

    fn convert(&self, text: &str) -> Result<Arg, String> {
        let int = |n: Option<i64>| {
            n.map(Arg::Int).ok_or_else(|| format!("invalid int value: {}", pyfmt::repr_str(text)))
        };
        match self.kind {
            Kind::Help | Kind::Flag => Ok(Arg::Flag),
            Kind::Text => Ok(Arg::Text(text.into())),
            Kind::Path => Ok(Arg::Text(tidy_path(text))),
            Kind::Int => int(pyfmt::int(text)),
            Kind::AnyInt => int(any_int(text)),
            Kind::Seconds => pyfmt::float_of(&text.into())
                .map(Arg::Number)
                .ok_or_else(|| format!("invalid float value: {}", pyfmt::repr_str(text))),
        }
    }
}

impl Parser {
    /// Every option, "--help" first.
    pub fn options(&self) -> impl Iterator<Item = &'static Opt> + use<> {
        std::iter::once(&HELP).chain(self.options)
    }

    fn named(&self, name: &str) -> Option<&'static Opt> {
        self.options().find(|o| o.names.contains(&name))
    }

    /// Reads a whole command line.
    pub fn parse(&self, prog: &str, args: &[String], screen: &Screen) -> Result<Matches, Stop> {
        let mut matches = Matches::default();
        let unknown = self.parse_into(prog, args, screen, &mut matches)?;
        if unknown.is_empty() {
            return Ok(matches);
        }
        Err(self.wrong(prog, screen, &format!("unrecognized arguments: {}", unknown.join(" "))))
    }

    fn wrong(&self, prog: &str, screen: &Screen, message: &str) -> Stop {
        Stop::Usage(format!("{}{prog}: error: {message}\n", screen.usage(self, prog)))
    }

    /// Returns the arguments that mean nothing here.
    fn parse_into(
        &self, prog: &str, args: &[String], screen: &Screen, out: &mut Matches,
    ) -> Result<Vec<String>, Stop> {
        let wrong = |message: &str| self.wrong(prog, screen, message);
        // After "--" nothing is an option.
        let last = args.iter().position(|a| a == "--").unwrap_or(args.len());
        let options: Vec<_> = args[..last].iter().map(|a| self.classify(a)).collect();
        let mut unknown = Vec::new();
        let mut nested = Vec::new();
        let mut had_rest = false;
        let mut given = 0;
        let mut i = 0;
        while i < args.len() {
            if let Some(Some(found)) = options.get(i) {
                let next = args.get(i + 1).filter(|_| matches!(options.get(i + 1), Some(None)));
                let (used, stray) = self.option(prog, &args[i], found, next, screen, out)?;
                unknown.extend(stray);
                i += used;
                continue;
            }
            let end = (i..last).find(|n| options[*n].is_some()).unwrap_or(args.len());
            match self.rest {
                Rest::Commands { key, commands } => {
                    let start = if args[i] == "--" { i + 1 } else { i };
                    let Some(name) = args.get(start) else {
                        unknown.push(args[i].clone());
                        break;
                    };
                    let Some(command) = commands.iter().find(|c| c.name == name) else {
                        return Err(wrong(&invalid_choice(key, name, commands.iter().map(|c| c.name))));
                    };
                    out.commands.push(command.name);
                    had_rest = true;
                    let prog = format!("{prog} {name}");
                    nested = command.parser.parse_into(&prog, &args[start + 1..], screen, out)?;
                    break;
                }
                Rest::Choice { key, choices } if !had_rest => {
                    let at = if args[i] == "--" { i + 1 } else { i };
                    let Some(word) = args.get(at) else { break };
                    if !choices.contains(&word.as_str()) {
                        return Err(wrong(&invalid_choice(key, word, choices.iter().copied())));
                    }
                    out.args.push((key, Arg::Text(word.clone())));
                    had_rest = true;
                    i = at + 1;
                    continue;
                }
                Rest::Words { key, .. } if !had_rest => {
                    let mut words = args[i..end].to_vec();
                    if let Some(at) = words.iter().position(|w| w == "--") {
                        words.remove(at);
                    }
                    out.args.push((key, Arg::Words(words)));
                    had_rest = true;
                }
                Rest::Optional(words) => {
                    let texts = args[i..end].iter().enumerate();
                    for (_, text) in texts.filter(|(n, _)| i + n != last) {
                        match words.get(given) {
                            Some(word) => out.args.push((word.key, Arg::Text(text.clone()))),
                            None => unknown.push(text.clone()),
                        }
                        given += 1;
                    }
                }
                _ => unknown.extend_from_slice(&args[i..end]),
            }
            i = end;
        }
        if let (Rest::Commands { key, .. } | Rest::Choice { key, .. }, false) = (&self.rest, had_rest) {
            return Err(wrong(&format!("the following arguments are required: {key}")));
        }
        unknown.extend(nested);
        Ok(unknown)
    }

    /// The options `arg` may stand for; None when it is not an option.
    fn classify(&self, arg: &str) -> Option<Vec<Found>> {
        if !arg.starts_with('-') || arg.len() == 1 {
            return None;
        }
        let found = |opt, name: &str, attached| Found { opt, name: name.into(), attached };
        if let Some(opt) = self.named(arg) {
            return Some(vec![found(Some(opt), arg, None)]);
        }
        let (name, value) = match arg.split_once('=') {
            Some((name, value)) => (name, Some((true, value.to_string()))),
            None => (arg, None),
        };
        if let Some(opt) = self.named(name) {
            return Some(vec![found(Some(opt), name, value)]);
        }
        // "-ofile"
        let short = arg.char_indices().nth(2).map(|(at, _)| arg.split_at(at)).filter(|(s, _)| *s != "--");
        let mut all = Vec::new();
        for opt in self.options() {
            for full in opt.names {
                if let Some((_, rest)) = short.filter(|(s, _)| s == full) {
                    all.push(found(Some(opt), full, Some((false, rest.into()))));
                } else if full.starts_with(name) {
                    all.push(found(Some(opt), full, value.clone()));
                }
            }
        }
        if !all.is_empty() {
            return Some(all);
        }
        if looks_negative(arg) || arg.contains(' ') {
            return None;
        }
        Some(vec![found(None, arg, None)])
    }

    /// Takes one option, and its value from `next`. Returns how many
    /// arguments that were, and what of it means nothing.
    fn option(
        &self, prog: &str, arg: &str, found: &[Found], next: Option<&String>, screen: &Screen, out: &mut Matches,
    ) -> Result<(usize, Option<String>), Stop> {
        let wrong = |message: &str| self.wrong(prog, screen, message);
        let [Found { opt, name, attached }] = found else {
            let names: Vec<_> = found.iter().map(|f| f.name.as_str()).collect();
            return Err(wrong(&format!("ambiguous option: {arg} could match {}", names.join(", "))));
        };
        let Some(mut opt) = *opt else { return Ok((1, Some(arg.into()))) };
        let (mut short, mut attached) = (!name.starts_with("--"), attached.clone());
        let mut taken: Vec<(&Opt, String)> = Vec::new();
        let mut used = 1;
        let mut stray = None;
        // One round for each of "-xyz".
        loop {
            let bad = |message: &str| wrong(&format!("argument {}: {message}", opt.names.join("/")));
            match (attached, opt.takes_value()) {
                (None, false) => taken.push((opt, String::new())),
                (None, true) => {
                    taken.push((opt, next.ok_or_else(|| bad("expected one argument"))?.clone()));
                    used = 2;
                }
                (Some((_, value)), true) => taken.push((opt, value)),
                (Some((equals, rest)), false) => {
                    let letter = rest.chars().next().filter(|c| short && !equals && *c != '-');
                    let Some(letter) = letter else {
                        return Err(bad(&format!("ignored explicit argument {}", pyfmt::repr_str(&rest))));
                    };
                    taken.push((opt, String::new()));
                    if let Some(other) = self.named(&format!("-{letter}")) {
                        let rest = &rest[letter.len_utf8()..];
                        attached = match rest.strip_prefix('=') {
                            Some(value) => Some((true, value.into())),
                            None => (!rest.is_empty()).then(|| (false, rest.into())),
                        };
                        (opt, short) = (other, true);
                        continue;
                    }
                    stray = Some(format!("-{rest}"));
                }
            }
            break;
        }
        for (opt, value) in taken {
            if matches!(opt.kind, Kind::Help) {
                return Err(Stop::Help(screen.help(self, prog)));
            }
            let named = |m: String| wrong(&format!("argument {}: {m}", opt.names.join("/")));
            out.args.push((opt.key, opt.convert(&value).map_err(named)?));
        }
        Ok((used, stray))
    }
}
