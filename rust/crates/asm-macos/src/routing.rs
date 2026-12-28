//! The Mac's default output and input, moved when the headset comes and
//! goes.
//!
//! There are no channels as on Linux: the output goes to the headset itself,
//! or to the soft EQ's loopback while that runs, and back to a device the
//! user picked when the headset goes off. Devices are saved by UID, and
//! matched by name too.

use crate::coreaudio::{AudioDevice, AudioSystem, Side, Transport};
use std::collections::HashSet;
use std::io;

pub const LOOPBACK_2CH: &str = "BlackHole 2ch";
pub const LOOPBACK_16CH: &str = "BlackHole 16ch";

/// Whether it is one of the soft EQ's loopbacks, which nobody is offered.
pub fn is_loopback(d: &AudioDevice) -> bool {
    [LOOPBACK_2CH, LOOPBACK_16CH].contains(&d.name.as_str())
}

fn is_headset(d: &AudioDevice) -> bool {
    let name = d.name.to_lowercase();
    ["arctis", "steelseries"].iter().any(|w| name.contains(w))
}

fn is(d: &AudioDevice, wanted: &str) -> bool {
    !wanted.is_empty() && (d.uid == wanted || d.name == wanted)
}

/// The devices a setting can name.
pub fn choices(ca: &dyn AudioSystem, side: Side) -> Vec<AudioDevice> {
    let devices = ca.devices(side).inspect_err(|e| log::warn!("could not list the {}s: {e}", side.as_str()));
    let mut devices = devices.unwrap_or_default();
    devices.retain(|d| !is_loopback(d));
    devices
}

/// The device a setting names, when it is plugged in.
pub fn resolve(ca: &dyn AudioSystem, side: Side, wanted: &str) -> Option<AudioDevice> {
    choices(ca, side).into_iter().find(|d| is(d, wanted))
}

/// The device `wanted` names, or the headset's when it names none. A headset
/// with a device for games and one for chat plays on the first and speaks on
/// the second.
pub fn pick<'a>(devices: &'a [AudioDevice], side: Side, wanted: &str) -> Option<&'a AudioDevice> {
    let mut real = devices.iter().filter(|d| !is_loopback(d));
    if !wanted.is_empty() {
        return real.find(|d| is(d, wanted));
    }
    let preferred = match side {
        Side::Output => "game",
        Side::Input => "chat",
    };
    real.filter(|d| is_headset(d)).min_by_key(|d| !d.name.to_lowercase().contains(preferred))
}

/// Makes the headset the Mac's output as it comes on: `loopback` while the
/// soft EQ runs behind it, for the sound to go through it, else `wanted` or
/// the headset's own. The new output's name, None when nothing changed.
pub fn take_output(ca: &dyn AudioSystem, loopback: &str, wanted: &str) -> io::Result<Option<String>> {
    let devices = ca.devices(Side::Output)?;
    let target = if loopback.is_empty() {
        pick(&devices, Side::Output, wanted)
    } else {
        devices.iter().find(|d| d.name == loopback)
    };
    let Some(target) = target.filter(|t| ca.default_device(Side::Output).ok() != Some(t.id)) else { return Ok(None) };
    ca.set_default_device(Side::Output, target.id)?;
    log::info!("Headset online: Mac output -> {}", target.name);
    Ok(Some(target.name.clone()))
}

/// Moves the Mac's output off the headset as it goes away: to `wanted` when
/// that is there, else the Mac's own speakers, else any real device. Only
/// from the headset, a loopback in front of it, `generic` (the device of
/// generic mode), or `previous`, where this moved it last time: an output the
/// user chose since stays. The new output's name, None when nothing changed.
pub fn leave_output(
    ca: &dyn AudioSystem, wanted: &str, generic: &str, previous: &str,
) -> io::Result<Option<String>> {
    let mut devices = ca.devices(Side::Output)?;
    let default = ca.default_device(Side::Output)?;
    let headset_side = |d: &AudioDevice| is_loopback(d) || is_headset(d) || is(d, generic);
    let Some(current) = devices.iter().find(|d| d.id == default).cloned() else { return Ok(None) };
    if !headset_side(&current) && !is(&current, previous) {
        return Ok(None);
    }
    devices.retain(|d| !headset_side(d));
    let target = devices.iter().find(|d| is(d, wanted)).or_else(|| {
        if !wanted.is_empty() {
            log::info!("Redirect on disconnect: {wanted:?} is not plugged in, using another output");
        }
        let kind = |t| devices.iter().find(|d| ca.transport(d.id) == t);
        kind(Transport::BuiltIn).or_else(|| kind(Transport::Other))
    });
    let Some(target) = target else {
        log::warn!("Headset offline, but no other output to move the Mac to");
        return Ok(None);
    };
    if target.id == current.id {
        return Ok(None);
    }
    ca.set_default_device(Side::Output, target.id)?;
    log::info!("Headset offline: Mac output -> {}", target.name);
    Ok(Some(target.name.clone()))
}

/// Makes `wanted`, or the headset's microphone, the Mac's input: for the
/// automatic microphone switch when the soft EQ does not carry it.
pub fn take_input(ca: &dyn AudioSystem, wanted: &str) -> io::Result<Option<String>> {
    let devices = ca.devices(Side::Input)?;
    let Some(target) = pick(&devices, Side::Input, wanted) else {
        let wanted = if wanted.is_empty() { "the headset's microphone" } else { wanted };
        log::info!("Mic switch: {wanted} is not plugged in");
        return Ok(None);
    };
    if ca.default_device(Side::Input)? == target.id {
        return Ok(None);
    }
    ca.set_default_device(Side::Input, target.id)?;
    log::info!("Mic switch: Mac input -> {}", target.name);
    Ok(Some(target.name.clone()))
}

/// Left and right factors as one balance, 0 (left only) to 1 (right only).
/// Only the difference between the sides carries over, not a cut to both.
pub fn balance_value([left, right]: [f64; 2]) -> f64 {
    if left == right || left.max(right) <= 0.0 {
        0.5
    } else if left > right {
        right / left / 2.0
    } else {
        1.0 - left / right / 2.0
    }
}

/// What came of [`set_balance`].
#[derive(Clone, Debug, PartialEq)]
pub enum Balanced {
    Unchanged,
    Changed(String),
    /// The device has no balance.
    Unsupported(String),
}

/// Sets the balance of `wanted` or the headset's output. An even one is only
/// written to a device in `touched`, those this has set: a balance of the
/// user's own is not reset by an option that is off.
pub fn set_balance(
    ca: &dyn AudioSystem, value: f64, wanted: &str, touched: &mut HashSet<String>,
) -> io::Result<Balanced> {
    let devices = ca.devices(Side::Output)?;
    let Some(device) = pick(&devices, Side::Output, wanted) else { return Ok(Balanced::Unchanged) };
    let even = (value - 0.5).abs() < 1e-3;
    if even && !touched.contains(&device.uid) {
        return Ok(Balanced::Unchanged);
    }
    let Some(current) = ca.balance(device.id)? else { return Ok(Balanced::Unsupported(device.name.clone())) };
    if (current - value).abs() >= 0.005 {
        ca.set_balance(device.id, value)?;
    }
    if even {
        touched.remove(&device.uid);
    } else {
        touched.insert(device.uid.clone());
    }
    if (current - value).abs() < 0.005 {
        return Ok(Balanced::Unchanged);
    }
    log::info!("Balance of {}: {value:.2}", device.name);
    Ok(Balanced::Changed(device.name.clone()))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::fake::Mac;

    fn mac() -> Mac {
        Mac::new(&["MacBook Speakers", "HDMI", "Arctis Nova Chat", "Arctis Nova Game", LOOPBACK_2CH])
    }

    #[test]
    fn the_output_follows_the_headset() {
        let mac = mac();
        assert_eq!(take_output(&mac, "", "").unwrap().unwrap(), "Arctis Nova Game");
        assert_eq!(take_output(&mac, "", "").unwrap(), None, "already there");
        assert_eq!(take_output(&mac, LOOPBACK_2CH, "").unwrap().unwrap(), LOOPBACK_2CH);
        assert_eq!(leave_output(&mac, "", "", "").unwrap().unwrap(), "MacBook Speakers");
        assert_eq!(leave_output(&mac, "HDMI", "", "").unwrap(), None, "the user's own choice");
        assert_eq!(leave_output(&mac, "uid:HDMI", "", "MacBook Speakers").unwrap().unwrap(), "HDMI");
        assert_eq!(leave_output(&mac, "gone", "HDMI", "").unwrap().unwrap(), "MacBook Speakers");
        assert_eq!(take_output(&mac, "", "unplugged").unwrap(), None);
    }

    #[test]
    fn never_to_a_virtual_device() {
        let mac = Mac::new(&["Arctis 7", "Teams Audio (virtual)"]);
        take_output(&mac, "", "").unwrap();
        assert_eq!(leave_output(&mac, "", "", "").unwrap(), None);
        assert_eq!(leave_output(&mac, "Teams Audio (virtual)", "", "").unwrap().unwrap(), "Teams Audio (virtual)");
    }

    #[test]
    fn the_microphone_switches() {
        let mac = mac();
        assert_eq!(take_input(&mac, "").unwrap().unwrap(), "Arctis Nova Chat");
        assert_eq!(take_input(&mac, "HDMI").unwrap().unwrap(), "HDMI");
        assert_eq!(take_input(&mac, "HDMI").unwrap(), None);
        assert_eq!(take_input(&mac, "gone").unwrap(), None);
        assert!(choices(&mac, Side::Input).iter().all(|d| !is_loopback(d)));
        assert_eq!(resolve(&mac, Side::Output, LOOPBACK_2CH), None);
    }

    #[test]
    fn a_balance_of_the_users_stays() {
        assert_eq!([[1.0, 1.0], [1.0, 0.5], [0.5, 1.0], [0.0, 0.0], [1.0, 0.0]].map(balance_value), [0.5, 0.25, 0.75, 0.5, 0.0]);
        let (mac, mut touched) = (mac(), HashSet::new());
        let mut set = |v| set_balance(&mac, v, "", &mut touched).unwrap();
        assert_eq!(set(0.5), Balanced::Unchanged);
        assert_eq!(set(0.25), Balanced::Changed("Arctis Nova Game".into()));
        assert_eq!(set(0.25), Balanced::Unchanged);
        assert_eq!(set(0.5), Balanced::Changed("Arctis Nova Game".into()));
        assert_eq!(set(0.5), Balanced::Unchanged);
        assert_eq!(set_balance(&mac, 0.1, "HDMI", &mut touched).unwrap(), Balanced::Unsupported("HDMI".into()));
    }
}
