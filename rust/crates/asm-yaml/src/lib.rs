//! YAML for the device profiles and settings files. Scalars resolve as in
//! Go's yaml.v3 (1.2 booleans, 1.1 octals) and `dump` writes its bytes, so a
//! file changes only where a value does.

mod dump;
mod load;
mod resolve;

pub use dump::dump;
pub use load::load;

/// Why a text is not usable YAML.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct YamlError(pub String);

impl std::fmt::Display for YamlError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "yaml: {}", self.0)
    }
}
impl std::error::Error for YamlError {}
