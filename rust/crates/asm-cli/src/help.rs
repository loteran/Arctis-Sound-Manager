//! How the usage and the help are laid out.

use crate::args::{Kind, Opt, Parser, Rest};
use std::collections::VecDeque;

/// Where the text goes.
pub struct Screen {
    /// What the program is, for its own help.
    pub about: String,
    pub width: i64,
    pub color: bool,
}

const RESET: &str = "\x1b[0m";
const HEADING: &str = "\x1b[1;34m";
const PROG: &str = "\x1b[1;35m";

fn len(text: &str) -> i64 {
    text.chars().count() as i64
}

fn spaces(n: i64) -> String {
    " ".repeat(usize::try_from(n).unwrap_or(0))
}

/// A text with its colours, and how wide it is without them.
#[derive(Clone)]
struct Piece {
    text: String,
    width: i64,
}

/// A line of the help: a name and what it is.
struct Row {
    indent: i64,
    label: Piece,
    help: &'static str,
}

/// Cuts a text where a line may end: around spaces, and after a hyphen
/// within a word.
fn chunks(text: &str) -> VecDeque<String> {
    let chars: Vec<char> = text.chars().collect();
    let letter = |i: usize| chars.get(i).is_some_and(|c| c.is_alphabetic());
    let mut out = VecDeque::from([String::new()]);
    for (i, &c) in chars.iter().enumerate() {
        let hyphen = i > 2 && chars[i - 1] == '-' && letter(i - 3) && letter(i - 2) && letter(i) && letter(i + 1);
        if hyphen || c == ' ' || i > 0 && chars[i - 1] == ' ' {
            out.push_back(String::new());
        }
        out.back_mut().expect("starts with one").push(c);
    }
    out.retain(|c| !c.is_empty());
    out
}

/// Breaks a text of single spaces into lines.
fn wrap(text: &str, width: i64) -> Vec<String> {
    let mut chunks = chunks(text);
    let mut lines: Vec<String> = Vec::new();
    while !chunks.is_empty() {
        let mut line = String::new();
        if !lines.is_empty() {
            chunks.pop_front_if(|c| c == " ");
        }
        while let Some(chunk) = chunks.pop_front_if(|c| len(&line) + len(c) <= width) {
            line += &chunk;
        }
        // A word longer than a line is cut, at a hyphen if it has one.
        let room = usize::try_from(width - len(&line)).unwrap_or(0);
        if let Some(word) = chunks.pop_front_if(|c| len(c) > width) {
            let cut: Vec<char> = word.chars().take(room).collect();
            let hyphen = cut.iter().rposition(|c| *c == '-').filter(|at| cut[..*at].iter().any(|c| *c != '-'));
            let end = hyphen.map_or(room.max(usize::from(line.is_empty())), |at| at + 1);
            line.extend(word.chars().take(end));
            chunks.push_front(word.chars().skip(end).collect());
        }
        let line = line.trim_end();
        if !line.is_empty() {
            lines.push(line.into());
        }
    }
    lines
}

/// Puts pieces on lines, the first of which has `start` columns taken, the
/// others `indent`.
fn fill(pieces: &[Piece], start: i64, indent: i64, width: i64) -> Vec<String> {
    let mut lines: Vec<String> = Vec::new();
    let mut taken = start - 1;
    let mut line = Vec::new();
    for piece in pieces {
        if taken + 1 + piece.width > width && !line.is_empty() {
            lines.push(std::mem::take(&mut line).join(" "));
            taken = indent - 1;
        }
        line.push(piece.text.as_str());
        taken += piece.width + 1;
    }
    if !line.is_empty() {
        lines.push(line.join(" "));
    }
    lines
}

/// The value of an option, as the help calls it.
fn metavar(opt: &Opt) -> String {
    if matches!(opt.kind, Kind::Seconds) { "S".into() } else { opt.key.to_uppercase() }
}

fn choice_names(choices: &[&str]) -> String {
    format!("{{{}}}", choices.join(","))
}

fn command_names(parser: &Parser) -> String {
    let Rest::Commands { commands, .. } = parser.rest else { return String::new() };
    format!("{{{}}}", commands.iter().map(|c| c.name).collect::<Vec<_>>().join(","))
}

impl Screen {
    fn paint(&self, color: &str, text: &str) -> String {
        if self.color { format!("{color}{text}{RESET}") } else { text.into() }
    }

    /// Several parts, each with its colour (none for "").
    fn piece(&self, parts: &[(&str, &str)]) -> Piece {
        let mut text = String::new();
        for (color, part) in parts {
            text += if self.color { color } else { "" };
            text += part;
        }
        Piece { text, width: parts.iter().map(|(_, part)| len(part)).sum() }
    }

    fn usage_pieces(&self, parser: &Parser) -> (Vec<Piece>, Vec<Piece>) {
        let (label, action) = ("\x1b[33m", "\x1b[32m");
        let options = parser.options().map(|o| {
            let name = o.names[0];
            let color = if name.len() > 2 { "\x1b[36m" } else { "\x1b[32m" };
            let value = metavar(o);
            let mut parts = vec![("", "["), (color, name)];
            if o.takes_value() {
                parts.extend([("", " "), (label, value.as_str())]);
            }
            parts.push((RESET, ""));
            parts.push(("", "]"));
            self.piece(&parts)
        });
        let rest = match parser.rest {
            Rest::Nothing => Vec::new(),
            Rest::Words { metavar, .. } => vec![format!("[{metavar} ...]")],
            Rest::Optional(words) => words.iter().map(|w| format!("[{}]", w.key)).collect(),
            Rest::Choice { choices, .. } => vec![choice_names(choices)],
            Rest::Commands { .. } => vec![format!("{} ...", command_names(parser))],
        };
        let rest = rest.iter().map(|r| self.piece(&[(action, r), (RESET, "")]));
        (options.collect(), rest.collect())
    }

    /// "usage: …", with a line break at the end.
    pub fn usage(&self, parser: &Parser, prog: &str) -> String {
        let prefix = "usage: ";
        let (options, rest) = self.usage_pieces(parser);
        let all = [options.as_slice(), &rest].concat();
        let start = len(prefix) + len(prog) + 1;
        let used = start - 1 + all.iter().map(|p| p.width + 1).sum::<i64>();
        let text = if used <= self.width {
            format!(" {}", all.iter().map(|p| p.text.as_str()).collect::<Vec<_>>().join(" "))
        } else if (start - 1) as f64 <= 0.75 * self.width as f64 {
            // Beside the name.
            let name = Piece { text: String::new(), width: len(prog) };
            let options = [&[name], options.as_slice()].concat();
            let mut lines = fill(&options, len(prefix), start, self.width);
            lines.extend(fill(&rest, start, start, self.width));
            lines.join(&format!("\n{}", spaces(start)))
        } else {
            // Below it.
            let indent = len(prefix);
            let mut lines = fill(&all, indent, indent, self.width);
            if lines.len() > 1 {
                lines = fill(&options, indent, indent, self.width);
                lines.extend(fill(&rest, indent, indent, self.width));
            }
            lines.iter().map(|l| format!("\n{}{l}", spaces(indent))).collect()
        };
        format!("{}{}{text}\n", self.paint(HEADING, prefix), self.paint(PROG, prog))
    }

    fn option_label(&self, opt: &Opt) -> Piece {
        let mut parts = Vec::new();
        for name in opt.names {
            if !parts.is_empty() {
                parts.push(("", ", "));
            }
            parts.push((if name.len() > 2 { "\x1b[1;36m" } else { "\x1b[1;32m" }, *name));
            parts.push((RESET, ""));
        }
        let value = metavar(opt);
        if opt.takes_value() {
            parts.extend([("", " "), ("\x1b[1;33m", value.as_str()), (RESET, "")]);
        }
        self.piece(&parts)
    }

    pub fn help(&self, parser: &Parser, prog: &str) -> String {
        let word = |name: &str| self.piece(&[("\x1b[1;32m", name), (RESET, "")]);
        let positionals: Vec<Row> = match parser.rest {
            Rest::Nothing => Vec::new(),
            Rest::Optional(words) => {
                words.iter().map(|w| Row { indent: 2, label: word(w.key), help: w.help }).collect()
            }
            Rest::Words { metavar, help, .. } => vec![Row { indent: 2, label: word(metavar), help }],
            Rest::Choice { choices, .. } => {
                vec![Row { indent: 2, label: word(&choice_names(choices)), help: "" }]
            }
            Rest::Commands { commands, .. } => {
                let all = Row { indent: 2, label: word(&command_names(parser)), help: "" };
                let each = commands.iter().map(|c| Row { indent: 4, label: word(c.name), help: c.help });
                std::iter::once(all).chain(each).collect()
            }
        };
        let options = parser.options().map(|o| Row { indent: 2, label: self.option_label(o), help: o.help });
        let options: Vec<Row> = options.collect();

        let longest = positionals.iter().chain(&options).map(|r| r.label.width + r.indent).max().unwrap_or(0);
        let column = (longest + 2).min((self.width - 20).clamp(4, 24));
        let mut blocks = vec![self.usage(parser, prog).trim_end().to_string()];
        if !prog.contains(' ') {
            blocks.push(wrap(&self.about, self.width.max(11)).join("\n"));
        }
        for (title, rows) in [("positional arguments", positionals), ("options", options)] {
            if !rows.is_empty() {
                let rows = rows.iter().map(|r| self.row(r, column));
                let lines = std::iter::once(self.paint(HEADING, &format!("{title}:"))).chain(rows);
                blocks.push(lines.collect::<Vec<_>>().join("\n"));
            }
        }
        blocks.join("\n\n") + "\n"
    }

    fn row(&self, row: &Row, column: i64) -> String {
        let mut line = spaces(row.indent) + &row.label.text;
        if row.help.is_empty() {
            return line;
        }
        let break_ = format!("\n{}", spaces(column));
        let gap = column - 2 - row.indent - row.label.width;
        line += &if gap >= 0 { spaces(gap + 2) } else { break_.clone() };
        line + &wrap(row.help, (self.width - column).max(11)).join(&break_)
    }
}
