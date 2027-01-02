//! File errors as the reports have always shown them.

use asm_base::pyfmt;
use std::io;

fn parts(e: &io::Error) -> Option<(&'static str, i32, String)> {
    let code = e.raw_os_error()?;
    let class = match code {
        libc::ENOENT => "FileNotFoundError",
        libc::EACCES | libc::EPERM => "PermissionError",
        libc::EISDIR => "IsADirectoryError",
        libc::ENOTDIR => "NotADirectoryError",
        libc::EEXIST => "FileExistsError",
        libc::ETIMEDOUT => "TimeoutError",
        _ => "OSError",
    };
    let text = e.to_string();
    let text = text.strip_suffix(&format!(" (os error {code})")).unwrap_or(&text);
    Some((class, code, text.to_string()))
}

/// `FileNotFoundError(2, 'No such file or directory')`
pub fn os_error(e: &io::Error) -> String {
    match parts(e) {
        Some((class, code, text)) => format!("{class}({code}, {})", pyfmt::repr_str(&text)),
        None => format!("OSError({})", pyfmt::repr_str(&e.to_string())),
    }
}

/// `[Errno 2] No such file or directory: '/x'`
pub fn os_error_line(e: &io::Error, path: &str) -> String {
    match parts(e) {
        Some((_, code, text)) => format!("[Errno {code}] {text}: {}", pyfmt::repr_str(path)),
        None => format!("{e}: {}", pyfmt::repr_str(path)),
    }
}

/// `FileNotFoundError: [Errno 2] No such file or directory: '/x'`
pub fn os_error_with_path(e: &io::Error, path: &str) -> String {
    let class = parts(e).map_or("OSError", |(class, ..)| class);
    format!("{class}: {}", os_error_line(e, path))
}
