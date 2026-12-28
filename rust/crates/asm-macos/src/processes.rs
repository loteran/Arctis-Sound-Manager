//! The user's running programs, in place of `/proc`.

use objc2::rc::autoreleasepool;
use objc2_foundation::{NSDictionary, NSString, NSURL};
use std::ffi::{OsStr, c_int, c_void};
use std::os::unix::ffi::OsStrExt;
use std::path::{Path, PathBuf};

/// (pid, executable) of the processes that may be looked at.
pub fn running() -> Vec<(i32, PathBuf)> {
    // SAFETY: asks only for the number of processes.
    let count = unsafe { libc::proc_listallpids(std::ptr::null_mut(), 0) };
    let mut pids = vec![0; usize::try_from(count).unwrap_or(0) + 64];
    let size = c_int::try_from(size_of_val(&pids[..])).unwrap_or(0);
    // SAFETY: `size` is the length of the buffer.
    let count = unsafe { libc::proc_listallpids(pids.as_mut_ptr().cast(), size) };
    pids.truncate(usize::try_from(count).unwrap_or(0));
    pids.sort_unstable();
    pids.into_iter().filter_map(|pid| Some((pid, executable(pid)?))).collect()
}

pub fn executable(pid: i32) -> Option<PathBuf> {
    let mut path = [0u8; libc::PROC_PIDPATHINFO_MAXSIZE as usize];
    // SAFETY: the length given is the buffer's.
    let n = unsafe { libc::proc_pidpath(pid, path.as_mut_ptr().cast(), path.len() as u32) };
    let n = usize::try_from(n).ok().filter(|n| *n > 0)?;
    Some(Path::new(OsStr::from_bytes(path.get(..n)?)).to_path_buf())
}

/// What a process holds.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Usage {
    pub memory_kb: i64,
    pub threads: i64,
    pub files: i64,
}

/// None when the process is not the user's or gone.
pub fn usage(pid: i32) -> Option<Usage> {
    // SAFETY: plain numbers, for which zero is fine.
    let mut task: libc::proc_taskinfo = unsafe { std::mem::zeroed() };
    let size = size_of_val(&task) as c_int;
    let to: *mut c_void = std::ptr::from_mut(&mut task).cast();
    // SAFETY: `size` is the length of `task`.
    if unsafe { libc::proc_pidinfo(pid, libc::PROC_PIDTASKINFO, 0, to, size) } != size {
        return None;
    }
    // Without a buffer this answers with room to spare; the list itself is
    // what is open.
    // SAFETY: no buffer, no length.
    let room = unsafe { libc::proc_pidinfo(pid, libc::PROC_PIDLISTFDS, 0, std::ptr::null_mut(), 0) };
    let mut list = vec![0u8; usize::try_from(room).ok()?];
    // SAFETY: the length given is the buffer's.
    let used = unsafe { libc::proc_pidinfo(pid, libc::PROC_PIDLISTFDS, 0, list.as_mut_ptr().cast(), room) };
    let files = usize::try_from(used).ok()? / size_of::<libc::proc_fdinfo>();
    Some(Usage {
        memory_kb: i64::try_from(task.pti_resident_size / 1024).unwrap_or(i64::MAX),
        threads: i64::from(task.pti_threadnum),
        files: files as i64,
    })
}

/// The outermost .app an executable runs from.
pub fn bundle_of(executable: &Path) -> Option<PathBuf> {
    let path = executable.to_str()?;
    let end = path.find(".app/Contents/MacOS/")?;
    Some(PathBuf::from(&path[..end + 4]))
}

/// From an app's Info.plist; what it does not say is empty.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Bundle {
    pub id: String,
    pub name: String,
    pub category: String,
}

impl Bundle {
    pub fn read(app: &Path) -> Option<Bundle> {
        autoreleasepool(|_| {
            let url = NSURL::from_file_path(app.join("Contents/Info.plist"))?;
            // SAFETY: a property list has only strings for keys.
            let info = unsafe { NSDictionary::<NSString>::dictionaryWithContentsOfURL_error(&url) }.ok()?;
            let text = |key: &str| {
                let value = info.objectForKey(&NSString::from_str(key))?;
                Some(value.downcast_ref::<NSString>()?.to_string()).filter(|v| !v.trim().is_empty())
            };
            let file = || app.file_stem().map(|n| n.to_string_lossy().into_owned());
            Some(Bundle {
                id: text("CFBundleIdentifier").unwrap_or_default(),
                name: text("CFBundleDisplayName").or_else(|| text("CFBundleName")).or_else(file).unwrap_or_default(),
                category: text("LSApplicationCategoryType").unwrap_or_default(),
            })
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn knows_this_process() {
        let me = std::process::id() as i32;
        let exe = running().into_iter().find(|p| p.0 == me).unwrap().1;
        assert_eq!(exe.canonicalize().unwrap(), std::env::current_exe().unwrap().canonicalize().unwrap());
        let now = usage(me).unwrap();
        assert!(now.memory_kb > 0 && now.threads > 0 && now.files >= 3, "{now:?}");
        let _more: Vec<_> = (0..20).map(|_| std::fs::File::open("/dev/null").unwrap()).collect();
        assert!(usage(me).unwrap().files >= now.files + 20);
        assert_eq!(usage(-5), None);
    }

    #[test]
    fn reads_bundles() {
        let exe = Path::new("/Apps/A.app/Contents/MacOS/x/B.app/Contents/MacOS/b");
        assert_eq!(bundle_of(exe).unwrap(), Path::new("/Apps/A.app"));
        assert_eq!(bundle_of(Path::new("/usr/bin/true")), None);
        let dir = tempfile::tempdir().unwrap();
        let app = dir.path().join("Gem é.app");
        assert_eq!(Bundle::read(&app), None);
        std::fs::create_dir_all(app.join("Contents")).unwrap();
        let plist = r#"<?xml version="1.0"?><plist version="1.0"><dict><key>CFBundleIdentifier</key><string>a.b</string>
            <key>CFBundleName</key><integer>3</integer></dict></plist>"#;
        std::fs::write(app.join("Contents/Info.plist"), plist).unwrap();
        assert_eq!(Bundle::read(&app).unwrap(), Bundle { id: "a.b".into(), name: "Gem é".into(), category: String::new() });
    }
}
