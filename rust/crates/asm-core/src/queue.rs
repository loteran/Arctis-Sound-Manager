//! One worker for the actions that talk to the audio server and may hang.

use crate::task;
use asm_watchdog::ActionTimeout;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::mpsc::{self, RecvTimeoutError};
use std::time::Duration;

struct Job {
    run: Box<dyn FnOnce() + Send>,
    cancelled: Arc<AtomicBool>,
    done: mpsc::Sender<()>,
}

pub struct AudioQueue {
    jobs: mpsc::Sender<Job>,
    timeouts: AtomicU64,
}

impl Default for AudioQueue {
    fn default() -> Self {
        let (jobs, todo) = mpsc::channel::<Job>();
        task::spawn("audio actions", move || {
            for job in todo {
                if !job.cancelled.load(Ordering::Acquire) {
                    task::guarded("audio action", job.run);
                    let _ = job.done.send(());
                }
            }
        });
        AudioQueue { jobs, timeouts: AtomicU64::new(0) }
    }
}

impl AudioQueue {
    /// Runs `f` after the actions before it and waits for it. One that has
    /// not begun by then is dropped.
    pub fn run(&self, f: Box<dyn FnOnce() + Send>, timeout_s: f64) -> Result<(), ActionTimeout> {
        let (done, finished) = mpsc::channel();
        let cancelled = Arc::new(AtomicBool::new(false));
        let _ = self.jobs.send(Job { run: f, cancelled: cancelled.clone(), done });
        match finished.recv_timeout(Duration::from_secs_f64(timeout_s)) {
            Err(RecvTimeoutError::Timeout) => {
                cancelled.store(true, Ordering::Release);
                self.timeouts.fetch_add(1, Ordering::Relaxed);
                log::warn!("audio action did not finish within {timeout_s:.1}s");
                Err(ActionTimeout)
            }
            _ => Ok(()),
        }
    }

    /// How many actions timed out so far.
    pub fn timeouts(&self) -> u64 {
        self.timeouts.load(Ordering::Relaxed)
    }
}
