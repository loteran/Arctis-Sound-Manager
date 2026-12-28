//! Sound from one device to another, through a function of ours.
//!
//! The two have clocks of their own, so they are joined in a private
//! aggregate device: CoreAudio then runs both from the headset's clock,
//! resampling the other for the drift, and hands us both in one callback.

use super::{Running, Side, by_uid, check, read, read_one, streams, write};
use crate::dsp::{BLOCK, Block, SAMPLE_RATE, SILENCE};
use objc2_core_audio::*;
use objc2_core_audio_types::{AudioBuffer, AudioBufferList, AudioTimeStamp};
use objc2_core_foundation::{CFArray, CFDictionary, CFNumber, CFRetained, CFString, CFType};
use std::ffi::{CStr, c_void};
use std::io;
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::ptr::NonNull;
use std::sync::atomic::{AtomicU32, AtomicU64, Ordering};
use std::sync::{Mutex, PoisonError};
use std::time::{Duration, Instant};

/// Of the devices made here, which nobody is to be offered.
pub(super) const UID_PREFIX: &str = "com.github.arctis-sound-manager.";

/// Reads the source's channels, which it may change, and writes the target's.
pub type Process = Box<dyn FnMut(&mut [Block], &mut [Block]) + Send>;

/// What to join: device UIDs, and how many of their first channels.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Ends {
    pub source: String,
    pub source_channels: usize,
    pub target: String,
    pub target_channels: usize,
    /// Which of the two is the real device: its clock leads.
    pub clock: Side,
}

/// Which channels of the aggregate's buffers are an end's.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct Span {
    /// The end's first stream.
    stream: usize,
    channels: usize,
}

/// What the callback owns.
struct Io {
    source: Span,
    target: Span,
    feed: Feed,
    blocks: AtomicU64,
}

/// The last look at a stream.
struct Seen {
    at: Instant,
    blocks: u64,
    active: bool,
}

/// How long a stream gets to show that it runs.
const LOOK_EVERY: Duration = Duration::from_secs(1);

/// A running stream; dropping it stops it and removes the aggregate.
pub struct Stream {
    aggregate: Aggregate,
    proc: AudioDeviceIOProcID,
    io: NonNull<Io>,
    seen: Mutex<Seen>,
}

// SAFETY: `io` is only shared with the audio thread, which alone touches all
// of it but the atomic counter; the ids are plain handles.
unsafe impl Send for Stream {}

/// A private aggregate device, removed when dropped.
struct Aggregate(u32);

impl Drop for Aggregate {
    fn drop(&mut self) {
        // SAFETY: the device is ours, and nothing runs on it any more.
        let status = unsafe { AudioHardwareDestroyAggregateDevice(self.0) };
        if let Err(e) = check(status, "cannot remove an aggregate device") {
            log::warn!("{e}");
        }
    }
}

fn key(k: &'static CStr) -> CFRetained<CFString> {
    CFString::from_static_str(k.to_str().unwrap_or_default())
}

fn dictionary(entries: &[(&'static CStr, &CFType)]) -> CFRetained<CFDictionary<CFString, CFType>> {
    let keys: Vec<_> = entries.iter().map(|(k, _)| key(k)).collect();
    let keys: Vec<&CFString> = keys.iter().map(|k| &**k).collect();
    let values: Vec<&CFType> = entries.iter().map(|(_, v)| *v).collect();
    CFDictionary::from_slices(&keys, &values)
}

impl Aggregate {
    /// Joins the `leading` device and the `other`, in this order.
    fn new(leading: &str, other: &str) -> io::Result<Aggregate> {
        static NEXT: AtomicU32 = AtomicU32::new(0);
        let uid = format!("{UID_PREFIX}{}.{}", std::process::id(), NEXT.fetch_add(1, Ordering::Relaxed));
        let (uid, name) = (CFString::from_str(&uid), CFString::from_static_str("Arctis Sound Manager"));
        let (yes, no) = (CFNumber::new_i32(1), CFNumber::new_i32(0));
        let (lead, other) = (CFString::from_str(leading), CFString::from_str(other));
        let part = |uid: &CFString, drift: &CFNumber| {
            dictionary(&[(kAudioSubDeviceUIDKey, uid), (kAudioSubDeviceDriftCompensationKey, drift)])
        };
        let (first, second) = (part(&lead, &no), part(&other, &yes));
        let parts = CFArray::from_objects(&[&*first, &*second]);
        let description = dictionary(&[
            (kAudioAggregateDeviceUIDKey, &uid),
            (kAudioAggregateDeviceNameKey, &name),
            (kAudioAggregateDeviceSubDeviceListKey, parts.as_ref()),
            (kAudioAggregateDeviceMainSubDeviceKey, &lead),
            (kAudioAggregateDeviceIsPrivateKey, &yes),
            (kAudioAggregateDeviceIsStackedKey, &no),
        ]);
        let mut id = 0;
        // SAFETY: the description has the documented keys and types, and `id`
        // outlives the call.
        let status =
            unsafe { AudioHardwareCreateAggregateDevice(description.as_opaque(), NonNull::from(&mut id)) };
        check(status, "cannot join the two devices")?;
        Ok(Aggregate(id))
    }
}

/// Runs `done` until it is satisfied: aggregates settle a while after calls.
fn wait_for(what: &str, mut done: impl FnMut() -> bool) -> io::Result<()> {
    for _ in 0..100 {
        if done() {
            return Ok(());
        }
        std::thread::sleep(Duration::from_millis(20));
    }
    Err(io::Error::new(io::ErrorKind::TimedOut, format!("{what} in two seconds")))
}

impl Stream {
    pub fn open(ends: &Ends, process: Process) -> io::Result<Stream> {
        let (leading, other) = match ends.clock {
            Side::Output => (&ends.target, &ends.source),
            Side::Input => (&ends.source, &ends.target),
        };
        let ids = (by_uid(leading)?.id, by_uid(other)?.id);
        // The leading device's streams come first on both sides.
        let before = |side| if side == ends.clock { Ok(0) } else { streams(ids.0, side).map(|s| s.len()) };
        let source = Span { stream: before(Side::Input)?, channels: ends.source_channels };
        let target = Span { stream: before(Side::Output)?, channels: ends.target_channels };

        let aggregate = Aggregate::new(leading, other)?;
        let id = aggregate.0;
        let ready = |side, span: Span| {
            streams(id, side).is_ok_and(|s| s.iter().skip(span.stream).sum::<usize>() >= span.channels)
        };
        wait_for("the joined device did not appear", || ready(Side::Input, source) && ready(Side::Output, target))?;
        let global = kAudioObjectPropertyScopeGlobal;
        write(id, kAudioDevicePropertyNominalSampleRate, global, &[SAMPLE_RATE])?;
        wait_for("the devices do not run at 48 kHz", || {
            read(id, kAudioDevicePropertyNominalSampleRate, global)
                .is_ok_and(|w| w == [0, (SAMPLE_RATE.to_bits() >> 32) as u32])
        })?;
        if let Err(e) = write(id, kAudioDevicePropertyBufferFrameSize, global, &[BLOCK as u32]) {
            log::debug!("another block size: {e}"); // the feed evens it out
        }

        let feed = Feed::new(source.channels, target.channels, process);
        let io = NonNull::from(Box::leak(Box::new(Io { source, target, feed, blocks: AtomicU64::new(0) })));
        let mut stream = Stream { aggregate, proc: None, io, seen: Mutex::new(Seen { at: Instant::now(), blocks: 0, active: true }) };
        // SAFETY: `io` lives until the callback is gone, see Drop.
        let status = unsafe {
            AudioDeviceCreateIOProcID(id, Some(callback), io.as_ptr().cast(), NonNull::from(&mut stream.proc))
        };
        check(status, "cannot add a callback")?;
        // Only the streams in use: opening a Bluetooth headset's microphone
        // would drop its sound to telephone quality.
        for (side, span) in [(Side::Input, source), (Side::Output, target)] {
            if let Err(e) = stream.use_only(side, span) {
                log::debug!("every {} stream stays open: {e}", side.as_str());
            }
        }
        // SAFETY: the callback was just made for this device.
        check(unsafe { AudioDeviceStart(id, stream.proc) }, "cannot start")?;
        Ok(stream)
    }

    fn use_only(&self, side: Side, span: Span) -> io::Result<()> {
        let streams = streams(self.aggregate.0, side)?;
        let used = used(&streams, span);
        // An AudioHardwareIOProcStreamUsage: the callback, a count, and a
        // word per stream.
        let proc = self.proc.map_or(0, |f| f as usize as u64);
        let mut words = vec![proc as u32, (proc >> 32) as u32, streams.len() as u32];
        words.extend(used.iter().map(|u| u32::from(*u)));
        write(self.aggregate.0, kAudioDevicePropertyIOProcStreamUsage, side.scope(), &words)
    }
}

/// Which streams have channels of the span.
fn used(streams: &[usize], span: Span) -> Vec<bool> {
    let mut left = span.channels;
    let one = |(i, channels): (usize, &usize)| {
        let used = i >= span.stream && left > 0;
        if used {
            left = left.saturating_sub(*channels);
        }
        used
    };
    streams.iter().enumerate().map(one).collect()
}

impl Running for Stream {
    fn active(&self) -> bool {
        let mut seen = self.seen.lock().unwrap_or_else(PoisonError::into_inner);
        if seen.at.elapsed() < LOOK_EVERY {
            return seen.active;
        }
        // SAFETY: only the atomic is touched, for which a shared look is fine.
        let blocks = unsafe { &(*self.io.as_ptr()).blocks }.load(Ordering::Relaxed);
        let alive = read_one(self.aggregate.0, kAudioDevicePropertyDeviceIsAlive, kAudioObjectPropertyScopeGlobal);
        let active = blocks != seen.blocks && alive.is_ok_and(|a| a != 0);
        *seen = Seen { at: Instant::now(), blocks, active };
        active
    }
}

impl Drop for Stream {
    fn drop(&mut self) {
        // SAFETY: stopping and removing the callback waits for one that is
        // running, after which `io` is ours alone. It came from a Box.
        unsafe {
            if self.proc.is_some() {
                AudioDeviceStop(self.aggregate.0, self.proc);
                AudioDeviceDestroyIOProcID(self.aggregate.0, self.proc);
            }
            drop(Box::from_raw(self.io.as_ptr()));
        }
    }
}

/// The buffers of a list, one per stream.
///
/// # Safety
/// `list` must be valid, with as many buffers as it says.
unsafe fn buffers<'a>(list: NonNull<AudioBufferList>) -> &'a [AudioBuffer] {
    // SAFETY: the buffers follow the count, as the caller vouches. The
    // pointer is offset from the list's, not from its one-element array.
    unsafe {
        let first = (&raw const (*list.as_ptr()).mBuffers).cast::<AudioBuffer>();
        std::slice::from_raw_parts(first, (*list.as_ptr()).mNumberBuffers as usize)
    }
}

/// The span's channels in the buffers: the samples of one buffer, how many
/// channels are interleaved there, and which one it is.
fn channels(buffers: &[AudioBuffer], span: Span) -> impl Iterator<Item = (*mut f32, usize, usize, usize)> {
    let of = |b: &AudioBuffer| {
        let n = (b.mNumberChannels as usize).max(1);
        let (data, frames) = (b.mData.cast::<f32>(), b.mDataByteSize as usize / 4 / n);
        (0..n).map(move |c| (data, frames, n, c))
    };
    buffers.iter().skip(span.stream).flat_map(of).take(span.channels)
}

unsafe extern "C-unwind" fn callback(
    _device: u32, _now: NonNull<AudioTimeStamp>, input: NonNull<AudioBufferList>, _input_time: NonNull<AudioTimeStamp>,
    output: NonNull<AudioBufferList>, _output_time: NonNull<AudioTimeStamp>, client: *mut c_void,
) -> i32 {
    // SAFETY: CoreAudio hands us lists valid for the call, and `client` is
    // the Io made for this callback, which nothing else uses meanwhile. The
    // samples are 32-bit floats, as those of every device's virtual format.
    unsafe {
        let io = client.cast::<Io>();
        let (source, target) = ((*io).source, (*io).target);
        let (input, output) = (buffers(input), buffers(output));
        for b in output.iter().filter(|b| !b.mData.is_null()) {
            b.mData.cast::<u8>().write_bytes(0, b.mDataByteSize as usize);
        }
        let ends = channels(input, source).chain(channels(output, target));
        let frames = ends.map(|(data, frames, ..)| if data.is_null() { 0 } else { frames }).min().unwrap_or(0);
        let read = |c: usize, start: usize, to: &mut [f32]| {
            let Some((data, _, n, at)) = channels(input, source).nth(c) else { return };
            for (i, s) in to.iter_mut().enumerate() {
                *s = *data.add((start + i) * n + at);
            }
        };
        let write = |c: usize, start: usize, from: &[f32]| {
            let Some((data, _, n, at)) = channels(output, target).nth(c) else { return };
            for (i, s) in from.iter().enumerate() {
                *data.add((start + i) * n + at) = *s;
            }
        };
        // A panic must not unwind into CoreAudio: silence instead.
        let feed = &mut (*io).feed;
        let _ = catch_unwind(AssertUnwindSafe(|| feed.run(frames, read, write)));
        (*io).blocks.fetch_add(1, Ordering::Relaxed);
    }
    0
}

/// Cuts what comes into blocks, whatever its size.
struct Feed {
    process: Process,
    input: Vec<Block>,
    output: Vec<Block>,
    /// Frames taken into the block that is filling, whose place in `output`
    /// still has the last one's.
    fill: usize,
}

impl Feed {
    fn new(inputs: usize, outputs: usize, process: Process) -> Self {
        Feed { process, input: vec![SILENCE; inputs], output: vec![SILENCE; outputs], fill: 0 }
    }

    /// `read` and `write` take a channel, its first frame and the samples.
    fn run(
        &mut self, frames: usize, read: impl Fn(usize, usize, &mut [f32]), mut write: impl FnMut(usize, usize, &[f32]),
    ) {
        // Whole blocks go straight through; others come out one block late.
        let whole = self.fill == 0 && frames.is_multiple_of(BLOCK);
        let mut at = 0;
        while at < frames {
            let n = (BLOCK - self.fill).min(frames - at);
            for (c, channel) in self.input.iter_mut().enumerate() {
                read(c, at, &mut channel[self.fill..self.fill + n]);
            }
            if whole {
                (self.process)(&mut self.input, &mut self.output);
            }
            for (c, channel) in self.output.iter().enumerate() {
                write(c, at, &channel[self.fill..self.fill + n]);
            }
            at += n;
            self.fill = (self.fill + n) % BLOCK;
            if !whole && self.fill == 0 {
                (self.process)(&mut self.input, &mut self.output);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// One channel swapped with the other, in pieces of `sizes` frames.
    fn fed(sizes: &[usize]) -> [Vec<f32>; 2] {
        let process: Process = Box::new(|x, y| (y[0], y[1]) = (x[1], x[0]));
        let mut feed = Feed::new(2, 2, process);
        let total = sizes.iter().sum();
        let mut out = [vec![0.0; total], vec![0.0; total]];
        let mut start = 0;
        for n in sizes {
            let read = |c, at: usize, to: &mut [f32]| {
                for (i, s) in to.iter_mut().enumerate() {
                    *s = (start + at + i) as f32 + if c == 0 { 0.5 } else { 0.0 };
                }
            };
            feed.run(*n, read, |c, at, from| out[c][start + at..][..from.len()].copy_from_slice(from));
            start += n;
        }
        out
    }

    #[test]
    fn whole_blocks_have_no_latency() {
        let out = fed(&[BLOCK, 2 * BLOCK]);
        assert!((0..3 * BLOCK).all(|i| out[0][i] == i as f32 && out[1][i] == i as f32 + 0.5));
    }

    #[test]
    fn other_sizes_come_a_block_late() {
        for sizes in [vec![100; 20], vec![480; 5], vec![1000, 3, 700]] {
            let out = fed(&sizes);
            assert!(out[0][..BLOCK].iter().all(|s| *s == 0.0));
            assert!(out[0][BLOCK..].iter().enumerate().all(|(i, s)| *s == i as f32), "{sizes:?}");
        }
    }

    #[test]
    fn only_the_streams_needed() {
        assert_eq!(used(&[1, 2, 2], Span { stream: 1, channels: 2 }), [false, true, false]);
        assert_eq!(used(&[1, 1, 1], Span { stream: 0, channels: 2 }), [true, true, false]);
        assert_eq!(used(&[16], Span { stream: 0, channels: 8 }), [true]);
    }

    #[test]
    fn finds_channels_across_buffers() {
        let mut data = [0f32; 12];
        let at = data.as_mut_ptr();
        let buffer = |channels: u32, offset| AudioBuffer {
            mNumberChannels: channels,
            mDataByteSize: channels * 2 * 4,
            // SAFETY: within `data`, and only compared.
            mData: unsafe { at.add(offset) }.cast(),
        };
        let list = [buffer(1, 0), buffer(2, 2), buffer(3, 6)];
        let found: Vec<_> = channels(&list, Span { stream: 1, channels: 3 })
            .map(|(p, frames, n, c)| ((p as usize - at as usize) / 4, frames, n, c))
            .collect();
        assert_eq!(found, [(2, 2, 2, 0), (2, 2, 2, 1), (6, 2, 3, 0)]);
    }

    /// Joins this Mac's outputs without running them: nothing to hear or allow.
    #[test]
    fn joins_the_devices_there_are() {
        use super::super::{AudioSystem, CoreAudio};
        let all = CoreAudio.devices(Side::Output).unwrap();
        let [a, b, ..] = &all[..] else { return };
        let joined = Aggregate::new(&a.uid, &b.uid).unwrap();
        let id = joined.0;
        let both = a.channels + b.channels;
        wait_for("not both", || streams(id, Side::Output).is_ok_and(|s| s.iter().sum::<usize>() == both)).unwrap();
        assert!(CoreAudio.devices(Side::Output).unwrap().iter().all(|d| d.id != id), "not offered");
        drop(joined);
        wait_for("still there", || streams(id, Side::Output).is_err()).unwrap();
    }

    /// Joins this Mac's own output and one of its loopbacks, silently.
    /// Needs a virtual device: `cargo test -p asm-macos -- --ignored joins`.
    #[test]
    #[ignore = "needs a virtual audio device"]
    fn joins_two_devices() {
        use super::super::{AudioSystem, CoreAudio, Transport};
        let ca = CoreAudio;
        let is = |t| move |d: &super::super::AudioDevice| CoreAudio.transport(d.id) == t;
        let target = ca.devices(Side::Output).unwrap().into_iter().find(is(Transport::BuiltIn)).unwrap();
        let source = ca.devices(Side::Input).unwrap().into_iter().find(is(Transport::Virtual)).unwrap();
        // Hearing an input would ask the user for the microphone.
        assert_eq!(ca.may_listen(), super::super::Listening::Allowed);
        let global = kAudioObjectPropertyScopeGlobal;
        let rate = read(target.id, kAudioDevicePropertyNominalSampleRate, global).unwrap();
        let ends = Ends {
            source: source.uid,
            source_channels: 2,
            target: target.uid,
            target_channels: 2,
            clock: Side::Output,
        };
        let count = std::sync::Arc::new(AtomicU64::new(0));
        let n = count.clone();
        let stream = Stream::open(&ends, Box::new(move |_, _| _ = n.fetch_add(1, Ordering::Relaxed))).unwrap();
        std::thread::sleep(Duration::from_secs(1));
        assert!(stream.active());
        drop(stream);
        write(target.id, kAudioDevicePropertyNominalSampleRate, global, &rate).unwrap();
        let blocks = count.load(Ordering::Relaxed);
        println!("{blocks} blocks in a second");
        assert!((150..250).contains(&blocks), "{blocks}");
    }
}
