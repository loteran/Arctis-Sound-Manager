//! `query <kind>`: pactl's JSON, for comparing the two.
use asm_base::{Cmd, ExecRunner, Runner};
fn main() {
    let r = asm_pulselive::PulseRunner::new(std::sync::Arc::new(ExecRunner));
    let kind = std::env::args().nth(1).expect("kind");
    let argv: &[&str] =
        if kind == "info" { &["pactl", "--format=json", "info"] } else { &["pactl", "--format=json", "list", &kind] };
    r.run(&Cmd::new(argv)).unwrap();
    let t = std::time::Instant::now();
    let o = r.run(&Cmd::new(argv)).unwrap();
    eprintln!("{kind}: {:?}", t.elapsed());
    println!("{}", o.out());
}
