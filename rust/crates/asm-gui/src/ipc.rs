//! One GUI per session: a Unix socket at `$TMPDIR/ArctisManagerGui`. A launch
//! writes one command and the running instance answers `ok` once it has read
//! it. The Python, Go and Rust GUIs speak it alike.

use std::io::{ErrorKind, Read, Write};
use std::os::fd::AsRawFd;
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::{Path, PathBuf};
use std::time::Duration;

const REPLY: Duration = Duration::from_secs(5);

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Command {
    /// Open the window.
    Show,
    /// Only make sure a GUI is running (autostart).
    Alive,
    /// Open the window and import an `arctis-asm://` link.
    Url(String),
    /// Exec the code now on disk.
    Restart,
}

impl Command {
    /// What a launch with these arguments asks for.
    pub fn from_launch(systray: bool, url: &str) -> Command {
        match (url, systray) {
            ("", true) => Command::Alive,
            ("", false) => Command::Show,
            (url, _) => Command::Url(url.to_string()),
        }
    }

    fn encode(&self) -> String {
        match self {
            Command::Show => "show".into(),
            Command::Alive => "alive".into(),
            Command::Restart => "restart".into(),
            Command::Url(u) => format!("url:{u}"),
        }
    }

    fn decode(text: &str) -> Option<Command> {
        match text {
            "show" => Some(Command::Show),
            "alive" => Some(Command::Alive),
            "restart" => Some(Command::Restart),
            _ => text.strip_prefix("url:").map(|u| Command::Url(u.to_string())),
        }
    }
}

pub fn socket_path() -> PathBuf {
    std::env::temp_dir().join("ArctisManagerGui")
}

/// Gives the command to the running instance; false when there is none.
pub fn send(path: &Path, cmd: &Command) -> bool {
    // Refused at once without a listener. It blocks only while a listener
    // that has stopped accepting has a full backlog.
    let Ok(mut s) = UnixStream::connect(path) else { return false };
    let _ = s.set_write_timeout(Some(REPLY));
    let _ = s.set_read_timeout(Some(REPLY));
    if s.write_all(cmd.encode().as_bytes()).is_err() {
        return false;
    }
    let _ = s.read(&mut [0; 16]);
    true
}

/// The claimed socket.
pub struct Listener {
    socket: UnixListener,
    path: PathBuf,
}

/// Becomes the session's instance. Ok(None): another one is, and took `cmd`.
pub fn claim(path: &Path, cmd: &Command) -> std::io::Result<Option<Listener>> {
    let bind = || UnixListener::bind(path);
    let socket = match bind() {
        Err(e) if e.kind() == ErrorKind::AddrInUse => {
            if send(path, cmd) {
                return Ok(None);
            }
            // Left behind by an instance that was killed.
            std::fs::remove_file(path)?;
            bind()?
        }
        r => r?,
    };
    Ok(Some(Listener { socket, path: path.to_path_buf() }))
}

impl Listener {
    /// Answers launches until [`Listener::close`].
    pub fn serve(&self, mut handle: impl FnMut(Command)) {
        while let Ok((mut c, _)) = self.socket.accept() {
            let limit = Some(Duration::from_millis(300));
            let _ = c.set_read_timeout(limit);
            let _ = c.set_write_timeout(limit);
            let mut buf = vec![0; 64 << 10];
            let n = c.read(&mut buf).unwrap_or(0);
            let _ = c.write_all(b"ok");
            drop(c);
            if let Some(cmd) = Command::decode(&String::from_utf8_lossy(&buf[..n])) {
                handle(cmd);
            }
        }
    }

    /// Stops listening and removes the socket.
    pub fn close(&self) {
        let _ = std::fs::remove_file(&self.path);
        // SAFETY: a plain syscall on a descriptor we own; it ends accept().
        unsafe { libc::shutdown(self.socket.as_raw_fd(), libc::SHUT_RDWR) };
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::process::Stdio;
    use std::sync::Arc;
    use std::sync::mpsc::{Receiver, channel};

    fn serving(path: &Path) -> (Arc<Listener>, Receiver<Command>) {
        let l = Arc::new(claim(path, &Command::Show).unwrap().unwrap());
        let (tx, rx) = channel();
        let server = l.clone();
        std::thread::spawn(move || server.serve(|c| tx.send(c).unwrap()));
        (l, rx)
    }

    fn next(rx: &Receiver<Command>) -> Command {
        rx.recv_timeout(Duration::from_secs(5)).unwrap()
    }

    #[test]
    fn hands_over() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("s");
        assert!(!send(&path, &Command::Show));
        let (l, rx) = serving(&path);
        let url = Command::Url("arctis-asm://import?x=1".into());
        for c in [Command::Show, Command::Alive, url, Command::Restart] {
            assert!(send(&path, &c));
            assert_eq!(next(&rx), c);
        }
        // A second instance racing for the socket hands its command over.
        assert!(claim(&path, &Command::Alive).unwrap().is_none());
        assert_eq!(next(&rx), Command::Alive);
        l.close();
        assert!(!path.exists());
        assert!(rx.recv_timeout(Duration::from_secs(5)).is_err(), "serve() has not ended");
    }

    #[test]
    fn takes_over_a_dead_socket() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("s");
        let dead = UnixListener::bind(&path).unwrap();
        // Dropping it is not enough: a child another test is just starting
        // may have a copy.
        unsafe { libc::shutdown(dead.as_raw_fd(), libc::SHUT_RDWR) };
        drop(dead);
        let (_l, rx) = serving(&path);
        assert!(send(&path, &Command::Show));
        assert_eq!(next(&rx), Command::Show);
    }

    #[test]
    fn launch_command() {
        assert_eq!(Command::from_launch(false, "").encode(), "show");
        assert_eq!(Command::from_launch(true, "").encode(), "alive");
        assert_eq!(Command::from_launch(true, "arctis-asm://x").encode(), "url:arctis-asm://x");
    }

    /// The Python GUI's own sender and receiver against ours, both ways.
    #[test]
    fn speaks_with_python() {
        let Some(py) = crate::testutil::python("PySide6.QtNetwork") else { return };
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("ArctisManagerGui");
        let peer = |args: &[&str]| {
            let mut c = py.script("internal/gui/app/testdata/ipc_peer.py", dir.path());
            c.args(args).env("TMPDIR", dir.path());
            c
        };
        let (l, rx) = serving(&path);
        for (args, want) in [
            (&["restart"][..], Command::Restart),
            (
                &["handoff", "url:arctis-asm://preset/abc"],
                Command::Url("arctis-asm://preset/abc".into()),
            ),
        ] {
            let out = peer(args).output().unwrap();
            assert_eq!(out.stdout, b"1\n", "{}", String::from_utf8_lossy(&out.stderr));
            assert_eq!(next(&rx), want);
        }
        l.close();

        let mut server = peer(&["serve"]).stdout(Stdio::piped()).spawn().unwrap();
        let mut out = std::io::BufReader::new(server.stdout.take().unwrap());
        let mut line = || {
            let mut s = String::new();
            std::io::BufRead::read_line(&mut out, &mut s).unwrap();
            s
        };
        assert_eq!(line(), "listening\n");
        assert!(send(&path, &Command::Show));
        assert_eq!(line(), "show\n");
        server.wait().unwrap();
    }
}
