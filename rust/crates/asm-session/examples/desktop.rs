//! Prints what the real buses answer.
fn main() {
    let d = asm_session::DesktopSession::new(asm_session::DBusCaller::default());
    println!("playing {:?}, away {}", d.now_playing(), d.user_away());
}
