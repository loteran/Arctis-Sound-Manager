//! Whether the headset is on, as the daemon says.

use asm_base::{Value, pyfmt};
use asm_session::{Bus, Caller, DBusCaller};

const BUS_NAME: &str = "name.giacomofurlan.ArctisManager.Next";
const STATUS_PATH: &str = "/name/giacomofurlan/ArctisManager/Next/Status";
const STATUS_INTERFACE: &str = "name.giacomofurlan.ArctisManager.Next.Status";

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum HeadsetPower {
    On,
    Off,
    Unknown,
}

/// The power in the daemon's status: the first category that has it counts.
pub fn power_in_status(status: &Value) -> HeadsetPower {
    let categories = status.as_dict().into_iter().flat_map(|d| d.values());
    let power = categories.map(|c| c.get("headset_power_status")).find(|p| p.as_dict().is_some());
    let value = power.and_then(|p| p.get("value").as_str()).unwrap_or("");
    match pyfmt::strip(value).to_lowercase().as_str() {
        "off" | "offline" => HeadsetPower::Off,
        "on" | "online" | "cable_charging" => HeadsetPower::On,
        _ => HeadsetPower::Unknown,
    }
}

/// Asks the daemon; one that is not there or refuses is `Unknown`.
pub fn ask_daemon(bus: &DBusCaller) -> Result<HeadsetPower, String> {
    let reply = bus
        .call(Bus::Session, BUS_NAME, STATUS_PATH, STATUS_INTERFACE, "GetStatus", &[])
        .map_err(|e| e.0)?;
    let Some(body) = reply.as_ref().and_then(|r| r.first()?.as_str()) else {
        return Ok(HeadsetPower::Unknown);
    };
    Value::loads(body).map(|v| power_in_status(&v)).map_err(|e| e.to_string())
}
