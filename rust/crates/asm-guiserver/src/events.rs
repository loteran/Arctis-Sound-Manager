//! Events for the open pages, as server-sent events.

use crate::http::Exchange;
use crate::lock;
use asm_base::Value;
use std::collections::VecDeque;
use std::io::{self, ErrorKind, Read, Write};
use std::os::fd::AsRawFd;
use std::os::unix::net::UnixStream;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

const PING_EVERY: Duration = Duration::from_secs(20);
/// What a page may fall behind before it misses events.
const BACKLOG: usize = 64;

struct Subscriber {
    waiting: Mutex<VecDeque<Arc<str>>>,
    /// Written to when something waits.
    bell: UnixStream,
}

#[derive(Default)]
pub(crate) struct Hub {
    subscribers: Mutex<Vec<Arc<Subscriber>>>,
}

impl Hub {
    /// Sends an event to every open page.
    pub fn publish(&self, name: &str, data: impl Into<Value>) {
        let subscribers = lock(&self.subscribers).clone();
        if subscribers.is_empty() {
            return;
        }
        let text: Arc<str> = format!("event: {name}\ndata: {}\n\n", data.into().dumps_js()).into();
        for s in subscribers {
            let mut waiting = lock(&s.waiting);
            if waiting.len() < BACKLOG {
                waiting.push_back(text.clone());
                // Full means it has rung often enough.
                let _ = (&s.bell).write(&[0]);
            }
        }
    }

    /// Sends events until the page goes away.
    pub fn serve(&self, ex: &mut Exchange) -> io::Result<()> {
        let (bell, ear) = UnixStream::pair()?;
        bell.set_nonblocking(true)?;
        ear.set_nonblocking(true)?;
        let headers = [("Content-Type", "text/event-stream"), ("Cache-Control", "no-cache")];
        let page = ex.stream(&headers)?;
        // A page that reads nothing for this long is not there any more.
        page.set_write_timeout(Some(Duration::from_secs(30)))?;
        let me = Arc::new(Subscriber { waiting: Mutex::default(), bell });
        lock(&self.subscribers).push(me.clone());
        let result = send(page, &me, &ear);
        lock(&self.subscribers).retain(|s| !Arc::ptr_eq(s, &me));
        result
    }
}

fn send(mut page: &std::net::TcpStream, me: &Subscriber, mut ear: &UnixStream) -> io::Result<()> {
    page.write_all(b": hello\n\n")?;
    let mut ping = Instant::now() + PING_EVERY;
    loop {
        let (gone, rung) = wait(page, ear, ping.saturating_duration_since(Instant::now()))?;
        if gone {
            // The page never sends anything: this is its end.
            return Ok(());
        }
        if rung {
            let _ = ear.read(&mut [0; BACKLOG]);
            loop {
                let Some(text) = lock(&me.waiting).pop_front() else { break };
                page.write_all(text.as_bytes())?;
            }
        }
        if Instant::now() >= ping {
            page.write_all(b": ping\n\n")?;
            ping = Instant::now() + PING_EVERY;
        }
    }
}

/// Waits until one of the two can be read.
fn wait(page: &impl AsRawFd, ear: &impl AsRawFd, timeout: Duration) -> io::Result<(bool, bool)> {
    let fd = |fd| libc::pollfd { fd, events: libc::POLLIN, revents: 0 };
    let mut fds = [fd(page.as_raw_fd()), fd(ear.as_raw_fd())];
    // SAFETY: two valid entries, whose descriptors the references keep open.
    let n = unsafe { libc::poll(fds.as_mut_ptr(), 2, timeout.as_millis() as i32 + 1) };
    if n < 0 {
        let e = io::Error::last_os_error();
        return if e.kind() == ErrorKind::Interrupted { Ok((false, false)) } else { Err(e) };
    }
    Ok((fds[0].revents != 0, fds[1].revents != 0))
}
