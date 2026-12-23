//! The equalizer curve stored in the headset, read back.

use crate::cli::Cli;
use asm_base::{Value, pyfmt};

fn or<'a>(value: &'a Value, other: &'a Value) -> &'a Value {
    if value.is_null() { other } else { value }
}

impl Cli {
    pub fn read_hardware_eq(&self, json: bool) -> i32 {
        let reply = self.ask_settings("ReadHardwareEq", 5.0);
        let bands = reply.get("bands");
        let ok = reply.get("ok").truthy();
        let code = i32::from(!ok || bands.is_null());
        if json {
            self.say(reply.dumps_indent2());
            return code;
        }
        if !ok {
            self.say(match or(reply.get("error"), &"unknown_error".into()) {
                Value::Str(e) if e == "unsupported" => {
                    "This headset's profile does not declare an EQ read-back command.\n\
                     Either it has no on-device parametric EQ ASM can drive, or nobody has confirmed the \
                     read-back opcodes against its own spec yet."
                        .into()
                }
                Value::Str(e) if e == "no_device" => {
                    "No headset detected by asm-daemon. Is it connected and is asm-daemon running?".into()
                }
                e => format!("Could not read the EQ back from the headset: {}", pyfmt::str(e)),
            });
            return code;
        }
        let connection = pyfmt::int_of(reply.get("connection_type")).unwrap_or(0);
        self.say(format!(
            "Queried connection_type=0x{connection:02x} (0x00 = wireless — the slot the Custom EQ sliders write to)\n"
        ));
        let unknown = "unknown".into();
        if bands.is_null() {
            self.say(format!(
                "Bands: NO REPLY ({})\n  \
                 The headset never answered the get_eq_preset_data (0x32) query. If the Custom EQ write \
                 also goes unacknowledged, this\n  \
                 points at a transport/USB problem rather than the headset ignoring a curve it actually \
                 received.",
                pyfmt::str(or(reply.get("bands_error"), &unknown))
            ));
        } else {
            self.say(format!("{:>4}  {:>9}  {:>9}  {:>6}  Filter type", "Band", "Freq (Hz)", "Gain (dB)", "Q"));
            for (i, band) in bands.as_list().into_iter().flatten().enumerate() {
                let number = |key: &str| pyfmt::float_of(band.get(key));
                self.say(format!(
                    "{:>4}  {:>9}  {:>9}  {:>6}  {}",
                    i + 1,
                    pyfmt::str(band.get("frequency")),
                    number("gain_db").map_or("?".into(), |g| format!("{g:+.1}")),
                    number("q").map_or("?".into(), |q| format!("{q:.2}")),
                    pyfmt::str(band.get("filter_type"))
                ));
            }
        }
        let name = reply.get("name");
        self.say(if name.is_null() {
            format!("\nPreset name: NO REPLY ({})", pyfmt::str(or(reply.get("name_error"), &unknown)))
        } else {
            let kind = pyfmt::str(reply.get("preset_type"));
            format!("\nPreset name: {}  preset_type={kind} (0=builtin, 1=custom)", pyfmt::repr(name))
        });
        for (what, key) in [("Bands", "bands_raw"), ("Name", "name_raw")] {
            let raw = reply.get(key);
            if raw.truthy() {
                let raw = pyfmt::str(raw);
                self.say(format!("\n{what} raw reply (please include this when reporting):\n  {raw}"));
            }
        }
        code
    }
}
