//! The CoreAudio calls ASM needs: the devices, the system's default output
//! and input, a device's balance and speaker layout, and [`Stream`]s from
//! one device to another.

mod stream;

pub use stream::{Ends, Process, Stream};

use objc2_core_audio::*;
use objc2_core_foundation::{CFRetained, CFString};
use std::ffi::c_void;
use std::io;
use std::ptr::{NonNull, null};

/// A CoreAudio device, as listed for one side.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct AudioDevice {
    pub id: u32,
    pub name: String,
    /// Survives a replug and a reboot.
    pub uid: String,
    /// On the side it was listed for.
    pub channels: usize,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum Side {
    Output,
    Input,
}

impl Side {
    fn scope(self) -> u32 {
        match self {
            Side::Output => kAudioObjectPropertyScopeOutput,
            Side::Input => kAudioObjectPropertyScopeInput,
        }
    }

    fn default_selector(self) -> u32 {
        match self {
            Side::Output => kAudioHardwarePropertyDefaultOutputDevice,
            Side::Input => kAudioHardwarePropertyDefaultInputDevice,
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Side::Output => "output",
            Side::Input => "input",
        }
    }
}

/// How a device is attached, as far as ASM cares.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Transport {
    /// The Mac's own speakers, jack and microphone.
    BuiltIn,
    Virtual,
    Other,
}

/// What the routing and the soft EQ ask of the Mac's audio; tests put a fake
/// here.
pub trait AudioSystem: Send + Sync {
    /// The devices with channels on `side`.
    fn devices(&self, side: Side) -> io::Result<Vec<AudioDevice>>;
    /// The id of the system's default device.
    fn default_device(&self, side: Side) -> io::Result<u32>;
    fn set_default_device(&self, side: Side, id: u32) -> io::Result<()>;
    fn transport(&self, id: u32) -> Transport;
    /// The output's balance, 0 (left only) to 1 (right only); None when the
    /// device has no balance to set.
    fn balance(&self, id: u32) -> io::Result<Option<f64>>;
    fn set_balance(&self, id: u32, value: f64) -> io::Result<()>;
    /// The speakers set for an output in Audio MIDI Setup, as one CoreAudio
    /// channel label per channel.
    fn channel_layout(&self, id: u32) -> io::Result<Vec<u32>>;
    /// Starts to run `process` from one device to another.
    fn open(&self, ends: &Ends, process: Process) -> io::Result<Box<dyn Running>>;
    /// Whether this process may hear inputs: loopbacks count as such.
    fn may_listen(&self) -> Listening;
}

/// A stream; dropping it stops it.
pub trait Running: Send {
    /// Whether sound went through since the last time this was asked.
    fn active(&self) -> bool;
}

/// macOS' answer about the microphone.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Listening {
    Allowed,
    Denied,
    /// The user has not answered yet; opening a stream asks.
    Undecided,
}

/// The real one.
pub struct CoreAudio;

const SYSTEM: u32 = kAudioObjectSystemObject as u32;

fn check(status: i32, what: &str) -> io::Result<()> {
    if status == 0 {
        return Ok(());
    }
    // Most are four characters.
    let code = status.to_be_bytes();
    let code = if code.iter().all(u8::is_ascii_graphic) {
        String::from_utf8_lossy(&code).into_owned()
    } else {
        status.to_string()
    };
    Err(io::Error::other(format!("CoreAudio: {what} ({code})")))
}

fn address(selector: u32, scope: u32) -> AudioObjectPropertyAddress {
    AudioObjectPropertyAddress { mSelector: selector, mScope: scope, mElement: 0 }
}

/// A property as 32-bit words, which all of those read here are made of.
fn read(id: u32, selector: u32, scope: u32) -> io::Result<Vec<u32>> {
    let address = address(selector, scope);
    let mut size = 0u32;
    // SAFETY: the address and size outlive the call.
    let status = unsafe {
        AudioObjectGetPropertyDataSize(id, NonNull::from(&address), 0, null(), NonNull::from(&mut size))
    };
    check(status, "no such property")?;
    let mut words = vec![0u32; (size as usize).div_ceil(4).max(1)];
    // SAFETY: `words` holds the `size` bytes the call may write, and `size`
    // comes back as what it wrote.
    let status = unsafe {
        let data = NonNull::from(&mut words[..]).cast();
        AudioObjectGetPropertyData(id, NonNull::from(&address), 0, null(), NonNull::from(&mut size), data)
    };
    check(status, "cannot read a property")?;
    words.truncate(size as usize / 4);
    Ok(words)
}

fn read_one(id: u32, selector: u32, scope: u32) -> io::Result<u32> {
    read(id, selector, scope)?.first().copied().ok_or_else(|| io::ErrorKind::InvalidData.into())
}

fn write<T: Copy>(id: u32, selector: u32, scope: u32, data: &[T]) -> io::Result<()> {
    let address = address(selector, scope);
    // SAFETY: the size is that of `data`, which is only read.
    let status = unsafe {
        let bytes = NonNull::from(data).cast::<c_void>();
        AudioObjectSetPropertyData(id, NonNull::from(&address), 0, null(), size_of_val(data) as u32, bytes)
    };
    check(status, "cannot set a property")
}

fn read_string(id: u32, selector: u32) -> io::Result<String> {
    let words = read(id, selector, kAudioObjectPropertyScopeGlobal)?;
    let [low, high] = words[..] else { return Err(io::ErrorKind::InvalidData.into()) };
    let address = (u64::from(high) << 32 | u64::from(low)) as usize;
    let Some(string) = NonNull::new(address as *mut CFString) else { return Ok(String::new()) };
    // SAFETY: these properties are CFStrings, which the caller is to release.
    Ok(unsafe { CFRetained::from_raw(string) }.to_string())
}

/// The channels of each stream of a device on one side.
fn streams(id: u32, side: Side) -> io::Result<Vec<usize>> {
    // An AudioBufferList: a count padded to 8 bytes, then 16 bytes for each
    // buffer, its channels first.
    let words = read(id, kAudioDevicePropertyStreamConfiguration, side.scope())?;
    let count = words.first().map_or(0, |n| *n as usize);
    Ok(words.iter().skip(2).step_by(4).take(count).map(|c| *c as usize).collect())
}

/// The device of a UID.
fn by_uid(uid: &str) -> io::Result<AudioDevice> {
    let all = read(SYSTEM, kAudioHardwarePropertyDevices, kAudioObjectPropertyScopeGlobal)?;
    let found = all.into_iter().find(|id| read_string(*id, kAudioDevicePropertyDeviceUID).is_ok_and(|u| u == uid));
    let id = found.ok_or_else(|| io::Error::new(io::ErrorKind::NotFound, format!("no audio device {uid}")))?;
    Ok(AudioDevice { id, name: read_string(id, kAudioObjectPropertyName)?, uid: uid.into(), channels: 0 })
}

impl AudioSystem for CoreAudio {
    fn devices(&self, side: Side) -> io::Result<Vec<AudioDevice>> {
        let ids = read(SYSTEM, kAudioHardwarePropertyDevices, kAudioObjectPropertyScopeGlobal)?;
        // One that goes away meanwhile is left out.
        let device = |id| {
            let channels = streams(id, side).ok()?.iter().sum();
            let name = read_string(id, kAudioObjectPropertyName).ok()?;
            let uid = read_string(id, kAudioDevicePropertyDeviceUID).ok()?;
            (channels > 0 && !uid.starts_with(stream::UID_PREFIX)).then_some(AudioDevice { id, name, uid, channels })
        };
        Ok(ids.into_iter().filter_map(device).collect())
    }

    fn default_device(&self, side: Side) -> io::Result<u32> {
        read_one(SYSTEM, side.default_selector(), kAudioObjectPropertyScopeGlobal)
    }

    fn set_default_device(&self, side: Side, id: u32) -> io::Result<()> {
        write(SYSTEM, side.default_selector(), kAudioObjectPropertyScopeGlobal, &[id])
    }

    fn transport(&self, id: u32) -> Transport {
        match read_one(id, kAudioDevicePropertyTransportType, kAudioObjectPropertyScopeGlobal) {
            Ok(t) if t == kAudioDeviceTransportTypeBuiltIn => Transport::BuiltIn,
            Ok(t) if t == kAudioDeviceTransportTypeVirtual => Transport::Virtual,
            _ => Transport::Other,
        }
    }

    fn balance(&self, id: u32) -> io::Result<Option<f64>> {
        let at = NonNull::from(&BALANCE);
        let (mut settable, mut value, mut size) = (0u8, 0f32, 4u32);
        // SAFETY: every pointer is to a local of the type the call documents,
        // and `size` is that of `value`.
        unsafe {
            if AudioHardwareServiceHasProperty(id, at) == 0
                || AudioHardwareServiceIsPropertySettable(id, at, &mut settable) != 0
                || settable == 0
            {
                return Ok(None);
            }
            let status =
                AudioHardwareServiceGetPropertyData(id, at, 0, null(), &mut size, (&raw mut value).cast());
            check(status, "cannot read the balance")?;
        }
        Ok(Some(value.into()))
    }

    fn set_balance(&self, id: u32, value: f64) -> io::Result<()> {
        let value = value.clamp(0.0, 1.0) as f32;
        // SAFETY: as above; `value` is only read.
        let status = unsafe {
            AudioHardwareServiceSetPropertyData(id, NonNull::from(&BALANCE), 0, null(), 4, (&raw const value).cast())
        };
        check(status, "cannot set the balance")
    }

    fn channel_layout(&self, id: u32) -> io::Result<Vec<u32>> {
        let layout = read(id, kAudioDevicePropertyPreferredChannelLayout, kAudioObjectPropertyScopeOutput)?;
        labels(&layout, expand_layout)
    }

    fn open(&self, ends: &Ends, process: Process) -> io::Result<Box<dyn Running>> {
        Ok(Box::new(Stream::open(ends, process)?))
    }

    fn may_listen(&self) -> Listening {
        crate::privacy::may_listen()
    }
}

/// The virtual balance: the Balance slider of the Sound settings, on devices
/// whose channels have a volume of their own.
const BALANCE: AudioObjectPropertyAddress =
    AudioObjectPropertyAddress { mSelector: 0x766d_626c, mScope: kAudioObjectPropertyScopeOutput, mElement: 0 };

// Not in the bindings: AudioToolbox keeps them for the virtual properties.
#[link(name = "AudioToolbox", kind = "framework")]
unsafe extern "C-unwind" {
    fn AudioHardwareServiceHasProperty(id: u32, address: NonNull<AudioObjectPropertyAddress>) -> u8;
    fn AudioHardwareServiceIsPropertySettable(
        id: u32, address: NonNull<AudioObjectPropertyAddress>, settable: *mut u8,
    ) -> i32;
    fn AudioHardwareServiceGetPropertyData(
        id: u32, address: NonNull<AudioObjectPropertyAddress>, qualifier_size: u32, qualifier: *const c_void,
        size: *mut u32, data: *mut c_void,
    ) -> i32;
    fn AudioHardwareServiceSetPropertyData(
        id: u32, address: NonNull<AudioObjectPropertyAddress>, qualifier_size: u32, qualifier: *const c_void,
        size: u32, data: *const c_void,
    ) -> i32;
    fn AudioFormatGetPropertyInfo(id: u32, specifier_size: u32, specifier: *const c_void, size: *mut u32) -> i32;
    fn AudioFormatGetProperty(
        id: u32, specifier_size: u32, specifier: *const c_void, size: *mut u32, data: *mut c_void,
    ) -> i32;
}

/// A layout given as a tag or a bitmap, spelled out channel by channel.
fn expand_layout(property: u32, specifier: u32) -> io::Result<Vec<u32>> {
    let (mut size, specifier) = (0u32, (&raw const specifier).cast());
    // SAFETY: the specifier is 4 bytes, and `words` holds the size asked for.
    unsafe {
        check(AudioFormatGetPropertyInfo(property, 4, specifier, &mut size), "unknown speaker layout")?;
        let mut words = vec![0u32; (size as usize).div_ceil(4)];
        check(AudioFormatGetProperty(property, 4, specifier, &mut size, words.as_mut_ptr().cast()), "bad layout")?;
        Ok(words)
    }
}

/// The label of each channel of an AudioChannelLayout: a tag, a bitmap and a
/// count, then five words per channel, the label first. When it is given as
/// a tag or a bitmap, `expand` spells it out.
fn labels(layout: &[u32], expand: impl Fn(u32, u32) -> io::Result<Vec<u32>>) -> io::Result<Vec<u32>> {
    const FOR_TAG: u32 = 0x636d_706c;
    const FOR_BITMAP: u32 = 0x636d_7062;
    let expanded = match layout {
        [0, _, _, ..] | [] | [_] | [_, _] => None,
        [0x10000, bitmap, ..] => Some(expand(FOR_BITMAP, *bitmap)?),
        [tag, ..] => Some(expand(FOR_TAG, *tag)?),
    };
    let layout = expanded.as_deref().unwrap_or(layout);
    let count = layout.get(2).map_or(0, |n| *n as usize);
    Ok(layout.iter().skip(3).step_by(5).take(count).copied().collect())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn lists_this_mac() {
        for side in [Side::Output, Side::Input] {
            for d in CoreAudio.devices(side).unwrap() {
                assert!(d.channels > 0 && !d.uid.is_empty(), "{d:?}");
                assert_eq!(by_uid(&d.uid).unwrap().id, d.id);
                CoreAudio.transport(d.id);
                CoreAudio.balance(d.id).unwrap();
            }
        }
        assert!(by_uid("no such device").is_err());
        assert!(read(u32::MAX, kAudioObjectPropertyName, kAudioObjectPropertyScopeGlobal).is_err());
    }

    #[test]
    fn layouts() {
        let none = |_, _| -> io::Result<Vec<u32>> { panic!("spelled out already") };
        let described = [0, 0, 2, 1, 0, 0, 0, 0, 2, 0, 0, 0, 0];
        assert_eq!(labels(&described, none).unwrap(), [1, 2]);
        assert_eq!(labels(&described[..8], none).unwrap(), [1], "cut short");
        assert!(labels(&[], none).unwrap().is_empty());
        // 5.1 as a tag (kAudioChannelLayoutTag_MPEG_5_1_A), stereo as a bitmap.
        assert_eq!(labels(&[121 << 16 | 6, 0, 0], expand_layout).unwrap(), [1, 2, 3, 4, 5, 6]);
        assert_eq!(labels(&[0x10000, 3, 0], expand_layout).unwrap(), [1, 2]);
    }

    #[test]
    fn errors_name_their_code() {
        let text = |code: u32| check(code as i32, "x").unwrap_err().to_string();
        assert_eq!(text(0x7768_6f3f), "CoreAudio: x (who?)");
        assert_eq!(text(-50i32 as u32), "CoreAudio: x (-50)");
    }
}
