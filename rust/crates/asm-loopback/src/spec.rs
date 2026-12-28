//! What each virtual sink is.

/// Everything needed to run one pw-loopback sink.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Spec {
    /// "game", "chat", "media" or "aux".
    pub channel: String,
    /// The node applications play to.
    pub capture_name: String,
    /// The hidden node it comes out of.
    pub playback_name: String,
    /// Where that is linked to.
    pub target: String,
    pub description: String,
    /// 7.1 instead of stereo.
    pub surround: bool,
}

pub struct SinkDef {
    pub channel: &'static str,
    pub capture_name: &'static str,
    pub playback_name: &'static str,
    /// The channel's EQ input.
    pub sonar_target: &'static str,
    pub description: &'static str,
}

const fn def(
    channel: &'static str, capture_name: &'static str, playback_name: &'static str,
    sonar_target: &'static str, description: &'static str,
) -> SinkDef {
    SinkDef { channel, capture_name, playback_name, sonar_target, description }
}

/// Aux comes last (#209).
pub const DEFAULT_SINKS: [SinkDef; 4] = [
    def("game", "Arctis_Game", "Arctis_Game_sink_out", "effect_input.sonar-game-eq", "Game"),
    def("chat", "Arctis_Chat", "Arctis_Chat_sink_out", "effect_input.sonar-chat-eq", "Chat"),
    def("media", "Arctis_Media", "Arctis_Media_sink_out", "effect_input.sonar-media-eq", "Media"),
    def("aux", "Arctis_Aux", "Arctis_Aux_sink_out", "effect_input.sonar-aux-eq", "Aux"),
];

/// A channel that only exists when the user asks for it.
pub fn is_optional(channel: &str) -> bool {
    channel == "aux"
}

/// The sinks for a mode: Sonar goes through each channel's EQ (7.1 except
/// for chat), simple mode straight to the headset's outputs.
pub fn make_specs(
    sonar: bool, physical_game: &str, physical_chat: &str, device_name: &str, aux: bool,
) -> Vec<Spec> {
    let target = |s: &SinkDef| match (sonar, s.channel) {
        (true, _) => s.sonar_target.to_string(),
        (false, "chat") => physical_chat.to_string(),
        (false, _) => physical_game.to_string(),
    };
    DEFAULT_SINKS
        .iter()
        .filter(|s| aux || !is_optional(s.channel))
        .map(|s| Spec {
            channel: s.channel.into(),
            capture_name: s.capture_name.into(),
            playback_name: s.playback_name.into(),
            target: target(s),
            description: format!("{device_name} {}", s.description),
            surround: sonar && s.channel != "chat",
        })
        .collect()
}

impl Spec {
    /// Whether it goes through the channel's EQ, not straight to an output.
    pub fn feeds_eq(&self) -> bool {
        self.target.starts_with("effect_input.")
    }
}

/// The pw-loopback command line of a sink.
pub fn build_argv(exe: &str, s: &Spec) -> Vec<String> {
    let (channels, position) =
        if s.surround { (8, "[FL FR FC LFE RL RR SL SR]") } else { (2, "[FL FR]") };
    let Spec { capture_name, playback_name, description, target, .. } = s;
    vec![
        exe.to_string(),
        format!(
            "--capture-props=node.name={capture_name} node.description=\"{description}\" \
             media.class=Audio/Sink audio.channels={channels} audio.position={position}"
        ),
        format!(
            "--playback-props=node.name={playback_name} node.description=\"{description}\" \
             audio.channels={channels} audio.position={position} stream.dont-remix=false \
             target.object=\"{target}\" node.target=\"{target}\" state.restore-target=false \
             node.dont-fallback=true node.autoconnect=false node.linger=true latency.msec=50"
        ),
    ]
}
