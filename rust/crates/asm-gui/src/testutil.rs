//! What the tests share: the Python GUI as a reference, and pixels.

#[cfg(target_os = "linux")]
use gtk::cairo::{Format, ImageSurface};
use std::path::{Path, PathBuf};
use std::process::Command;

pub fn repo() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).ancestors().nth(3).unwrap().to_path_buf()
}

pub struct Python {
    exe: PathBuf,
    pub go: PathBuf,
    src: PathBuf,
}

/// The Python GUI on the system's Python, or on the first `.venv` above
/// here that has `modules`.
pub fn python(modules: &str) -> Option<Python> {
    let (go, src) = (repo().join("go"), repo().join("src"));
    let venvs = go.ancestors().map(|d| d.join(".venv/bin/python")).filter(|p| p.exists());
    let exe = std::iter::once(PathBuf::from("python3")).chain(venvs).find(|exe| {
        let import = Command::new(exe).args(["-Bc", &format!("import {modules}")]).output();
        import.is_ok_and(|o| o.status.success())
    });
    if exe.is_none() || !src.join("arctis_sound_manager").is_dir() {
        eprintln!("skipped: no Python GUI with {modules}");
        return None;
    }
    Some(Python { exe: exe?, go, src })
}

impl Python {
    /// A script of the Go tree, offscreen and with `home` as its HOME.
    pub fn script(&self, path: &str, home: &Path) -> Command {
        let mut cmd = Command::new(&self.exe);
        cmd.arg(self.go.join(path))
            .env("HOME", home)
            .env("XDG_CONFIG_HOME", home.join(".config"))
            .env("QT_QPA_PLATFORM", "offscreen")
            .env("PYTHONPATH", &self.src)
            .env("PYTHONDONTWRITEBYTECODE", "1")
            .env("LANG", "en_US.UTF-8")
            // Without an address, or with a display, a bus would be found.
            .env("DBUS_SESSION_BUS_ADDRESS", "unix:path=/nonexistent")
            .env_remove("DISPLAY")
            .env_remove("WAYLAND_DISPLAY");
        cmd
    }
}

/// An image's premultiplied `[a, r, g, b]` pixels.
#[cfg(target_os = "linux")]
pub struct Pixels {
    pub w: usize,
    pub h: usize,
    px: Vec<[u8; 4]>,
}

#[cfg(target_os = "linux")]
impl Pixels {
    pub fn of(mut img: ImageSurface) -> Pixels {
        assert!(matches!(img.format(), Format::ARgb32 | Format::Rgb24));
        let (w, h, stride) = (img.width() as usize, img.height() as usize, img.stride() as usize);
        let opaque = img.format() == Format::Rgb24;
        let data = img.data().unwrap();
        let px = (0..w * h)
            .map(|i| {
                let at = i / w * stride + i % w * 4;
                let mut p = u32::from_ne_bytes(data[at..at + 4].try_into().unwrap()).to_be_bytes();
                if opaque {
                    p[0] = 255;
                }
                p
            })
            .collect();
        Pixels { w, h, px }
    }

    pub fn png(path: &Path) -> Pixels {
        let mut f = std::fs::File::open(path).unwrap_or_else(|e| panic!("{path:?}: {e}"));
        Pixels::of(ImageSurface::create_from_png(&mut f).unwrap())
    }

    pub fn at(&self, x: usize, y: usize) -> [u8; 4] {
        self.px[y * self.w + x]
    }

    /// The mean difference per component.
    pub fn mean_diff(&self, other: &Pixels) -> f64 {
        assert_eq!((self.w, self.h), (other.w, other.h));
        let sum: u64 = self
            .px
            .iter()
            .flatten()
            .zip(other.px.iter().flatten())
            .map(|(a, b)| u64::from(a.abs_diff(*b)))
            .sum();
        sum as f64 / (self.px.len() * 4) as f64
    }
}
