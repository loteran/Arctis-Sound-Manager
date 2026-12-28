//! Lowers Game, Media and Aux while someone speaks on Chat. Chat is measured
//! only while an app plays to it, so that this keeps no sound device awake.

use asm_general::Settings;
use asm_pw::Tools;
use std::io::Read;
use std::process::{Child, Command, Stdio};
use std::sync::mpsc::{Receiver, RecvTimeoutError, Sender, channel};
use std::sync::{Arc, Mutex};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

const RATE: usize = 8000;
/// Of one measure.
const STEP_S: f64 = 0.05;
/// 16 bit samples, one channel.
const STEP_BYTES: usize = RATE / 20 * 2;
/// A louder peak is speech.
const VOICE_DB: f64 = -45.0;
/// How long it stays lowered after the last word.
const HOLD_S: f64 = 0.6;
const DOWN_S: f64 = 0.15;
const UP_S: f64 = 0.8;
/// Smaller moves are not made.
const MIN_MOVE_DB: f64 = 0.25;
/// How often the settings and Chat's streams are looked at.
const LOOK: Duration = Duration::from_secs(1);
/// Chat is not measured any more when nothing played to it for so long.
const CHAT_GONE: Duration = Duration::from_secs(5);
const AFTER_FAILURE: Duration = Duration::from_secs(2);
const WITHOUT_METER: Duration = Duration::from_secs(10);
const RANGE_DB: (i64, i64) = (3, 30);

/// PulseAudio's volumes are cubic.
fn factor_of(db: f64) -> f64 {
    10f64.powf(db / 60.0)
}

fn peak_db(samples: &[u8]) -> f64 {
    let peak = samples.as_chunks::<2>().0.iter().map(|s| i16::from_le_bytes(*s).unsigned_abs()).max();
    match peak.unwrap_or(0) {
        0 => -120.0,
        p => 20.0 * (f64::from(p) / 32768.0).log10(),
    }
}

/// How far down it should be.
#[derive(Default)]
struct Envelope {
    db: f64,
    /// Since the last word.
    silent_s: Option<f64>,
}

impl Envelope {
    /// One measure later.
    fn step(&mut self, voice: bool, amount_db: f64) -> f64 {
        self.silent_s = if voice { Some(0.0) } else { self.silent_s.map(|s| s + STEP_S) };
        let target = if self.silent_s.is_some_and(|s| s < HOLD_S) { -amount_db } else { 0.0 };
        self.db = if target < self.db {
            (self.db - amount_db * STEP_S / DOWN_S).max(target)
        } else {
            (self.db + amount_db * STEP_S / UP_S).min(target)
        };
        self.db
    }
}

/// `pw-record` of what plays to Chat.
struct Meter {
    process: Child,
    measures: Receiver<Vec<u8>>,
}

impl Meter {
    fn start() -> std::io::Result<Meter> {
        const PROPS: &str = "{ stream.capture.sink=true node.name=asm-ducking-meter node.dont-reconnect=true \
                             media.role=Production }";
        let rate = RATE.to_string();
        let args = [
            "--target", "Arctis_Chat", "-P", PROPS, "--rate", &rate, "--channels", "1", "--format", "s16",
            "--latency", "50ms", "--raw", "-",
        ];
        asm_base::activity::note(asm_base::activity::Kind::Event, "chat-plays");
        asm_base::activity::spawned(&["pw-record"]);
        let mut process = Command::new("pw-record")
            .args(args)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()?;
        let (tx, measures) = channel();
        if let Some(mut out) = process.stdout.take() {
            std::thread::spawn(move || {
                let mut samples = vec![0; STEP_BYTES];
                while out.read_exact(&mut samples).is_ok() && tx.send(samples.clone()).is_ok() {}
            });
        }
        Ok(Meter { process, measures })
    }

    /// Whether there was speech; None when the program ended.
    fn voice(&self) -> Option<bool> {
        match self.measures.recv_timeout(Duration::from_millis(200)) {
            Ok(samples) => Some(peak_db(&samples) > VOICE_DB),
            Err(RecvTimeoutError::Timeout) => Some(false),
            Err(RecvTimeoutError::Disconnected) => None,
        }
    }
}

impl Drop for Meter {
    fn drop(&mut self) {
        let _ = self.process.kill();
        let _ = self.process.wait();
    }
}

struct Engine {
    tools: Arc<Tools>,
    general: Arc<Settings>,
    /// On the volumes now.
    factor: f64,
    /// Ends the thread; until then, it waits here.
    stop: Receiver<()>,
}

impl Engine {
    /// Waits; false when it is time to end.
    fn wait(&self, time: Duration) -> bool {
        self.stop.recv_timeout(time) == Err(RecvTimeoutError::Timeout)
    }

    fn set(&mut self, factor: f64) -> asm_pw::Result<()> {
        let moved_db = 60.0 * (factor / self.factor).log10().abs();
        if factor == self.factor || moved_db < MIN_MOVE_DB && factor != 1.0 {
            return Ok(());
        }
        self.tools.set_ducking(self.factor, factor)?;
        self.factor = factor;
        Ok(())
    }

    fn amount_db(&self) -> Option<f64> {
        let amount = self.general.get_int("ducking_amount_db").clamp(RANGE_DB.0, RANGE_DB.1);
        self.general.get_bool("ducking_enabled").then_some(amount as f64)
    }

    fn run(&mut self) {
        // Left by a daemon that crashed, or by WirePlumber over a reboot.
        self.factor = self.tools.ducking();
        if self.factor < 1.0 {
            log::info!("ducking: undoing what was left from last time");
        }
        loop {
            let wait = match self.lower() {
                Ok(wait) => wait,
                Err(e) => {
                    log::debug!("ducking: {e}");
                    AFTER_FAILURE
                }
            };
            if !self.wait(wait) {
                break;
            }
        }
        if let Err(e) = self.set(1.0) {
            log::debug!("ducking: {e}");
        }
    }

    /// Follows Chat for as long as there is something to follow. Returns when
    /// to look again.
    fn lower(&mut self) -> asm_pw::Result<Duration> {
        self.set(1.0)?;
        if self.amount_db().is_none() || !self.tools.chat_is_playing()? {
            return Ok(LOOK);
        }
        let meter = match Meter::start() {
            Ok(m) => m,
            Err(e) => {
                log::warn!("ducking: Chat cannot be measured: pw-record: {e}");
                return Ok(WITHOUT_METER);
            }
        };
        let mut envelope = Envelope::default();
        let (mut looked, mut played) = (Instant::now(), Instant::now());
        while let Some(amount) = self.amount_db() {
            if looked.elapsed() >= LOOK {
                looked = Instant::now();
                if self.tools.chat_is_playing()? {
                    played = looked;
                }
            }
            if played.elapsed() > CHAT_GONE || !self.wait(Duration::ZERO) {
                break;
            }
            let Some(voice) = meter.voice() else { return Ok(AFTER_FAILURE) };
            self.set(factor_of(envelope.step(voice, amount)))?;
        }
        self.set(1.0)?;
        Ok(Duration::ZERO)
    }
}

/// The engine, on a thread of its own.
pub struct Ducking(Mutex<Option<(Sender<()>, JoinHandle<()>)>>);

impl Ducking {
    pub fn start(tools: Arc<Tools>, general: Arc<Settings>) -> Ducking {
        let (tx, stop) = channel();
        let mut engine = Engine { tools, general, factor: 1.0, stop };
        let run = move || {
            crate::task::guarded("ducking", || engine.run());
        };
        let thread = std::thread::Builder::new().name("ducking".into()).spawn(run);
        let thread = thread.inspect_err(|e| log::error!("ducking: no thread for it: {e}")).ok();
        Ducking(Mutex::new(thread.map(|t| (tx, t))))
    }

    /// Ends it, with the volumes as they were.
    pub fn stop(&self) {
        if let Some((tx, thread)) = crate::lock(&self.0).take() {
            drop(tx);
            let _ = thread.join();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn goes_down_at_once_and_up_slowly() {
        let mut e = Envelope::default();
        let near = |a: f64, b: f64| assert!((a - b).abs() < 1e-9, "{a} is not {b}");
        near(e.step(false, 12.0), 0.0);
        near(e.step(true, 12.0), -4.0);
        near(e.step(true, 12.0), -8.0);
        near(e.step(true, 12.0), -12.0);
        near(e.step(true, 12.0), -12.0);
        // Between two words.
        let held: Vec<f64> = (0..11).map(|_| e.step(false, 12.0)).collect();
        assert!(held.iter().all(|db| *db == -12.0), "{held:?}");
        let up: Vec<f64> = (0..20).map(|_| e.step(false, 12.0)).collect();
        assert!(up.windows(2).all(|w| w[0] <= w[1]) && up[2] < -9.0 && up[19] == 0.0, "{up:?}");
        // Less is asked for meanwhile.
        for _ in 0..4 {
            e.step(true, 12.0);
        }
        assert!(e.step(true, 6.0) > -12.0);
    }

    #[test]
    fn levels() {
        assert_eq!(peak_db(&[0; 8]), -120.0);
        assert_eq!(peak_db(&[]), -120.0);
        assert_eq!(peak_db(&[0, 0, 0, 0x80]), 0.0); // -32768
        assert!((peak_db(&[0, 0x40]) + 6.02).abs() < 0.01);
        assert_eq!(factor_of(0.0), 1.0);
        assert!((factor_of(-60.0) - 0.1).abs() < 1e-12);
    }
}
