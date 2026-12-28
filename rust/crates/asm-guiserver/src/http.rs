//! A small blocking HTTP/1.1 server for one local client: a thread per
//! connection, a limit on their number, and time limits on what a client may
//! keep one waiting for.

use std::fs::File;
use std::io::{self, BufRead, BufReader, ErrorKind, Read, Seek, SeekFrom, Write};
use std::net::{Shutdown, TcpListener, TcpStream};
use std::path::Path;
use std::sync::Arc;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

const MAX_HEAD: usize = 64 << 10;
pub(crate) const MAX_BODY: u64 = 64 << 20;

#[derive(Clone, Copy)]
pub(crate) struct Limits {
    pub connections: usize,
    /// For a request's head, from its first byte.
    pub head: Duration,
    /// For the next piece of a body.
    pub body: Duration,
    /// Between two requests.
    pub idle: Duration,
}

impl Default for Limits {
    fn default() -> Self {
        let s = Duration::from_secs;
        Limits { connections: 64, head: s(10), body: s(30), idle: s(60) }
    }
}

pub(crate) struct Request {
    pub method: String,
    /// Percent-decoded, without the query.
    pub path: String,
    query: String,
    /// Names in lower case.
    headers: Vec<(String, String)>,
    http10: bool,
}

/// `%XX` decoded, and `+` as well for a query. None when it is malformed or
/// not UTF-8.
pub(crate) fn unescape(s: &str, plus: bool) -> Option<String> {
    let mut out = Vec::with_capacity(s.len());
    let mut bytes = s.bytes();
    while let Some(b) = bytes.next() {
        out.push(match b {
            b'%' => {
                let mut digit = || (bytes.next()? as char).to_digit(16);
                (digit()? * 16 + digit()?) as u8
            }
            b'+' if plus => b' ',
            b => b,
        });
    }
    String::from_utf8(out).ok()
}

/// The first value of `key` in a query string.
pub(crate) fn query_value(query: &str, key: &str) -> Option<String> {
    query.split('&').find_map(|pair| {
        let (k, v) = pair.split_once('=').unwrap_or((pair, ""));
        (unescape(k, true)? == key).then(|| unescape(v, true))?
    })
}

impl Request {
    pub fn header(&self, name: &str) -> Option<&str> {
        self.headers.iter().find(|(k, _)| k == name).map(|(_, v)| v.as_str())
    }

    pub fn query(&self, key: &str) -> Option<String> {
        query_value(&self.query, key)
    }

    pub fn cookies(&self, name: &str) -> impl Iterator<Item = &str> {
        let all = self.headers.iter().filter(|(k, _)| k == "cookie").flat_map(|(_, v)| v.split(';'));
        all.filter_map(move |c| c.trim().split_once('=').filter(|(k, _)| *k == name).map(|(_, v)| v))
    }

    fn parse(head: &[u8]) -> Result<Request, u16> {
        let head = std::str::from_utf8(head).map_err(|_| 400u16)?;
        let mut lines = head.split("\r\n");
        let mut words = lines.next().unwrap_or_default().split(' ');
        let (Some(method), Some(target), Some(version), None) =
            (words.next(), words.next(), words.next(), words.next())
        else {
            return Err(400);
        };
        if !matches!(version, "HTTP/1.1" | "HTTP/1.0") {
            return Err(505);
        }
        let headers = lines
            .map(|l| {
                let (k, v) = l.split_once(':')?;
                let sane = !k.is_empty() && !k.contains([' ', '\t']);
                sane.then(|| (k.to_ascii_lowercase(), v.trim().to_string()))
            })
            .collect::<Option<Vec<_>>>()
            .ok_or(400u16)?;
        let (path, query) = target.split_once('?').unwrap_or((target, ""));
        let path = unescape(path, false).filter(|p| p.starts_with('/') && !p.contains('\0')).ok_or(400u16)?;
        Ok(Request {
            method: method.into(), path, query: query.into(), headers, http10: version == "HTTP/1.0",
        })
    }

    /// The length of the body. Lengths are what this client sends.
    fn body_len(&self) -> Result<u64, u16> {
        if self.header("transfer-encoding").is_some() {
            return Err(501);
        }
        let mut lengths = self.headers.iter().filter(|(k, _)| k == "content-length").map(|(_, v)| v);
        match (lengths.next(), lengths.next()) {
            (None, _) => Ok(0),
            (Some(l), None) if l.bytes().all(|b| b.is_ascii_digit()) => l.parse().map_err(|_| 400),
            _ => Err(400),
        }
    }
}

/// One request and the way to answer it.
pub(crate) struct Exchange<'a> {
    pub req: Request,
    reader: &'a mut BufReader<TcpStream>,
    body_left: u64,
    body_timeout: Duration,
    /// Sent with the answer.
    pub extra: Vec<(&'static str, String)>,
    keep: bool,
}

pub(crate) enum BodyError {
    TooLarge,
    Broken(io::Error),
}

fn reason(status: u16) -> &'static str {
    match status {
        200 => "OK",
        206 => "Partial Content",
        301 => "Moved Permanently",
        304 => "Not Modified",
        400 => "Bad Request",
        403 => "Forbidden",
        404 => "Not Found",
        416 => "Requested Range Not Satisfiable",
        431 => "Request Header Fields Too Large",
        500 => "Internal Server Error",
        501 => "Not Implemented",
        503 => "Service Unavailable",
        505 => "HTTP Version Not Supported",
        _ => "",
    }
}

impl Exchange<'_> {
    pub fn body(&mut self) -> Result<Vec<u8>, BodyError> {
        if self.body_left > MAX_BODY {
            return Err(BodyError::TooLarge);
        }
        let stream = self.reader.get_ref();
        let prepared = stream.set_read_timeout(Some(self.body_timeout)).and_then(|()| {
            let waits = self.req.header("expect").is_some_and(|e| e.eq_ignore_ascii_case("100-continue"));
            if waits { (&mut &*stream).write_all(b"HTTP/1.1 100 Continue\r\n\r\n") } else { Ok(()) }
        });
        prepared.map_err(BodyError::Broken)?;
        // Grows with what arrives, not with what was announced.
        let mut body = Vec::new();
        let got = self.reader.by_ref().take(self.body_left).read_to_end(&mut body);
        got.map_err(BodyError::Broken)?;
        if (body.len() as u64) < self.body_left {
            return Err(BodyError::Broken(ErrorKind::UnexpectedEof.into()));
        }
        self.body_left = 0;
        Ok(body)
    }

    fn head(&mut self, status: u16, headers: &[(&str, &str)], length: Option<u64>) -> io::Result<()> {
        // What was not read of the body is in the way of the next request.
        self.keep &= self.body_left == 0 && length.is_some();
        let mut head = format!("HTTP/1.1 {status} {}\r\n", reason(status));
        let own = self.extra.iter().map(|(k, v)| (*k, v.as_str()));
        for (k, v) in headers.iter().copied().chain(own) {
            head += &format!("{k}: {v}\r\n");
        }
        // A 304 has no body, and its length would be taken for the file's.
        if let Some(n) = length.filter(|_| status != 304) {
            head += &format!("Content-Length: {n}\r\n");
        }
        if !self.keep {
            head += "Connection: close\r\n";
        }
        head += "\r\n";
        self.reader.get_mut().write_all(head.as_bytes())
    }

    fn is_head(&self) -> bool {
        self.req.method == "HEAD"
    }

    pub fn send(&mut self, status: u16, headers: &[(&str, &str)], body: &[u8]) -> io::Result<()> {
        self.head(status, headers, Some(body.len() as u64))?;
        if self.is_head() { Ok(()) } else { self.reader.get_mut().write_all(body) }
    }

    /// A message as plain text.
    pub fn text(&mut self, status: u16, message: &str) -> io::Result<()> {
        let headers =
            [("Content-Type", "text/plain; charset=utf-8"), ("X-Content-Type-Options", "nosniff")];
        self.send(status, &headers, format!("{message}\n").as_bytes())
    }

    pub fn not_found(&mut self) -> io::Result<()> {
        self.text(404, "404 page not found")
    }

    /// The connection itself, after the head of an answer without an end.
    pub fn stream(&mut self, headers: &[(&str, &str)]) -> io::Result<&TcpStream> {
        self.head(200, headers, None)?;
        Ok(self.reader.get_ref())
    }

    /// The part of `total` bytes to send, after the head for it was sent;
    /// None when the answer is complete.
    fn content(
        &mut self, total: u64, mime: &str, headers: &[(&str, &str)], modified: Option<&str>,
    ) -> io::Result<Option<(u64, u64)>> {
        let mut headers = headers.to_vec();
        if let Some(m) = modified {
            headers.push(("Last-Modified", m));
            if self.req.header("if-modified-since") == Some(m) {
                self.head(304, &headers, Some(0))?;
                return Ok(None);
            }
        }
        headers.extend([("Content-Type", mime), ("Accept-Ranges", "bytes")]);
        let current = self.req.header("if-range").is_none_or(|v| Some(v) == modified);
        let range = self.req.header("range").filter(|_| current).map_or(Range::All, |r| parse_range(r, total));
        let (status, start, end) = match range {
            Range::All => (200, 0, total),
            Range::Part(start, end) => (206, start, end),
            Range::Outside => {
                self.extra.push(("Content-Range", format!("bytes */{total}")));
                self.text(416, "invalid range: failed to overlap")?;
                return Ok(None);
            }
        };
        let shown;
        if status == 206 {
            shown = format!("bytes {start}-{}/{total}", end - 1);
            headers.push(("Content-Range", &shown));
        }
        self.head(status, &headers, Some(end - start))?;
        Ok((!self.is_head()).then_some((start, end)))
    }

    pub fn bytes(&mut self, name: &str, data: &[u8]) -> io::Result<()> {
        let Some((start, end)) = self.content(data.len() as u64, mime(name), &[], None)? else {
            return Ok(());
        };
        let part = data.get(start as usize..end as usize).unwrap_or_default();
        self.reader.get_mut().write_all(part)
    }

    /// Sends a regular file, or a 404.
    pub fn file(&mut self, path: &Path, mime: &str, headers: &[(&str, &str)]) -> io::Result<()> {
        let opened = File::open(path).and_then(|f| f.metadata().map(|m| (f, m)));
        let Some((mut file, meta)) = opened.ok().filter(|(_, m)| m.is_file()) else {
            return self.not_found();
        };
        let modified = meta.modified().ok().map(http_date);
        let Some((start, end)) = self.content(meta.len(), mime, headers, modified.as_deref())? else {
            return Ok(());
        };
        file.seek(SeekFrom::Start(start))?;
        let sent = io::copy(&mut file.take(end - start), self.reader.get_mut())?;
        // It became shorter meanwhile: the length announced cannot be met.
        if sent < end - start { Err(ErrorKind::UnexpectedEof.into()) } else { Ok(()) }
    }
}

#[derive(Debug, PartialEq)]
enum Range {
    All,
    /// From the first number to before the second.
    Part(u64, u64),
    Outside,
}

/// The one range asked for. Several at once, which no player asks for, get
/// the whole file.
fn parse_range(header: &str, total: u64) -> Range {
    let Some(spec) = header.strip_prefix("bytes=").map(str::trim) else { return Range::Outside };
    if spec.contains(',') {
        return Range::All;
    }
    let number = |s: &str| {
        let s = s.trim();
        s.bytes().all(|b| b.is_ascii_digit()).then(|| s.parse::<u64>().ok()).flatten()
    };
    let Some((first, last)) = spec.split_once('-') else { return Range::Outside };
    let (start, end) = match (number(first), number(last)) {
        (None, Some(n)) if first.trim().is_empty() && n > 0 => (total.saturating_sub(n), total),
        (Some(start), None) if last.trim().is_empty() => (start, total),
        (Some(start), Some(last)) if last >= start => (start, last.saturating_add(1).min(total)),
        _ => return Range::Outside,
    };
    if start < end { Range::Part(start, end) } else { Range::Outside }
}

pub(crate) fn mime(name: &str) -> &'static str {
    match name.rsplit_once('.').map(|(_, ext)| ext.to_ascii_lowercase()).as_deref() {
        Some("html") => "text/html; charset=utf-8",
        Some("js") => "text/javascript; charset=utf-8",
        Some("css") => "text/css; charset=utf-8",
        Some("json") => "application/json",
        Some("svg") => "image/svg+xml",
        Some("png") => "image/png",
        Some("jpg" | "jpeg") => "image/jpeg",
        Some("gif") => "image/gif",
        Some("webp") => "image/webp",
        Some("ico") => "image/vnd.microsoft.icon",
        _ => "application/octet-stream",
    }
}

/// `Sun, 06 Nov 1994 08:49:37 GMT`
pub(crate) fn http_date(t: SystemTime) -> String {
    let secs = t.duration_since(UNIX_EPOCH).map_or(0, |d| d.as_secs()) as i64;
    let (days, time) = (secs / 86400, secs % 86400);
    // Civil date from days, in years that begin in March.
    let z = days + 719_468;
    let (era, doe) = (z / 146_097, z % 146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = (mp + 2) % 12;
    let year = yoe + era * 400 + i64::from(month < 2);
    const DAYS: [&str; 7] = ["Thu", "Fri", "Sat", "Sun", "Mon", "Tue", "Wed"];
    const MONTHS: [&str; 12] =
        ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
    format!(
        "{}, {day:02} {} {year:04} {:02}:{:02}:{:02} GMT",
        DAYS[(days % 7) as usize], MONTHS[month as usize], time / 3600, time / 60 % 60, time % 60
    )
}

/// Reads a request's head. None when the client is done with the connection.
fn read_head(reader: &mut BufReader<TcpStream>, limits: &Limits) -> io::Result<Option<Result<Vec<u8>, u16>>> {
    reader.get_ref().set_read_timeout(Some(limits.idle))?;
    match reader.fill_buf() {
        Ok([]) => return Ok(None),
        Err(e) if matches!(e.kind(), ErrorKind::WouldBlock | ErrorKind::TimedOut) => return Ok(None),
        r => r?,
    };
    let deadline = Instant::now() + limits.head;
    let mut head = Vec::new();
    loop {
        let left = deadline.saturating_duration_since(Instant::now());
        if left.is_zero() {
            return Err(ErrorKind::TimedOut.into());
        }
        reader.get_ref().set_read_timeout(Some(left))?;
        let chunk = reader.fill_buf()?;
        if chunk.is_empty() {
            return Err(ErrorKind::UnexpectedEof.into());
        }
        // The end may be split over two reads.
        let from = head.len().saturating_sub(3);
        let before = head.len();
        let taken = chunk.len();
        head.extend_from_slice(chunk);
        if let Some(at) = head[from..].windows(4).position(|w| w == b"\r\n\r\n") {
            let end = from + at;
            reader.consume(end + 4 - before);
            head.truncate(end);
            return Ok(Some(Ok(head)));
        }
        reader.consume(taken);
        if head.len() > MAX_HEAD {
            return Ok(Some(Err(431)));
        }
    }
}

pub(crate) type Handler = dyn Fn(&mut Exchange) -> io::Result<()> + Send + Sync;

fn serve(stream: TcpStream, limits: &Limits, handler: &Handler) -> io::Result<()> {
    stream.set_nodelay(true)?;
    let mut reader = BufReader::new(stream);
    while let Some(head) = read_head(&mut reader, limits)? {
        let request = head.and_then(|h| Request::parse(&h)).and_then(|r| Ok((r.body_len()?, r)));
        let (body_left, req) = match request {
            Ok(r) => r,
            Err(status) => {
                let why = reason(status);
                let answer = format!(
                    "HTTP/1.1 {status} {why}\r\nContent-Type: text/plain; charset=utf-8\r\n\
                     Content-Length: {}\r\nConnection: close\r\n\r\n{status} {why}",
                    why.len() + 4
                );
                reader.get_mut().write_all(answer.as_bytes())?;
                break;
            }
        };
        let keep = !req.http10 && !req.header("connection").is_some_and(|c| c.eq_ignore_ascii_case("close"));
        let mut ex = Exchange {
            req, reader: &mut reader, body_left, body_timeout: limits.body, extra: Vec::new(), keep,
        };
        handler(&mut ex)?;
        if !ex.keep {
            break;
        }
    }
    // Closing with something unread would take the answer back.
    let _ = reader.get_ref().shutdown(Shutdown::Write);
    reader.get_ref().set_read_timeout(Some(Duration::from_secs(1)))?;
    let _ = io::copy(&mut reader.take(1 << 20), &mut io::sink());
    Ok(())
}

/// Counts a connection for as long as it lives.
struct Slot(Arc<AtomicUsize>);

impl Drop for Slot {
    fn drop(&mut self) {
        self.0.fetch_sub(1, Ordering::Relaxed);
    }
}

/// Answers `listener`'s connections for ever. `open` counts them.
pub(crate) fn run(listener: TcpListener, limits: Limits, open: Arc<AtomicUsize>, handler: Arc<Handler>) {
    for stream in listener.incoming() {
        let mut stream = match stream {
            Ok(s) => s,
            Err(e) => {
                log::warn!("gui server: {e}");
                std::thread::sleep(Duration::from_millis(100));
                continue;
            }
        };
        let slot = Slot(open.clone());
        if open.fetch_add(1, Ordering::Relaxed) >= limits.connections {
            let _ = stream.write_all(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n");
            continue;
        }
        let handler = handler.clone();
        let started = std::thread::Builder::new().name("gui-http".into()).spawn(move || {
            let _slot = slot;
            // The client going away is no news.
            if let Err(e) = serve(stream, &limits, handler.as_ref()) {
                log::debug!("gui connection: {e}");
            }
        });
        if let Err(e) = started {
            log::warn!("gui server: {e}");
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn dates() {
        let at = |s| http_date(UNIX_EPOCH + Duration::from_secs(s));
        assert_eq!(at(784_111_777), "Sun, 06 Nov 1994 08:49:37 GMT");
        assert_eq!(at(0), "Thu, 01 Jan 1970 00:00:00 GMT");
        assert_eq!(at(951_782_400), "Tue, 29 Feb 2000 00:00:00 GMT");
        assert_eq!(at(1_735_689_599), "Tue, 31 Dec 2024 23:59:59 GMT");
    }

    #[test]
    fn ranges() {
        use Range::*;
        for (header, want) in [
            ("bytes=0-", Part(0, 10)),
            ("bytes=2-4", Part(2, 5)),
            ("bytes=9-99", Part(9, 10)),
            ("bytes=-3", Part(7, 10)),
            ("bytes=-30", Part(0, 10)),
            ("bytes=10-", Outside),
            ("bytes=5-4", Outside),
            ("bytes=-0", Outside),
            ("bytes=-", Outside),
            ("bytes=a-b", Outside),
            ("bytes=+1-2", Outside),
            ("bytes=0-18446744073709551615", Part(0, 10)),
            ("bytes=99999999999999999999999-", Outside),
            ("items=0-1", Outside),
            ("bytes=0-1,3-4", All),
        ] {
            assert_eq!(parse_range(header, 10), want, "{header}");
        }
        assert_eq!(parse_range("bytes=0-", 0), Outside);
    }

    #[test]
    fn escapes() {
        assert_eq!(unescape("a%2Fb+c", false).as_deref(), Some("a/b+c"));
        assert_eq!(unescape("a+b%C3%A9", true).as_deref(), Some("a bé"));
        for bad in ["%", "%4", "%zz", "%ff", "%+1"] {
            assert_eq!(unescape(bad, false), None, "{bad}");
        }
        assert_eq!(query_value("x=1&path=%2Ftmp%2Fa%20b&path=2", "path").as_deref(), Some("/tmp/a b"));
        assert_eq!(query_value("t", "t").as_deref(), Some(""));
        assert_eq!(query_value("tt=1", "t"), None);
    }

    #[test]
    fn heads() {
        let parse = |s: &str| Request::parse(s.as_bytes());
        let r = parse("GET /a%20b?c=d HTTP/1.1\r\nHost: x\r\nCookie: a=1; asm=2").ok().unwrap();
        assert_eq!((r.path.as_str(), r.header("host")), ("/a b", Some("x")));
        assert_eq!(r.cookies("asm").collect::<Vec<_>>(), ["2"]);
        for bad in ["", "GET", "GET / HTTP/2", "GET  / HTTP/1.1", "GET x HTTP/1.1", "GET /%00 HTTP/1.1",
            "GET / HTTP/1.1\r\nno colon", "GET / HTTP/1.1\r\nBad Name: 1"]
        {
            assert!(parse(bad).is_err(), "{bad:?}");
        }
        let len = |h: &str| parse(&format!("POST / HTTP/1.1\r\n{h}")).ok().unwrap().body_len();
        assert_eq!(len("Content-Length: 12"), Ok(12));
        assert_eq!(len("Content-Length: +12"), Err(400));
        assert_eq!(len("Content-Length: 99999999999999999999999"), Err(400));
        assert_eq!(len("Content-Length: 1\r\nContent-Length: 2"), Err(400));
        assert_eq!(len("Transfer-Encoding: chunked"), Err(501));
    }
}
