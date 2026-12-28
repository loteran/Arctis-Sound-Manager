//! `moves <own|pactl> <count>`: moves the first playback stream between the
//! first two sinks and counts the moves that did not happen. Run it in
//! tools/sandbox.sh.
use asm_base::{Cmd, ExecRunner, Runner, Value};
use asm_pulselive::{Kind, PulseRunner};
use std::{sync::Arc, time::Duration, time::Instant};
fn main() {
    let args: Vec<String> = std::env::args().collect();
    let own = PulseRunner::new(Arc::new(ExecRunner));
    let runner: &dyn Runner = if args[1] == "own" { &own } else { &ExecRunner };
    let idx = |v: &Value| v.get("index").as_i64().unwrap();
    let list = |k| match own.query(k) {
        Some(Value::List(l)) => l,
        _ => panic!("no server"),
    };
    let sinks: Vec<i64> = list(Kind::Sinks).iter().map(idx).collect();
    let n: usize = args[2].parse().unwrap();
    let (mut lost, mut worst, mut sum) = (0, Duration::ZERO, Duration::ZERO);
    for i in 0..n {
        let s = idx(&list(Kind::SinkInputs)[0]);
        let to = sinks[i % 2];
        let t = Instant::now();
        let o = runner.run(&Cmd::new(&["pactl", "move-sink-input", &s.to_string(), &to.to_string()])).unwrap();
        assert_eq!(o.code, 0, "{}", o.err());
        worst = worst.max(t.elapsed());
        sum += t.elapsed();
        std::thread::sleep(Duration::from_millis(60));
        lost += (list(Kind::SinkInputs)[0].get("sink").as_i64() != Some(to)) as u32;
    }
    println!("{}: {lost} of {n} lost, mean {:?}, worst {worst:?}", args[1], sum / n as u32);
}
