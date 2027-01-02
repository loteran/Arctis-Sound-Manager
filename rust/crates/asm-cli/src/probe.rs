//! Asks the headset everything it can be asked, for a bug report.

use crate::cli::{Cli, Done, OnFile};
use asm_base::{Value, pyfmt};
use std::path::Path;

const NO_ANSWER: &str = "No query got any answer from the headset. Common causes:
  - the headset is switched off or out of range of its base/dongle;
  - another program holds the device (HeadsetControl, OpenRGB, a vendor
    tool): close it and run the probe again.";

/// "06 b0"
fn bytes(hex: &str) -> Option<Vec<u8>> {
    hex.split_whitespace().map(|b| u8::from_str_radix(b, 16).ok()).collect()
}

fn frames(reply: &Value) -> impl Iterator<Item = &Value> {
    let feature = Some(reply.get("feature")).filter(|f| f.truthy());
    feature.into_iter().chain(reply.get("frames").as_list().into_iter().flatten())
}

/// Where a field is in a frame: its offset, or that and its size.
fn place(field: &Value) -> Option<(usize, usize)> {
    let number = |v: &Value| usize::try_from(v.as_i64()?).ok();
    match field.as_list() {
        None => Some((number(field)?, 1)),
        Some([at, size]) => Some((number(at)?, number(size)?)),
        Some(_) => None,
    }
}

/// None for a gain in an encoding this version does not know.
fn field_text(name: &str, raw: &[u8], gain_encoding: &str) -> Option<String> {
    Some(match raw {
        [f0, f1, kind, gain, q0, q1] if name.contains("eq_band") => {
            let [frequency, q] = [[*f0, *f1], [*q0, *q1]].map(u16::from_le_bytes);
            let gain = match gain_encoding {
                "" | "decibel_signed" => f64::from(gain.cast_signed()) / 10.0,
                "offset_binary" => f64::from(*gain) / 2.0 - 10.0,
                _ => return None,
            };
            let q = pyfmt::float(f64::from(q) / 1000.0);
            format!("{frequency} Hz, type {kind}, {gain:+.1} dB, Q {q}")
        }
        [_, _, _, _, _, ..] => {
            String::from_utf8_lossy(raw.split(|b| *b == 0).next().unwrap_or_default()).into_owned()
        }
        _ => raw.iter().rev().fold(0u32, |n, b| n << 8 | u32::from(*b)).to_string(),
    })
}

/// The fields of the first frame that answers the query; empty when none
/// does or it cannot be read.
fn fields(reply: &Value) -> Vec<(&str, String)> {
    let read = || {
        let command = *bytes(reply.get("sent").as_str()?)?.last()?;
        let frames = frames(reply).filter_map(|f| bytes(f.as_str()?));
        // A report id may come before the command.
        let mut answers = frames.filter_map(|f| {
            let start = f.iter().take(2).position(|b| *b == command)?;
            Some(f[start..].to_vec())
        });
        let frame = answers.next()?;
        let gain_encoding = reply.get("gain_encoding").as_str().unwrap_or("");
        let fields = reply.get("fields").as_dict()?.iter().filter_map(|(name, field)| {
            let (at, size) = place(field)?;
            let raw = frame.get(at..at.checked_add(size)?)?;
            Some(field_text(name, raw, gain_encoding).map(|text| (name.as_str(), text)))
        });
        fields.collect::<Option<Vec<_>>>()
    };
    read().unwrap_or_default()
}

impl Cli {
    pub fn probe(&self, output: &Path) -> Done<i32> {
        let result = self.ask_settings("ProbeDevice", 60.0);
        if !result.get("ok").truthy() {
            let error = result.get("error");
            let error = if error.is_null() { "unknown_error".into() } else { pyfmt::str(error) };
            self.say(format!("Probe failed: {error}"));
            return Ok(1);
        }
        std::fs::write(output, result.dumps_indent2()).on(output)?;
        let replies = result.get("replies").as_list().map_or(&[][..], |l| l);
        let answered = replies.iter().filter(|r| frames(r).next().is_some()).count();
        if answered == 0 && !replies.is_empty() {
            self.say(NO_ANSWER);
        }
        for reply in replies {
            self.show_reply(reply);
        }
        self.say(format!(
            "\n{}: {answered}/{} queries answered.\nSaved to {} — please attach this file to the GitHub issue.",
            pyfmt::str(result.get("device")),
            replies.len(),
            output.display()
        ));
        Ok(0)
    }

    fn show_reply(&self, reply: &Value) {
        let text = |key| pyfmt::str(reply.get(key));
        self.say(format!("\n{}  (sent {})", text("name"), text("sent")));
        let fields = fields(reply);
        let width = fields.iter().map(|(name, _)| name.chars().count()).max().unwrap_or(0);
        for (name, value) in &fields {
            self.say(format!("  {name:width$}  {value}"));
        }
        if !fields.is_empty() {
            return;
        }
        let mut raw = frames(reply).take(3).peekable();
        if raw.peek().is_none() {
            self.say("  no reply");
        }
        for frame in raw {
            let frame = pyfmt::str(frame);
            let cut: String = frame.chars().take(95).collect();
            self.say(format!("  {cut}{}", if cut.len() < frame.len() { "…" } else { "" }));
        }
    }
}
