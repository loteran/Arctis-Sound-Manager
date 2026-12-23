//! The ScreenCast portal: the user picks what to record once, and a token
//! kept on disk restores that choice silently afterwards.

use crate::bus::{Bus, Cancel, Options, PortalError, Results, Subscription, session_handle};
use asm_base::{Dict, Value as Json, assets, dict};
use std::os::fd::OwnedFd;
use std::path::PathBuf;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::time::Duration;
use zbus::zvariant::{self, OwnedObjectPath, Value};

const SCREENCAST: &str = "org.freedesktop.portal.ScreenCast";
/// How long the source picker may stay open.
const PICKER_TIMEOUT: Duration = Duration::from_secs(120);

/// Whether this desktop's portal can record the screen. Opens nothing.
pub(crate) fn portal_available() -> Result<(), PortalError> {
    Bus::session()?.has_property(SCREENCAST, "version", Duration::from_secs(2))
}

/// An open session. The stream lasts as long as this value does.
pub(crate) struct ScreenCast {
    bus: Arc<Bus>,
    session: OwnedObjectPath,
    ended: Arc<AtomicBool>,
    _closed: Option<Subscription>,
    /// The PipeWire node of the stream.
    pub node: u32,
}

impl Drop for ScreenCast {
    fn drop(&mut self) {
        if !self.ended.load(Ordering::Relaxed) {
            self.bus.close_session(&self.session);
        }
    }
}

impl ScreenCast {
    /// Opens a session on what was picked before for (`window`, `game`), or
    /// asks the user, for as long as `cancel` allows.
    pub fn open(window: bool, game: Option<&str>, cancel: &Cancel) -> Result<Self, PortalError> {
        static SERIAL: AtomicU64 = AtomicU64::new(1);
        let bus = Bus::session()?;
        let pid = std::process::id();
        let token = || format!("asm_clip_{pid}_{}", SERIAL.fetch_add(1, Ordering::Relaxed));
        let timeout = Some(PICKER_TIMEOUT);

        let r = bus.request((SCREENCAST, "CreateSession"), token(), timeout, cancel, |mut o| {
            o.insert("session_handle_token", token().into());
            o
        })?;
        let session = session_handle(&r)
            .ok_or_else(|| PortalError::Bus("the portal gave no session".into()))?;
        let ended = Arc::new(AtomicBool::new(false));
        let flag = ended.clone();
        let closed = bus.subscribe(
            "org.freedesktop.portal.Session", &["Closed"], Some(session.as_str()),
            {
                let session = session.clone();
                move |m| {
                    let h = m.header();
                    if h.path() == Some(&*session)
                        && h.interface().is_some_and(|i| i == "org.freedesktop.portal.Session")
                    {
                        flag.store(true, Ordering::Relaxed);
                    }
                }
            },
        );
        // From here on, leaving early closes the session.
        let mut cast = ScreenCast { bus: bus.clone(), session, ended, _closed: closed.ok(), node: 0 };

        let path = cast.session.clone();
        bus.request((SCREENCAST, "SelectSources"), token(), timeout, cancel, |mut o| {
            // Monitors and windows, or windows alone.
            o.insert("types", (if window { 2u32 } else { 1 | 2 }).into());
            o.insert("multiple", false.into());
            o.insert("cursor_mode", 2u32.into()); // drawn into the picture
            o.insert("persist_mode", 2u32.into()); // until revoked
            if let Some(t) = load_token(window, game) {
                o.insert("restore_token", t.into());
            }
            (path, o)
        })?;
        let path = cast.session.clone();
        let r = bus.request((SCREENCAST, "Start"), token(), timeout, cancel, |o| (path, "", o))?;
        if let Some(Value::Str(t)) = r.get("restore_token").map(|v| &**v)
            && !t.is_empty()
        {
            save_token(t, window, game);
        }
        cast.node = first_stream(&r)
            .ok_or_else(|| PortalError::Bus("portal returned no stream".into()))?;
        Ok(cast)
    }

    /// Whether the session still stands (the desktop can end it).
    pub fn is_open(&self) -> bool {
        !self.ended.load(Ordering::Relaxed)
    }

    /// A connection to the PipeWire server that sees the stream.
    pub fn remote(&self) -> Result<OwnedFd, PortalError> {
        let body = (&self.session, Options::new());
        let m = self.bus.call(SCREENCAST, "OpenPipeWireRemote", &body)?;
        Ok(m.body().deserialize::<zvariant::OwnedFd>()?.into())
    }
}

fn first_stream(r: &Results) -> Option<u32> {
    let Value::Array(streams) = &**r.get("streams")? else { return None };
    let Some(Value::Structure(s)) = streams.inner().first() else { return None };
    match s.fields().first() {
        Some(Value::U32(node)) => Some(*node),
        _ => None,
    }
}

// ── the token file ──────────────────────────────────────────────────────────

pub fn token_file() -> PathBuf {
    assets::config_dir().join("clip_screencast_token.json")
}

/// Drops the saved choice, so the next start asks the user again.
pub fn forget() {
    let _ = std::fs::remove_file(token_file());
}

/// The file's contents, None when it is about the other kind of source.
fn read_tokens(window: bool) -> Option<Json> {
    let v = Json::loads(&std::fs::read_to_string(token_file()).ok()?).ok()?;
    (v.as_dict()?.get("window")?.truthy() == window).then_some(v)
}

/// The saved token for (`window`, `game`). The last choice for any game does
/// for the first one; a game not seen before gets a choice of its own.
pub fn load_token(window: bool, game: Option<&str>) -> Option<String> {
    let v = read_tokens(window)?;
    let games = v.get("games").as_dict().filter(|g| !g.is_empty());
    let token = match (game, games) {
        (Some(g), Some(games)) => games.get(g)?,
        _ => v.get("restore_token"),
    };
    token.as_str().filter(|t| !t.is_empty()).map(str::to_string)
}

pub fn save_token(token: &str, window: bool, game: Option<&str>) {
    let old = read_tokens(window);
    let mut games: Dict =
        old.and_then(|v| v.get("games").as_dict().cloned()).unwrap_or_default();
    if let Some(g) = game {
        games.insert(g.into(), token.into());
    }
    let body = dict! {"restore_token" => token, "window" => window, "games" => games};
    let written = std::fs::create_dir_all(assets::config_dir())
        .and_then(|_| std::fs::write(token_file(), Json::Dict(body).dumps()));
    if let Err(e) = written {
        log::warn!("could not persist the screencast token: {e}");
    }
}
