//! What GetStatus answers.

use crate::Daemon;
use asm_base::{Dict, Value, dict};

/// For a headset that is there and cannot say so itself.
const ONLINE: &str = r#"{"headset": {"headset_power_status": {"value": "online", "type": "label"}}}"#;

impl Daemon {
    /// The headset's readings by category, "{}" without any.
    pub fn status_json(&self) -> String {
        let (engine, ready) = {
            let st = self.state();
            (st.engine.clone(), st.ready)
        };
        let Some(e) = engine else { return "{}".into() };
        let p = &e.profile;
        let otherwise = |online: bool| if ready && online { ONLINE } else { "{}" }.to_string();
        let Some(status) = &p.status else { return otherwise(true) };
        let readings = e.status();
        let mut out = Dict::new();
        for (category, names) in &status.representation {
            let mut shown = Dict::new();
            for name in names {
                let Some(value) = readings.get(name) else { continue };
                let (value, kind) = match (&p.online, value) {
                    // Set up, so it is on, whatever it means by the value.
                    (Some(o), Value::Null) if o.variable == *name && ready => (o.value.clone(), "label"),
                    (_, Value::Str(_)) => (value.clone(), "label"),
                    _ => (value.clone(), p.status_type(name)),
                };
                shown.insert(name.clone(), dict! {"value" => value, "type" => kind}.into());
            }
            if !shown.is_empty() {
                out.insert(category.clone(), shown.into());
            }
        }
        if out.is_empty() && (readings.is_empty() || p.online.is_none()) {
            return otherwise(p.online.is_none());
        }
        Value::from(out).dumps_js()
    }
}
