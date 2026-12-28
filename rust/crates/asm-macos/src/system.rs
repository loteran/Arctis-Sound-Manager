//! Which macOS this is.

/// `macOS 15.2`
pub fn name() -> String {
    let mut text = [0u8; 32];
    let mut size = text.len();
    // SAFETY: the kernel writes at most `size` bytes to `text`.
    let failed = unsafe {
        libc::sysctlbyname(
            c"kern.osproductversion".as_ptr(),
            text.as_mut_ptr().cast(),
            &mut size,
            std::ptr::null_mut(),
            0,
        )
    };
    let version = text.split(|b| *b == 0).next().filter(|_| failed == 0).unwrap_or_default();
    format!("macOS {}", String::from_utf8_lossy(version)).trim_end().into()
}

#[cfg(test)]
mod tests {
    #[test]
    fn has_a_version() {
        let name = super::name();
        assert!(name.starts_with("macOS 1") || name.starts_with("macOS 2"), "{name}");
    }
}
