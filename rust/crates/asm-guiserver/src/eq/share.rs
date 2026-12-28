//! Presets from and for others: `arctis-asm://` links, SteelSeries' links,
//! files, the community's page.

use super::{presets, text};
use crate::links::{self, Link};
use crate::{Answer, Call, Ctx, os_error, store};
use asm_base::{Value, dict, pyfmt};
use futures_lite::{StreamExt, future};
use std::collections::HashMap;
use std::ffi::OsString;
use std::os::unix::ffi::{OsStrExt, OsStringExt};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;
use zbus::blocking::Connection;
use zbus::zvariant::{self, ObjectPath, OwnedValue};
use zbus::{MatchRule, MessageStream, message::Type};

/// Why an import failed: a text of the pages, and details.
struct Refused(&'static str, String);

impl From<String> for Refused {
    fn from(detail: String) -> Self {
        Refused("import_invalid_url", detail)
    }
}

impl From<&str> for Refused {
    fn from(detail: &str) -> Self {
        String::from(detail).into()
    }
}

/// A preset on its way in.
#[derive(Debug)]
struct Import {
    name: String,
    /// The channel it was made for, if it says so.
    device: Option<String>,
    data: Value,
}

/// A name as a file's.
fn file_name(name: &str) -> String {
    let unsafe_char = |c: char| r#"/\:*?"<>|"#.contains(c) || c < ' ';
    let name: String = name.chars().filter(|c| !unsafe_char(*c)).collect();
    match pyfmt::strip(&name) {
        "" => "Imported Preset".into(),
        name => name.into(),
    }
}

fn check(data: &Value) -> Result<(), &'static str> {
    if data.as_dict().is_none() {
        return Err("preset data must be a JSON object");
    }
    let filters = data.get("parametricEQ").as_dict().filter(|f| !f.is_empty());
    let filters = filters.ok_or("preset is missing parametricEQ")?;
    if !filters.contains_key("filter1") {
        return Err("parametricEQ must contain at least filter1");
    }
    Ok(())
}

/// Text under a key, "game" without one.
fn device(v: &Value) -> Option<String> {
    let device = v.as_dict().and_then(|d| d.get("virtualAudioDevice"));
    Some(device.map_or_else(|| "game".into(), pyfmt::str))
}

fn from_link(url: &str) -> Result<Import, Refused> {
    let payload = links::payload(url, None)?;
    let fields = payload.as_dict().ok_or("payload must be a JSON object")?;
    let name = fields.get("name").ok_or("payload missing 'name'")?;
    let data = fields.get("data").ok_or("payload missing 'data'")?;
    check(data)?;
    Ok(Import { name: pyfmt::str(name), device: device(&payload), data: data.clone() })
}

/// The address of the preset behind a link of SteelSeries.
fn steelseries_file(link: &Link) -> Result<String, Refused> {
    let url = link.param("url").filter(|u| !u.is_empty());
    let url = url.ok_or("missing 'url' query parameter in SteelSeries link")?;
    let url = links::decode(&url).and_then(|u| String::from_utf8(u).ok()).ok_or("could not decode CDN URL")?;
    if !url.starts_with("https://") {
        return Err(format!("decoded CDN URL does not start with https://: {url:?}").into());
    }
    Ok(url)
}

fn from_steelseries(file: &Value) -> Result<Import, Refused> {
    if file.as_dict().is_none() {
        return Err("CDN response must be a JSON object".into());
    }
    let outer = file.get("data");
    if outer.as_dict().is_none() {
        return Err("CDN response missing 'data' object".into());
    }
    let data = outer.get("data");
    if data.as_dict().is_none() {
        return Err("CDN response missing 'data.data' preset object".into());
    }
    check(data)?;
    let name = Some(file.get("metadata").get("name")).filter(|n| n.truthy());
    let name = name.map_or_else(|| "Imported Preset".into(), pyfmt::str);
    Ok(Import { name, device: device(outer), data: data.clone() })
}

impl Ctx {
    fn fetch_steelseries(&self, link: &Link) -> Result<Import, Refused> {
        let failed = |detail| Refused("import_download_failed", detail);
        let url = steelseries_file(link)?;
        let bytes = (self.fetch)(&url, &[("User-Agent", "Arctis-Sound-Manager/1.0")], 10.0);
        let bytes = bytes.map_err(|e| {
            failed(if e.contains("timeout") || e.contains("timed out") { "@import_timeout".into() } else { e })
        })?;
        let file = Value::loads(&String::from_utf8_lossy(&bytes));
        from_steelseries(&file.map_err(|e| failed(format!("JSON error: {e}")))?)
    }

    /// Stores a preset among the community's -> `{ok, name, tag}`, or
    /// `{ok: false, error_key, detail}`.
    fn import(&self, channel: &str, preset: Result<Import, Refused>) -> Answer {
        let store = |preset: Import| -> Result<(String, &str), Refused> {
            let tag = presets::tag(preset.device.as_deref().unwrap_or(channel));
            let file = |name: &str| self.community_presets().join(format!("{name} {tag}.json"));
            let first = file_name(&preset.name);
            let others = (2..).map(|n| format!("{first} ({n})"));
            let mut names = std::iter::once(first.clone()).chain(others);
            let name = names.find(|n| !file(n).exists()).unwrap_or_default();
            let path = file(&name);
            store::write(&path, &store::dumps_indented(&preset.data)).map_err(|e| os_error(&e, &path))?;
            Ok((name, tag))
        };
        Ok(match preset.and_then(store) {
            Ok((name, tag)) => dict! {"ok" => true, "name" => name, "tag" => tag},
            Err(Refused(key, detail)) => dict! {"ok" => false, "error_key" => key, "detail" => detail},
        }
        .into())
    }
}

/// `{channel, url}`
fn import_link(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let url = pyfmt::strip(text(a, "url"));
    let link = Link::parse(url);
    let host = |l: &Link| l.host.split(':').next().unwrap_or_default().to_lowercase();
    let preset = match &link {
        Some(l) if l.scheme == links::SCHEME => from_link(url),
        Some(l) if ["http", "https"].contains(&l.scheme.as_str()) && host(l) == "www.steelseries.com" => {
            ctx.fetch_steelseries(l)
        }
        _ => return Ok(dict! {"ok" => false, "error_key" => "import_invalid_url"}.into()),
    };
    ctx.import(text(a, "channel"), preset)
}

/// `{channel, filename, text}`
fn import_file(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let file = text(a, "filename");
    let preset = Value::loads(text(a, "text")).map_err(|e| Refused::from(e.to_string())).map(|file_data| {
        let fields = file_data.as_dict();
        let field = |k: &str| fields.and_then(|f| f.get(k));
        let stem = file.rsplit_once('.').map_or(file, |(stem, _)| stem);
        match field("data") {
            Some(data) => Import {
                name: field("name").map_or_else(|| stem.into(), pyfmt::str),
                device: field("virtualAudioDevice").map(pyfmt::str),
                data: data.clone(),
            },
            None => Import { name: stem.into(), device: None, data: file_data.clone() },
        }
    });
    ctx.import(text(a, "channel"), preset)
}

// ── giving away ─────────────────────────────────────────────────────────────

/// `urllib.parse.quote_plus`
fn quote_plus(text: &str) -> String {
    let one = |b: u8| match b {
        b' ' => "+".into(),
        b if b.is_ascii_alphanumeric() || b"-_.~".contains(&b) => char::from(b).to_string(),
        b => format!("%{b:02X}"),
    };
    text.bytes().map(one).collect()
}

/// The community's page, ready to submit a preset.
fn share_url(link: &str, name: &str, preset: &Value) -> String {
    let mut url = format!(
        "https://loteran.github.io/asm-presets/?submit=1&data={}&name={}", quote_plus(link), quote_plus(name)
    );
    for key in ["channel", "device"] {
        let value = preset.get("virtualAudioDevice").get(key);
        if value.truthy() {
            url += &format!("&{key}={}", quote_plus(&pyfmt::str(value)));
        }
    }
    url
}

fn build_link(name: &str, device: &str, preset: &Value) -> String {
    let payload = dict! {"name" => name, "virtualAudioDevice" => device, "data" => preset.clone()};
    links::build("import", &payload.into())
}

/// `{channel, name}` -> `{ok, name, link, json_text, share_url}`
fn export(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let (channel, name) = (text(a, "channel"), text(a, "name"));
    let preset = ctx.presets(channel).get(name).and_then(|p| store::read(&p.path).ok());
    let Some(preset) = preset else { return Ok(dict! {"ok" => false}.into()) };
    let device = match presets::tag(channel) {
        "[Chat]" => "chat",
        "[Mic]" => "micro",
        _ => "output",
    };
    let link = build_link(name, device, &preset);
    let share = share_url(&link, name, &preset);
    Ok(dict! {
        "ok" => true, "name" => name, "link" => link, "share_url" => share,
        "json_text" => store::dumps_indented(&preset),
    }
    .into())
}

/// `{name, text, title}` -> `{path, file}`, both "" when dismissed
fn export_save(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let file = text(a, "name").replace(['/', '\\'], "-") + ".json";
    let path = ctx.pick_save_path(text(a, "title"), &file)?;
    let Some(path) = path else { return Ok(dict! {"path" => "", "file" => ""}.into()) };
    store::write(&path, text(a, "text")).map_err(|e| os_error(&e, &path))?;
    let file = path.file_name().unwrap_or_default().to_string_lossy();
    Ok(dict! {"path" => path.to_string_lossy().into_owned(), "file" => file.into_owned()}.into())
}

/// `{url}`
fn open_url(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let url = text(a, "url");
    if !url.starts_with("https://") {
        return Err("only https URLs".into());
    }
    (ctx.spawn)(&["xdg-open", url], "").map(|()| true.into()).map_err(|e| e.to_string())
}

impl Ctx {
    /// Asks where to save a file; None when the user dismissed the dialog.
    fn pick_save_path(&self, title: &str, file: &str) -> Result<Option<PathBuf>, String> {
        match portal_save(title, file, &self.home) {
            Ok(path) => return Ok(path),
            Err(e) => log::info!("no dialog from the desktop portal: {e}"),
        }
        let zenity = (self.which)("zenity").ok_or("no file chooser available")?;
        let argv = [
            &zenity,
            "--file-selection",
            "--save",
            "--confirm-overwrite",
            &format!("--title={title}"),
            &format!("--filename={}", self.home.join(file).display()),
            "--file-filter=JSON Files (*.json) | *.json",
        ];
        let out = self.run(&argv, None).map_err(|e| e.to_string())?;
        let path = out.out().trim_end_matches('\n').to_string();
        Ok(Some(path).filter(|p| out.ok() && !p.is_empty()).map(PathBuf::from))
    }
}

/// The desktop's own dialog.
fn portal_save(title: &str, file: &str, folder: &Path) -> Result<Option<PathBuf>, String> {
    const PORTAL: &str = "org.freedesktop.portal.Desktop";
    const PORTAL_PATH: &str = "/org/freedesktop/portal/desktop";
    let ask = || -> zbus::Result<Option<(u32, HashMap<String, OwnedValue>)>> {
        // Its own connection: when it closes, so does the dialog.
        let conn = Connection::session()?;
        let me = conn.unique_name().map(|n| n.trim_start_matches(':').replace('.', "_")).unwrap_or_default();
        let request = ObjectPath::try_from(format!("{PORTAL_PATH}/request/{me}/asm_save"))?;
        // Listening before asking: the answer may come first.
        let rule = MatchRule::builder()
            .msg_type(Type::Signal)
            .interface("org.freedesktop.portal.Request")?
            .member("Response")?
            .path(request)?
            .build();
        let mut answers = async_io::block_on(MessageStream::for_match_rule(rule, conn.inner(), Some(4)))?;
        let folder = [folder.as_os_str().as_bytes(), b"\0"].concat();
        let options: HashMap<&str, zvariant::Value> = HashMap::from([
            ("handle_token", "asm_save".into()),
            ("current_name", file.into()),
            ("current_folder", folder.into()),
            ("filters", vec![("JSON Files", vec![(0u32, "*.json")])].into()),
        ]);
        let chooser = Some("org.freedesktop.portal.FileChooser");
        conn.call_method(Some(PORTAL), PORTAL_PATH, chooser, "SaveFile", &("", title, options))?;
        let late = async {
            async_io::Timer::after(Duration::from_secs(30 * 60)).await;
            None
        };
        match async_io::block_on(future::or(answers.next(), late)) {
            Some(answer) => Ok(Some(answer?.body().deserialize()?)),
            None => Ok(None),
        }
    };
    let (code, results) = ask().map_err(|e| e.to_string())?.ok_or("no answer")?;
    let uris = results.get("uris").and_then(|v| Vec::<String>::try_from(v.try_clone().ok()?).ok());
    match uris.unwrap_or_default().first() {
        Some(uri) if code == 0 => local_path(uri).map(Some).ok_or_else(|| format!("not a local file: {uri}")),
        _ => Ok(None),
    }
}

/// The path of a `file://` address.
fn local_path(uri: &str) -> Option<PathBuf> {
    let rest = uri.strip_prefix("file://")?;
    // Past the name of a host.
    let mut rest = rest.get(rest.find('/')?..)?.as_bytes();
    let mut path = Vec::with_capacity(rest.len());
    while let Some((byte, after)) = rest.split_first() {
        let hex = after.get(..2).filter(|h| *byte == b'%' && h.iter().all(u8::is_ascii_hexdigit));
        let escaped = hex.and_then(|h| u8::from_str_radix(std::str::from_utf8(h).ok()?, 16).ok());
        path.push(escaped.unwrap_or(*byte));
        rest = if escaped.is_some() { &after[2..] } else { after };
    }
    Some(OsString::from_vec(path).into())
}

pub(crate) const CALLS: &[Call] = &[
    Call::with_args("equalizer.import.link", import_link),
    Call::with_args("equalizer.import.file", import_file),
    Call::with_args("equalizer.sonar.export", export),
    Call::with_args("equalizer.export.save", export_save),
    Call::with_args("equalizer.open_url", open_url),
];

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testing::{self, parity};

    const PRESET: &str = r#"{"parametricEQ": {"filter1": {"enabled": true, "qFactor": 1, "frequency": 90, "gain": 4, "type": "peakingEQ"}}}"#;

    #[test]
    fn share_parity() {
        let parity = parity("equalizer");
        let share = parity.get("share");
        let data = Value::loads(
            r#"{"parametricEQ": {"filter1": {"enabled": true, "qFactor": 0.707, "frequency": 100.0, "gain": 3.5, "type": "peakingEQ"}}, "name": "Ünïcode"}"#,
        );
        let link = share.get("link").as_str().unwrap();
        assert_eq!(build_link("Mé Preset", "output", &data.unwrap()), link);
        let preset = from_link(link).ok().unwrap();
        let decoded = share.get("decoded");
        assert_eq!(Some(preset.name.as_str()), decoded.get("name").as_str());
        assert_eq!(preset.device.as_deref(), decoded.get("virtualAudioDevice").as_str());
        assert_eq!(&preset.data, decoded.get("data"));
        for (name, want) in share.get("sanitize").as_dict().unwrap() {
            assert_eq!(Some(file_name(name).as_str()), want.as_str());
        }
        for (device, want) in share.get("tag").as_dict().unwrap() {
            assert_eq!(Some(presets::tag(device)), want.as_str());
        }
        assert!(from_link("arctis-asm://import?data=e30").is_err());
    }

    #[test]
    fn import_and_export() {
        let t = testing::ctx();
        for want in ["Café", "Café (2)"] {
            let args = dict! {"channel" => "chat", "filename" => "Café.json", "text" => PRESET};
            let r = t.call("equalizer.import.file", args);
            assert_eq!(r, Ok(dict! {"ok" => true, "name" => want, "tag" => "[Chat]"}.into()));
        }
        assert!(t.config("sonar_presets_community/Café (2) [Chat].json").starts_with(
            "{\n  \"parametricEQ\": {\n    \"filter1\": {\n      \"enabled\": true,\n      \"qFactor\": 1,"
        ));
        let ex = t.call("equalizer.sonar.export", dict! {"channel" => "chat", "name" => "Café"}).unwrap();
        let preset = from_link(ex.get("link").as_str().unwrap()).ok().unwrap();
        assert_eq!((preset.name.as_str(), preset.device.as_deref()), ("Café", Some("chat")));
        let share = ex.get("share_url").as_str().unwrap();
        assert!(share.contains("submit=1&data=arctis-asm%3A%2F%2Fimport%3Fdata%3D"), "{share}");
        assert!(share.ends_with("&name=Caf%C3%A9"), "{share}");
        // A name leads nowhere else.
        let wrapped = format!(r#"{{"name": "../../../x", "virtualAudioDevice": "mic", "data": {PRESET}}}"#);
        let r = t.call("equalizer.import.file", dict! {"channel" => "game", "filename" => "a", "text" => wrapped});
        assert_eq!(r.unwrap().get("name").as_str(), Some("......x"));
        assert!(!t.config("sonar_presets_community/......x [Mic].json").is_empty());
        let bad = t.call("equalizer.import.file", dict! {"channel" => "game", "filename" => "a", "text" => "{"});
        assert_eq!(bad.unwrap().get("error_key").as_str(), Some("import_invalid_url"));
        assert_eq!(
            t.call("equalizer.sonar.export", dict! {"channel" => "chat", "name" => "none"}),
            Ok(dict! {"ok" => false}.into())
        );
    }

    #[test]
    fn steelseries_links() {
        let mut t = testing::ctx();
        let set = |t: &mut testing::Test, answer: Result<String, String>| {
            Arc::get_mut(&mut t.ctx).unwrap().fetch = Arc::new(move |url, _, _| {
                assert_eq!(url, "https://cdn.example/p");
                answer.clone().map(String::into_bytes)
            });
        };
        let link = |file: &str| {
            let url = links::base64(file.as_bytes());
            dict! {"channel" => "game", "url" => format!(" https://www.steelseries.com/deeplink?url={url} ")}
        };
        let good = || link("https://cdn.example/p");
        set(&mut t, Ok(format!(r#"{{"metadata": {{"name": "Pro"}}, "data": {{"virtualAudioDevice": "chat", "data": {PRESET}}}}}"#)));
        let r = t.call("equalizer.import.link", good());
        assert_eq!(r, Ok(dict! {"ok" => true, "name" => "Pro", "tag" => "[Chat]"}.into()));
        let error = |t: &testing::Test, a| {
            let r = t.call("equalizer.import.link", a).unwrap();
            (r.get("error_key").as_str().unwrap_or_default().to_string(), r.get("detail").clone())
        };
        set(&mut t, Err("timeout: global".into()));
        assert_eq!(error(&t, good()), ("import_download_failed".into(), "@import_timeout".into()));
        set(&mut t, Err("http status: 404".into()));
        assert_eq!(error(&t, good()), ("import_download_failed".into(), "http status: 404".into()));
        assert_eq!(error(&t, link("http://cdn.example/p")).0, "import_invalid_url");
        // Only SteelSeries' own site.
        for url in ["", "https://steelseries.example/?url=aHR0cHM6Ly94", "file:///etc/passwd"] {
            assert_eq!(error(&t, dict! {"url" => url}), ("import_invalid_url".into(), Value::Null));
        }
    }

    #[test]
    fn saving_a_file() {
        let t = testing::ctx();
        let ask = || t.call("equalizer.export.save", dict! {"name" => "a/b", "text" => "{}", "title" => "T"});
        assert_eq!(ask(), Err("no file chooser available".into()));
        t.installed(&["zenity"]);
        let path = t.dir.path().join("out.json");
        t.runner.on("zenity", 0, &format!("{}\n", path.display()));
        assert_eq!(ask().unwrap().get("file").as_str(), Some("out.json"));
        assert_eq!(std::fs::read_to_string(path).unwrap(), "{}");
        assert!(t.runner.commands()[0].contains("/a-b.json --file-filter="));
        t.runner.on("zenity", 1, "");
        assert_eq!(ask(), Ok(dict! {"path" => "", "file" => ""}.into()));

        assert!(t.call("equalizer.open_url", dict! {"url" => "file:///etc/passwd"}).is_err());
        t.call("equalizer.open_url", dict! {"url" => "https://x"}).unwrap();
        assert_eq!(t.spawned(), ["xdg-open https://x"]);
    }

    #[test]
    fn file_addresses() {
        let path = |uri| local_path(uri).map(|p| p.display().to_string());
        assert_eq!(path("file:///home/a%20b/%C3%A9%2").as_deref(), Some("/home/a b/é%2"));
        assert_eq!(path("file://host/x%+1").as_deref(), Some("/x%+1"));
        assert_eq!((path("https://x/y"), path("file://")), (None, None));
    }
}
