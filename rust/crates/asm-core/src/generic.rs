//! How often generic mode looks for the output it waits for.

use asm_pw::Sink;

/// Every pass at first: the output appears soon after login.
const FAST_TRIES: u32 = 15;
const SLOW_RETRY_S: f64 = 10.0;

/// The output and microphone settings.
pub type Wanted = [String; 2];

#[derive(Default)]
pub struct Scan {
    /// What the channels were built for.
    done: Option<Wanted>,
    want: Option<Wanted>,
    tries: u32,
    next: f64,
    /// The graph's generation at the last look.
    seen: Option<u64>,
}

impl Scan {
    /// Whether this pass has to look: not while the channels stand
    /// (`built`), at once when the graph changed, else less and less often.
    pub fn due(&mut self, want: &Wanted, built: bool, now: f64, graph: u64) -> bool {
        if built && self.done.as_ref() == Some(want) {
            return false;
        }
        if self.want.as_ref() != Some(want) {
            *self = Scan { done: self.done.take(), want: Some(want.clone()), ..Scan::default() };
        }
        let changed = self.seen.replace(graph).is_some_and(|g| g != graph);
        if now < self.next && !changed {
            return false;
        }
        self.tries = self.tries.saturating_add(1);
        if self.tries >= FAST_TRIES {
            self.next = now + SLOW_RETRY_S;
        }
        true
    }

    pub fn built(&mut self, want: Wanted) {
        self.done = Some(want);
        self.tries = 0;
        self.next = 0.0;
    }
}

/// What a node is called to the user.
pub fn description(s: &Sink) -> &str {
    [s.prop("node.description"), &s.description, &s.name].into_iter().find(|d| !d.is_empty()).unwrap_or("")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pace() {
        let want = ["sink".to_string(), String::new()];
        let mut s = Scan::default();
        // Five minutes of passes without the output.
        let asked = (0..150).filter(|i| s.due(&want, false, f64::from(*i) * 2.0, 7)).count();
        assert!((30..=45).contains(&asked), "{asked}");
        assert!(!s.due(&want, false, 300.0, 7));
        assert!(s.due(&want, false, 300.0, 8), "a changed graph is looked at");
        s.built(want.clone());
        assert!(!s.due(&want, true, 1000.0, 9));
        assert!(s.due(&["other".into(), String::new()], true, 1000.0, 9), "another output was chosen");
        assert!(s.due(&want, false, 1000.0, 9), "the channels are gone");
    }
}
