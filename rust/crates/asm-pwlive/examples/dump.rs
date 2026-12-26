//! Prints the live graph like pw-dump, for comparing the two.
fn main() {
    let live = asm_pwlive::Live::start();
    live.wait_connected(std::time::Duration::from_secs(3));
    let t = std::time::Instant::now();
    let d = live.dump().expect("no PipeWire");
    eprintln!("dump in {:?}", t.elapsed());
    let l: Vec<_> = d.iter().map(|o| (**o).clone()).collect();
    println!("{}", asm_base::Value::List(l).dumps());
}
