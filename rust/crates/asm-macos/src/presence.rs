//! Whether somebody is at the Mac.

use objc2_core_foundation::{CFBoolean, CFDictionary, CFRetained, CFString, CFType};
use objc2_core_graphics::{CGDisplayIsAsleep, CGEventSource, CGEventSourceStateID, CGEventType, CGMainDisplayID};
use std::ptr::NonNull;

/// GNOME's default as well.
const IDLE_S: f64 = 300.0;

#[link(name = "CoreGraphics", kind = "framework")]
unsafe extern "C" {
    fn CGSessionCopyCurrentDictionary() -> Option<NonNull<CFDictionary>>;
}

fn locked() -> bool {
    // SAFETY: takes nothing, and gives a reference that is ours or none.
    let Some(session) = (unsafe { CGSessionCopyCurrentDictionary().map(|d| CFRetained::from_raw(d)) }) else {
        return false;
    };
    // SAFETY: its keys are strings.
    let session = unsafe { CFRetained::cast_unchecked::<CFDictionary<CFString, CFType>>(session) };
    let locked = session.get(&CFString::from_static_str("CGSSessionScreenIsLocked"));
    locked.and_then(|v| v.downcast::<CFBoolean>().ok()).is_some_and(|b| b.as_bool())
}

/// True when the session is locked, the display is off, or nobody has touched
/// the Mac for a while.
pub fn user_away() -> bool {
    // kCGAnyInputEventType.
    let idle = || CGEventSource::seconds_since_last_event_type(CGEventSourceStateID::HIDSystemState, CGEventType(u32::MAX));
    locked() || CGDisplayIsAsleep(CGMainDisplayID()) || idle() >= IDLE_S
}

#[cfg(test)]
mod tests {
    #[test]
    fn answers() {
        super::user_away();
    }
}
