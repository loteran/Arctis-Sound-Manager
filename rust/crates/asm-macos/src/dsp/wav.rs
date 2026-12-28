//! Reading WAV files: the HRIRs are 32-bit float.

use std::io;
use std::path::Path;

#[derive(Clone, Debug, PartialEq)]
pub struct Wav {
    pub rate: u32,
    /// The samples of each channel.
    pub channels: Vec<Vec<f32>>,
}

pub fn load_wav(path: &Path) -> io::Result<Wav> {
    let bad = |why| io::Error::new(io::ErrorKind::InvalidData, format!("{}: {why}", path.display()));
    parse_wav(&std::fs::read(path)?).map_err(bad)
}

pub fn parse_wav(data: &[u8]) -> Result<Wav, &'static str> {
    let u16_at = |b: &[u8], i: usize| b.get(i..i + 2).map(|b| u16::from_le_bytes([b[0], b[1]]));
    let u32_at = |b: &[u8], i: usize| b.get(i..i + 4).map(|b| u32::from_le_bytes([b[0], b[1], b[2], b[3]]));
    if data.get(..4) != Some(b"RIFF") || data.get(8..12) != Some(b"WAVE") {
        return Err("not a WAV file");
    }
    let mut format = None;
    let mut rest = &data[12..];
    while let (Some(id), Some(size)) = (rest.get(..4), u32_at(rest, 4)) {
        let size = size as usize;
        let body = &rest[8..rest.len().min(size.saturating_add(8))];
        match id {
            b"fmt " => {
                let field = |i| u16_at(body, i).ok_or("damaged format");
                // An extensible format says its own further on.
                let tag = if field(0)? == 0xFFFE { field(24)? } else { field(0)? };
                format = Some((tag, usize::from(field(2)?), u32_at(body, 4).ok_or("damaged format")?, field(14)?));
            }
            b"data" => {
                let (tag, channels, rate, bits) = format.ok_or("no format")?;
                let decode: fn(&[u8]) -> f32 = match (tag, bits) {
                    (3, 32) => |b| f32::from_le_bytes([b[0], b[1], b[2], b[3]]),
                    (3, 64) => |b| f64::from_le_bytes([b[0], b[1], b[2], b[3], b[4], b[5], b[6], b[7]]) as f32,
                    (1, 16) => |b| f32::from(i16::from_le_bytes([b[0], b[1]])) / 32768.0,
                    (1, 24) => |b| (i32::from_le_bytes([0, b[0], b[1], b[2]]) >> 8) as f32 / 8_388_608.0,
                    (1, 32) => |b| i32::from_le_bytes([b[0], b[1], b[2], b[3]]) as f32 / 2_147_483_648.0,
                    _ => return Err("unsupported format"),
                };
                if channels == 0 {
                    return Err("no channels");
                }
                let width = usize::from(bits / 8);
                let mut out = vec![Vec::with_capacity(body.len() / width / channels); channels];
                for frame in body.chunks_exact(width * channels) {
                    for (channel, sample) in out.iter_mut().zip(frame.chunks_exact(width)) {
                        channel.push(decode(sample));
                    }
                }
                return Ok(Wav { rate, channels: out });
            }
            _ => {}
        }
        rest = rest.get(8 + size + size % 2..).unwrap_or_default();
    }
    Err("no audio data")
}
