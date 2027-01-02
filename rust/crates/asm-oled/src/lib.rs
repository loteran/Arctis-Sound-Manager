//! The status screen of the base stations with an OLED: what is drawn on it,
//! the reports that carry it, the weather it shows, and the [`Manager`] that
//! keeps it current, dark or in the firmware's hands.

mod canvas;
mod config;
mod font;
mod manager;
mod protocol;
mod renderer;
mod weather;

pub use config::{Config, for_profile};
pub use manager::{Host, Manager};
pub use protocol::{CMD_BRIGHTNESS, CMD_RETURN_UI, CMD_SCREEN};
pub use weather::{GeoResult, WeatherData, WeatherService};

#[cfg(test)]
mod tests;
