//! Embeds the front end: a table of every file under `gui/web`.

use std::fmt::Write;
use std::path::{Path, PathBuf};

fn files(dir: &Path, out: &mut Vec<PathBuf>) {
    println!("cargo:rerun-if-changed={}", dir.display());
    let entries = std::fs::read_dir(dir).unwrap_or_else(|e| panic!("{}: {e}", dir.display()));
    for entry in entries {
        let path = entry.expect("a readable directory").path();
        let hidden = path.file_name().is_some_and(|n| n.to_string_lossy().starts_with(['.', '_']));
        match (hidden, path.is_dir()) {
            (true, _) => {}
            (false, true) => files(&path, out),
            (false, false) => out.push(path),
        }
    }
}

fn main() {
    let var = |k| std::env::var(k).expect("set by cargo");
    let web = Path::new(&var("CARGO_MANIFEST_DIR")).join("../../../go/internal/gui/web");
    let web = web.canonicalize().expect("the front end's sources");
    let mut found = Vec::new();
    files(&web, &mut found);
    let name = |p: &PathBuf| p.strip_prefix(&web).expect("under the directory").to_string_lossy().into_owned();
    found.sort_by_key(name);
    let mut table = String::from("pub(crate) static FILES: &[(&str, &[u8])] = &[\n");
    for path in found {
        println!("cargo:rerun-if-changed={}", path.display());
        writeln!(table, "    ({:?}, include_bytes!({:?})),", name(&path), path.to_string_lossy()).expect("a string");
    }
    table.push_str("];\n");
    std::fs::write(Path::new(&var("OUT_DIR")).join("web.rs"), table).expect("a writable OUT_DIR");
}
