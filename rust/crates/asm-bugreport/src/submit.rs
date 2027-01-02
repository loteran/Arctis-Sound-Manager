//! Sending a report, when its author asks for it.

use crate::Machine;
use crate::machine::file_name;
use asm_base::pyfmt;

const REPOSITORY: &str = "loteran/Arctis-Sound-Manager";

fn quote(text: &str) -> String {
    let safe = |b: &u8| b.is_ascii_alphanumeric() || b"_.-~/".contains(b);
    let one = |b: u8| if safe(&b) { char::from(b).to_string() } else { format!("%{b:02X}") };
    text.bytes().map(one).collect()
}

/// The page that opens an issue with this title and text.
pub fn github_issue_url(title: &str, body: &str) -> String {
    let body = if body.is_empty() { String::new() } else { format!("&body={}", quote(body)) };
    format!("https://github.com/{REPOSITORY}/issues/new?labels=bug&title={}{body}", quote(title))
}

impl Machine {
    /// Whether the GitHub CLI is installed and signed in.
    pub fn gh_ready(&self) -> bool {
        self.output_if_ok(&["which", "gh"], 2.0).is_some_and(|path| !path.is_empty())
            && self.run(&["gh", "auth", "status"], 4.0).is_ok_and(|o| o.ok())
    }

    /// Uploads a written report as a secret gist and opens an issue that
    /// links to it. The address of the issue, None when that failed.
    pub fn submit(&self, title: &str, body: &str, report: &str) -> Option<String> {
        let description = format!("Arctis Sound Manager — {title}");
        let name = file_name(report);
        let gist = ["gh", "gist", "create", "--filename", name, "--desc", &description, report];
        let gist = self.output_if_ok(&gist, 15.0)?;
        let gist = pyfmt::splitlines(&gist).last()?.trim().to_string();
        if !gist.starts_with("https://") {
            return None;
        }
        let body = format!("{body}\n\n## Full diagnostic (gist)\n{gist}\n");
        let issue =
            ["gh", "issue", "create", "--repo", REPOSITORY, "--label", "bug", "--title", title, "--body", &body];
        let issue = self.output_if_ok(&issue, 15.0)?;
        let mut lines = issue.lines().map(str::trim);
        lines.find(|l| l.starts_with("https://") && l.contains("/issues/")).map(String::from)
    }
}
