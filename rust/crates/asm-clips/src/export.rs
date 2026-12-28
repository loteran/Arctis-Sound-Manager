//! Exports: trim a clip, mix its tracks down, hit a target size; and what
//! ffprobe / ffmpeg can say about a clip.

use crate::library::TrackMix;
use crate::paths::{name, size};
use crate::{complaint, find};
use asm_base::{Cmd, Runner, pyfmt};
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

const AUDIO_KBPS: i64 = 128;
const SIZE_HEADROOM: f64 = 0.94;
const MIN_VIDEO_KBPS: i64 = 300;
/// A track whose loudest sample is below this counts as silent.
const SILENT_PEAK_DB: f64 = -70.0;
const EXPORT_TIMEOUT_S: f64 = 300.0;

/// The export rates offered on top of "leave it alone".
pub const EXPORT_FPS_CHOICES: [u32; 3] = [15, 30, 60];

impl TrackMix {
    fn gain(&self) -> f64 {
        if self.muted { 0.0 } else { self.volume.max(0.0) }
    }
}

#[derive(Clone, Debug)]
pub struct ExportPlan {
    pub source: PathBuf,
    pub destination: PathBuf,
    pub start_s: f64,
    pub end_s: f64,
    pub target_mb: Option<f64>,
    pub tracks: Vec<TrackMix>,
    pub fps: Option<u32>,
}

impl ExportPlan {
    fn duration_s(&self) -> f64 {
        (self.end_s - self.start_s).max(0.0)
    }
}

/// A plan that cannot be met; the message is for the user.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PlanError(pub String);

impl std::fmt::Display for PlanError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}
impl std::error::Error for PlanError {}

/// Python's `format(x, "g")`.
fn format_g(x: f64) -> String {
    let sci = format!("{x:.5e}");
    let Some((mantissa, exp)) = sci.split_once('e') else { return sci };
    let exp: i32 = exp.parse().unwrap_or(0);
    let trim = |s: &str| match s.contains('.') {
        true => s.trim_end_matches('0').trim_end_matches('.').to_string(),
        false => s.to_string(),
    };
    if (-4..6).contains(&exp) {
        trim(&format!("{x:.*}", (5 - exp) as usize))
    } else {
        format!("{}e{}{:02}", trim(mantissa), if exp < 0 { '-' } else { '+' }, exp.abs())
    }
}

/// The video bitrate that lands `duration_s` inside `target_mb`.
pub fn video_bitrate_kbps(target_mb: f64, duration_s: f64, tracks: usize) -> Result<i64, PlanError> {
    if duration_s.is_nan() || duration_s <= 0.0 {
        return Err(PlanError("clip has no duration".into()));
    }
    if target_mb.is_nan() || target_mb <= 0.0 {
        return Err(PlanError("target size must be positive".into()));
    }
    let total = target_mb * 8.0 * 1024.0 * SIZE_HEADROOM;
    let audio = AUDIO_KBPS as f64 * duration_s * tracks.max(1) as f64;
    let kbps = ((total - audio) / duration_s) as i64;
    if kbps < MIN_VIDEO_KBPS {
        return Err(PlanError(format!(
            "{} MB is not enough for {duration_s:.0}s ({kbps} kbit/s of video) — trim it shorter or pick a larger size",
            format_g(target_mb)
        )));
    }
    Ok(kbps)
}

pub(crate) fn ffmpeg(run: &dyn Runner) -> String {
    find(run, "ffmpeg").unwrap_or_else(|| "ffmpeg".into())
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Encoder {
    X264,
    Nvenc,
}

/// The ffmpeg invocation for `plan`.
pub fn build_command(
    run: &dyn Runner, plan: &ExportPlan, encoder: Encoder,
) -> Result<Vec<String>, PlanError> {
    if plan.tracks.is_empty() {
        return Err(PlanError("no audio tracks selected".into()));
    }
    let audible: Vec<(usize, f64)> =
        plan.tracks.iter().map(TrackMix::gain).enumerate().filter(|(_, g)| *g > 0.0).collect();
    let mut cmd = vec![ffmpeg(run)];
    let mut add = |args: &[&str]| cmd.extend(args.iter().map(|a| a.to_string()));
    add(&["-hide_banner", "-loglevel", "error", "-y"]);
    if plan.start_s > 0.0 {
        add(&["-ss", &format!("{:.3}", plan.start_s)]);
    }
    add(&["-i", &plan.source.to_string_lossy()]);
    if plan.duration_s() > 0.0 {
        add(&["-t", &format!("{:.3}", plan.duration_s())]);
    }
    if audible.is_empty() {
        add(&["-map", "0:v:0", "-an"]);
    } else {
        let volumes: String =
            audible.iter().map(|(i, g)| format!("[0:a:{i}]volume={g:.3}[a{i}];")).collect();
        let inputs: String = audible.iter().map(|(i, _)| format!("[a{i}]")).collect();
        let n = audible.len();
        let graph = format!(
            "{volumes}{inputs}amix=inputs={n}:normalize=0,alimiter=limit=0.97:level=false:attack=5:release=60[aout]"
        );
        add(&["-filter_complex", &graph, "-map", "0:v:0", "-map", "[aout]"]);
    }
    let target = plan
        .target_mb
        .map(|mb| video_bitrate_kbps(mb, plan.duration_s(), audible.len()))
        .transpose()?;
    match (target, plan.fps, encoder) {
        (Some(_), _, Encoder::Nvenc) => {
            add(&["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr"]);
        }
        (Some(_), _, Encoder::X264) => add(&["-c:v", "libx264", "-preset", "medium"]),
        (None, Some(_), Encoder::Nvenc) => {
            add(&["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", "20", "-b:v", "0"]);
        }
        (None, Some(_), Encoder::X264) => {
            add(&["-c:v", "libx264", "-preset", "veryfast", "-crf", "20"]);
        }
        (None, None, _) => add(&["-c:v", "copy"]),
    }
    if let Some(kbps) = target {
        let max = (kbps as f64 * 1.2) as i64;
        add(&["-b:v", &format!("{kbps}k"), "-maxrate", &format!("{max}k")]);
        add(&["-bufsize", &format!("{}k", kbps * 2)]);
    }
    if let Some(fps) = plan.fps {
        add(&["-r", &fps.to_string()]);
    }
    if !audible.is_empty() {
        add(&["-c:a", "aac", "-b:a", &format!("{AUDIO_KBPS}k")]);
    }
    add(&["-movflags", "+faststart", &plan.destination.to_string_lossy()]);
    Ok(cmd)
}

/// Whether h264_nvenc can actually encode here. Probed once.
fn have_nvenc(run: &dyn Runner) -> bool {
    static PROBED: OnceLock<bool> = OnceLock::new();
    *PROBED.get_or_init(|| {
        let Some(ff) = find(run, "ffmpeg") else { return false };
        let argv = [
            ff.as_str(), "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
            "color=c=black:s=256x144:d=0.1", "-c:v", "h264_nvenc", "-f", "null", "-",
        ];
        run.run(&Cmd::new(&argv).timeout(15.0)).is_ok_and(|r| r.ok())
    })
}

/// Runs the export: the file written, None when ffmpeg failed. The folder it
/// goes to must exist.
pub fn export(run: &dyn Runner, plan: &ExportPlan) -> Result<Option<PathBuf>, PlanError> {
    build_command(run, plan, Encoder::X264).inspect_err(|e| log::warn!("cannot export: {e}"))?;
    log::info!("exporting {} to {}", name(&plan.source), name(&plan.destination));
    let encodes = plan.target_mb.is_some() || plan.fps.is_some();
    let done = || Ok(Some(plan.destination.clone()));
    if encodes && have_nvenc(run) {
        if run_fitted(run, plan, Encoder::Nvenc)? {
            return done();
        }
        log::warn!("h264_nvenc export failed — retrying on the CPU");
    }
    if run_fitted(run, plan, Encoder::X264)? { done() } else { Ok(None) }
}

/// Makes a re-encode keep every captured frame. A clip's frames come at
/// irregular times, and its header only names their average rate: the encoder
/// counts time in steps of that rate and drops the frames that share a step.
/// Millisecond steps (Matroska's own) keep them apart.
fn keep_frames(cmd: &[String]) -> Vec<String> {
    let mut out = cmd.to_vec();
    let at = out.len().saturating_sub(1);
    out.splice(at..at, ["-enc_time_base".into(), "1:1000".into()]);
    out
}

/// Runs the export. One for a size is tried with every frame kept, then at
/// the clip's average rate, then aimed lower: rate control is loose on a
/// short clip, and a file over the limit is of no use.
fn run_fitted(run: &dyn Runner, plan: &ExportPlan, encoder: Encoder) -> Result<bool, PlanError> {
    let cmd = build_command(run, plan, encoder)?;
    let Some(mb) = plan.target_mb else { return Ok(run_export(run, &cmd, plan)) };
    let over = || size(&plan.destination) as f64 / (mb * 1024.0 * 1024.0);
    if plan.fps.is_none() && run_export(run, &keep_frames(&cmd), plan) {
        if over() <= 1.0 {
            return Ok(true);
        }
        log::info!("export came out over the target size — encoding at the clip's average rate");
    }
    if !run_export(run, &cmd, plan) {
        return Ok(false);
    }
    if over() > 1.0 {
        let lower = ExportPlan { target_mb: Some(mb / over() * 0.95), ..plan.clone() };
        if let Ok(cmd) = build_command(run, &lower, encoder) {
            log::info!("export came out over the target size — aiming lower");
            return Ok(run_export(run, &cmd, plan));
        }
    }
    Ok(true)
}

fn run_export(run: &dyn Runner, cmd: &[String], plan: &ExportPlan) -> bool {
    match run.run(&Cmd::new(cmd).timeout(EXPORT_TIMEOUT_S)) {
        Ok(r) if r.ok() && size(&plan.destination) > 0 => return true,
        Ok(r) if r.ok() => log::error!("export produced no file"),
        Ok(r) => log::error!("ffmpeg failed: {}", complaint(&r, 400)),
        Err(e) => log::error!("export failed to run: {e}"),
    }
    let _ = std::fs::remove_file(&plan.destination);
    false
}

/// ffprobe's answer about `path`, None when it cannot be asked.
fn probe(run: &dyn Runner, args: &[&str], path: &Path) -> Option<String> {
    let bin = find(run, "ffprobe")?;
    let path = path.to_string_lossy();
    let argv = [&[bin.as_str(), "-v", "error"], args, &["-of", "csv=p=0", &path]].concat();
    Some(run.run(&Cmd::new(&argv).timeout(15.0)).ok().filter(|r| r.ok())?.out())
}

/// The names of the audio tracks in `path`, in order.
pub fn probe_tracks(run: &dyn Runner, path: &Path) -> Vec<String> {
    let args = ["-select_streams", "a", "-show_entries", "stream=index:stream_tags=title"];
    let out = probe(run, &args, path).unwrap_or_default();
    pyfmt::splitlines(&out)
        .into_iter()
        .enumerate()
        .map(|(n, line)| match line.split_once(',').map(|(_, t)| csv_field(pyfmt::strip(t))) {
            Some(t) if !t.is_empty() => t,
            _ => format!("Track {}", n + 1),
        })
        .collect()
}

/// One field as ffprobe's csv writer quotes it.
fn csv_field(s: &str) -> String {
    match s.strip_prefix('"').and_then(|s| s.strip_suffix('"')) {
        Some(inner) => inner.replace("\"\"", "\""),
        None => s.to_string(),
    }
}

/// `path`'s length in seconds, 0 when unreadable.
pub fn duration_s(run: &dyn Runner, path: &Path) -> f64 {
    probe(run, &["-show_entries", "format=duration"], path)
        .and_then(|s| pyfmt::parse_float(&s))
        .filter(|d| d.is_finite())
        .unwrap_or(0.0)
}

/// `path`'s video frames over its length.
pub fn recorded_fps(run: &dyn Runner, path: &Path, duration: f64) -> Option<f64> {
    if duration.is_nan() || duration <= 0.0 {
        return None;
    }
    let args =
        ["-select_streams", "v:0", "-count_packets", "-show_entries", "stream=nb_read_packets"];
    let out = probe(run, &args, path)?;
    let frames = pyfmt::int(out.split(',').next()?)?;
    Some(frames as f64 / duration).filter(|f| (1.0..=240.0).contains(f))
}

/// The loudest sample in audio track `index`, None when unknown.
fn track_peak_db(run: &dyn Runner, path: &Path, index: usize) -> Option<f64> {
    let ff = find(run, "ffmpeg")?;
    let (path, map) = (path.to_string_lossy(), format!("0:a:{index}"));
    let argv = [
        ff.as_str(), "-hide_banner", "-nostats", "-i", &path, "-map", &map, "-af", "volumedetect",
        "-f", "null", "-",
    ];
    let r = run.run(&Cmd::new(&argv).timeout(30.0)).ok()?;
    let err = r.err();
    let (_, after) = err.split_once("max_volume:")?;
    pyfmt::parse_float(after.split_whitespace().next()?)
}

/// Which of the first `count` audio tracks are silent.
pub fn silent_tracks(run: &dyn Runner, path: &Path, count: usize) -> Vec<bool> {
    (0..count).map(|i| track_peak_db(run, path, i).is_some_and(|p| p <= SILENT_PEAK_DB)).collect()
}

/// Writes each of the first `count` audio tracks into its own file under
/// `into`; None if any fails.
pub fn split_tracks(
    run: &dyn Runner, path: &Path, count: usize, into: &Path,
) -> Option<Vec<PathBuf>> {
    let ff = find(run, "ffmpeg").filter(|_| count > 0)?;
    let source = path.to_string_lossy();
    (0..count)
        .map(|i| {
            let target = into.join(format!("track_{i}.mka"));
            let (map, out) = (format!("0:a:{i}"), target.to_string_lossy());
            let argv = [
                ff.as_str(), "-hide_banner", "-loglevel", "error", "-y", "-i", &source, "-map", &map,
                "-c", "copy", &out,
            ];
            let ok = run.run(&Cmd::new(&argv).timeout(60.0)).is_ok_and(|r| r.ok());
            if !ok || size(&target) == 0 {
                log::debug!("track {i} of {} did not split", name(path));
                return None;
            }
            Some(target)
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sized_export_keeps_every_frame() {
        let cmd = ["ffmpeg", "-i", "a.mkv", "b.mp4"].map(String::from);
        assert_eq!(keep_frames(&cmd), ["ffmpeg", "-i", "a.mkv", "-enc_time_base", "1:1000", "b.mp4"]);
    }

    #[test]
    fn general_format() {
        for (x, want) in [
            (10.0, "10"), (0.5, "0.5"), (8.25, "8.25"), (1234567.0, "1.23457e+06"), (999999.5, "1e+06"),
            (0.0001, "0.0001"), (0.00001234, "1.234e-05"), (0.0, "0"), (100000.0, "100000"),
        ] {
            assert_eq!(format_g(x), want);
        }
    }

    #[test]
    fn csv_quotes() {
        assert_eq!(csv_field("Game"), "Game");
        assert_eq!(csv_field("\"a, \"\"b\"\"\""), "a, \"b\"");
    }
}
