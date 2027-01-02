//! Sleep and wake, and resetting a headset that hangs.

use crate::Daemon;
use asm_base::{Clock, RealClock, Value, dict};
use asm_core::task::spawn;
use asm_device::Engine;
use asm_hidraw::Holder;
use std::sync::Arc;
use std::sync::PoisonError;
use std::time::Instant;
use zbus::MatchRule;
use zbus::blocking::{Connection, MessageIterator};
use zbus::message::Type;

impl Daemon {
    /// The computer is about to sleep: lets go of the headset, and keeps the
    /// channels (#238).
    pub fn prepare_for_sleep(&self) {
        let engine = {
            let mut st = self.state();
            st.sleeping = true;
            (st.reset_after_resume, st.wedged_reset_spent) = (false, false);
            // Without a headset there is none to come back.
            st.keep_audio = st.engine.is_some();
            st.engine.clone()
        };
        log::info!("Releasing the headset before the system sleeps");
        if let Some(e) = engine {
            self.audio.stop_screen();
            e.close();
        }
    }

    pub fn resume_from_sleep(self: &Arc<Self>) {
        log::info!("The system woke up: attaching the headset again");
        let setups = {
            let mut st = self.state();
            st.sleeping = false;
            self.changed.notify_all();
            st.setups
        };
        let this = self.clone();
        spawn("routing after wake", move || {
            for delay in this.pace.wake_checks {
                std::thread::sleep(delay);
                this.audio.reconcile_routing();
            }
        });
        let this = self.clone();
        spawn("headset after wake", move || {
            let waited = this.changed.wait_timeout_while(this.state(), this.pace.resume_configure, |s| {
                s.setups == setups && !s.stop
            });
            let st = waited.unwrap_or_else(PoisonError::into_inner).0;
            let engine = st.engine.clone().filter(|_| !st.stop);
            drop(st);
            if let Some(e) = engine {
                this.reset_if_dead(&e);
            }
        });
    }

    /// Some headsets do not answer after a sleep until they are reset.
    fn reset_if_dead(&self, e: &Engine) {
        let started = Instant::now();
        let timeout = self.pace.resume_probe.as_secs_f64();
        let answers = e.probe_status(timeout);
        if answers {
            log::info!("The headset answers ({:.2}s after the wake check)", started.elapsed().as_secs_f64());
        } else {
            log::warn!("No status reply within {timeout:.1}s of the wake — the headset is not answering");
        }
        if answers && !e.profile.reset_on_resume {
            return;
        }
        {
            let mut st = self.state();
            if st.reset_after_resume {
                return;
            }
            if let Some(ago) = st.last_reset.map(|t| t.elapsed()).filter(|t| *t < self.pace.reset_min_interval) {
                return log::info!("Not resetting the headset: that was done {:.0}s ago", ago.as_secs_f64());
            }
            st.reset_after_resume = true;
            st.last_reset = Some(Instant::now());
        }
        self.reset(e, if e.profile.reset_on_resume { "reset_on_resume" } else { "status probe timeout" });
    }

    /// Whether a headset that hangs is reset now, which this books.
    pub(crate) fn claim_reset(&self, reason: &str, holders: &[Holder]) -> bool {
        let mut st = self.state();
        if st.sleeping || st.stop {
            return false;
        }
        if st.wedged_reset_spent {
            log::warn!(
                "{reason}: a USB reset already failed to clear this — not resetting again; replug the device or \
                 power-cycle it"
            );
            return false;
        }
        if let Some(ago) = st.last_reset.map(|t| t.elapsed()).filter(|t| *t < self.pace.reset_min_interval) {
            log::info!("{reason}: not resetting the headset, that was done {:.0}s ago", ago.as_secs_f64());
            return false;
        }
        if !holders.is_empty() {
            let names: Vec<String> = holders.iter().map(|h| format!("{} (pid {})", h.name, h.pid)).collect();
            log::warn!(
                "{reason}: not resetting — another program has the headset open: {}. Close it (it is competing \
                 with ASM for the device), then replug the headset or restart ASM.",
                names.join(", ")
            );
            return false;
        }
        st.wedged_reset_spent = true;
        st.last_reset = Some(Instant::now());
        true
    }

    /// Resets a headset that hangs, on a thread.
    pub(crate) fn recover_wedged(self: &Arc<Self>, e: &Arc<Engine>, reason: &'static str) {
        let (this, e) = (self.clone(), e.clone());
        spawn("headset reset", move || {
            let current = this.engine().is_some_and(|now| Arc::ptr_eq(&now, &e));
            if current && this.claim_reset(reason, &this.headsets.holders(&e.usb_path)) {
                this.reset(&e, reason);
            }
        });
    }

    /// After this the headset is attached anew.
    fn reset(&self, e: &Engine, reason: &str) {
        log::info!(
            "Resetting {:04x}:{:04x} at /sys/bus/usb/devices/{} ({reason})",
            e.profile.vendor_id, e.product_id, e.usb_path
        );
        self.audio.stop_screen();
        // Before the reset: the headset may be seen to go during it.
        self.state().keep_audio = true;
        let result = self.headsets.reset(&e.usb_path);
        self.record_reset(reason, result.is_ok());
        match result {
            Ok(()) => {
                std::thread::sleep(self.pace.reset_settle);
                e.close();
            }
            Err(why) => {
                self.state().keep_audio = false;
                log::warn!("The USB reset failed: {why}");
            }
        }
    }

    fn record_reset(&self, reason: &str, success: bool) {
        let old = std::fs::read_to_string(&self.reset_log).ok().and_then(|t| Value::loads(&t).ok());
        let attempts = old.unwrap_or_default().get("attempts").as_i64().unwrap_or(0);
        let new = Value::from(dict! {
            "attempts" => attempts.saturating_add(1),
            "last_attempt_epoch" => RealClock.wall(),
            "last_reason" => reason,
            "last_success" => success,
        });
        if let Err(e) = asm_general::atomic_write(&self.reset_log, new.dumps().as_bytes()) {
            log::debug!("{}: {e}", self.reset_log.display());
        }
    }

    /// Follows logind's word on sleep and wake, for good.
    pub fn watch_sleep(self: &Arc<Self>) {
        let signals = || -> zbus::Result<MessageIterator> {
            let rule = MatchRule::builder()
                .msg_type(Type::Signal)
                .interface("org.freedesktop.login1.Manager")?
                .member("PrepareForSleep")?
                .path("/org/freedesktop/login1")?
                .build();
            MessageIterator::for_match_rule(rule, &Connection::system()?, None)
        };
        let signals = match signals() {
            Ok(s) => s,
            Err(e) => return log::error!("Suspend is not watched: {e}"),
        };
        for m in signals.map_while(Result::ok) {
            match m.body().deserialize::<bool>() {
                Ok(true) => self.prepare_for_sleep(),
                Ok(false) => self.resume_from_sleep(),
                Err(e) => log::debug!("PrepareForSleep: {e}"),
            }
        }
        log::warn!("lost the system bus — suspend is no longer watched");
    }
}
