//! What the user is doing: which channels are playing, and over D-Bus what
//! the media player shows and whether they are away.

mod desktop;
mod idle;

pub use desktop::*;
pub use idle::*;
