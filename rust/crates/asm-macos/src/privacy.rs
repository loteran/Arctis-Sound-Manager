//! Whether macOS lets this process hear audio inputs.

use crate::coreaudio::Listening;
use objc2::runtime::AnyClass;
use objc2::msg_send;
use objc2_foundation::NSString;

#[link(name = "AVFoundation", kind = "framework")]
unsafe extern "C" {}

pub fn may_listen() -> Listening {
    let Some(device) = AnyClass::get(c"AVCaptureDevice") else { return Listening::Allowed };
    let audio = NSString::from_str("soun");
    // SAFETY: a class method that takes a media type, "soun" being the audio
    // one, and returns an NSInteger.
    let status: isize = unsafe { msg_send![device, authorizationStatusForMediaType: &*audio] };
    match status {
        3 => Listening::Allowed,
        0 => Listening::Undecided,
        _ => Listening::Denied,
    }
}
