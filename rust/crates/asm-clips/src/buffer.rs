//! The rolling buffer of encoded media. Pure logic, generic over the
//! payload, so the trimming rules are testable without a screen.

use std::collections::VecDeque;

pub const SECOND: i64 = 1_000_000_000;

/// How far the newest video frame may trail the newest audio before the
/// video counts as dead.
pub const STALE_VIDEO_NS: i64 = 5 * SECOND;

/// One encoded unit, with the time it was captured at (ns).
#[derive(Clone, Debug)]
pub struct Frame<P> {
    pub pts: i64,
    pub duration: i64,
    pub keyframe: bool,
    pub payload: P,
}

/// One stream's rolling window of frames.
#[derive(Clone, Debug)]
pub struct Track<P> {
    pub name: String,
    window_ns: i64,
    frames: VecDeque<Frame<P>>,
}

impl<P> Track<P> {
    fn new(name: &str, window_ns: i64) -> Self {
        Track { name: name.into(), window_ns, frames: VecDeque::new() }
    }

    pub fn len(&self) -> usize {
        self.frames.len()
    }
    pub fn is_empty(&self) -> bool {
        self.frames.is_empty()
    }
    pub fn frames(&self) -> impl Iterator<Item = &Frame<P>> {
        self.frames.iter()
    }

    /// Appends a frame and drops what has aged out of the window, back to a
    /// keyframe. Out-of-order frames are dropped.
    pub fn push(&mut self, f: Frame<P>) {
        if let Some(last) = self.latest_pts().filter(|l| f.pts < *l) {
            log::debug!("dropping out-of-order frame on {}: {} after {last}", self.name, f.pts);
            return;
        }
        let horizon = f.pts.saturating_sub(self.window_ns);
        self.frames.push_back(f);
        let keep = self
            .frames
            .iter()
            .enumerate()
            .take_while(|(_, f)| f.pts < horizon)
            .filter(|(_, f)| f.keyframe)
            .last()
            .map_or(0, |(i, _)| i);
        self.frames.drain(..keep);
    }

    /// How much history the track holds.
    pub fn span_ns(&self) -> i64 {
        match (self.frames.front(), self.frames.back()) {
            (Some(a), Some(b)) => b.pts - a.pts,
            _ => 0,
        }
    }

    pub fn latest_pts(&self) -> Option<i64> {
        self.frames.back().map(|f| f.pts)
    }

    /// Frames per second over the last `window_ns`.
    pub fn rate_hz(&self, window_ns: i64) -> f64 {
        let Some(last) = self.latest_pts() else { return 0.0 };
        let recent = || self.frames.iter().rev().take_while(|f| f.pts >= last - window_ns);
        let first = recent().last().map_or(last, |f| f.pts);
        rate(recent().count(), last - first)
    }

    /// The average rate over everything held.
    pub fn average_hz(&self) -> f64 {
        rate(self.len(), self.span_ns())
    }

    /// The keyframe to start a `requested_ns` clip ending at `now_ns` on.
    pub fn start_for(&self, requested_ns: i64, now_ns: i64) -> Option<i64> {
        let target = now_ns - requested_ns;
        let mut keys = self.frames.iter().filter(|f| f.keyframe).map(|f| f.pts);
        let first = keys.next()?;
        Some(keys.take_while(|p| *p <= target).last().unwrap_or(first))
    }
}

/// `count` frames spanning `span_ns` as a rate; 0 when there is none.
pub fn rate(count: usize, span_ns: i64) -> f64 {
    if count < 2 || span_ns <= 0 { 0.0 } else { (count - 1) as f64 * SECOND as f64 / span_ns as f64 }
}

/// What [`ClipBuffer::take`] cut: the tracks with frames, video first.
#[derive(Clone, Debug)]
pub struct Cut<P> {
    pub tracks: Vec<(String, Vec<Frame<P>>)>,
    pub seconds: f64,
}

/// The video track plus any number of audio tracks.
#[derive(Clone, Debug)]
pub struct ClipBuffer<P> {
    window_ns: i64,
    pub video: Option<Track<P>>,
    pub audio: Vec<Track<P>>,
}

impl<P: Clone> ClipBuffer<P> {
    pub fn new(window_s: f64) -> Self {
        ClipBuffer { window_ns: (window_s * SECOND as f64) as i64, video: None, audio: Vec::new() }
    }

    pub fn add_video(&mut self, name: &str) {
        self.video = Some(Track::new(name, self.window_ns));
    }

    /// Creates an audio track, or empties the one of that name.
    pub fn add_audio(&mut self, name: &str) {
        let t = Track::new(name, self.window_ns);
        match self.audio.iter_mut().find(|t| t.name == name) {
            Some(old) => *old = t,
            None => self.audio.push(t),
        }
    }

    pub fn track_mut(&mut self, name: &str) -> Option<&mut Track<P>> {
        self.video.iter_mut().chain(&mut self.audio).find(|t| t.name == name)
    }

    /// Video first, then audio in the order added.
    pub fn tracks(&self) -> impl Iterator<Item = &Track<P>> {
        self.video.iter().chain(&self.audio)
    }

    /// The newest timestamp on any track.
    pub fn now_ns(&self) -> i64 {
        self.tracks().filter_map(Track::latest_pts).max().unwrap_or(0).max(0)
    }

    /// The span, in seconds, of the shortest track that holds anything.
    pub fn ready_s(&self) -> f64 {
        let min = self.tracks().filter(|t| !t.is_empty()).map(Track::span_ns).min();
        min.unwrap_or(0) as f64 / SECOND as f64
    }

    /// Cuts a clip of at most `seconds` ending now; None when there is
    /// nothing to start one on.
    pub fn take(&self, seconds: f64) -> Option<Cut<P>> {
        let requested = (seconds * SECOND as f64) as i64;
        let now = self.now_ns();
        if now == 0 {
            return None;
        }
        let video = self.video.as_ref().filter(|v| {
            let Some(last) = v.latest_pts() else { return false };
            let fresh = now - last <= STALE_VIDEO_NS;
            if !fresh {
                let ago = (now - last) as f64 / SECOND as f64;
                log::warn!("video stopped {ago:.1}s ago — saving the audio only");
            }
            fresh
        });
        let start = match video {
            Some(v) => v.start_for(requested, now)?,
            None => (now - requested).max(0),
        };
        let tracks: Vec<_> = video
            .into_iter()
            .chain(&self.audio)
            .map(|t| {
                (t.name.clone(), t.frames.iter().filter(|f| f.pts >= start).cloned().collect::<Vec<_>>())
            })
            .filter(|(_, f)| !f.is_empty())
            .collect();
        Some(Cut { tracks, seconds: (now - start) as f64 / SECOND as f64 })
    }
}
