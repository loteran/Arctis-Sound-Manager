//! asm-diag-dinit: a read-only report about ASM on a system with dinit. It
//! takes no options.

fn main() {
    let result = asm_diagdinit::System::real().report(&mut std::io::stdout().lock());
    // Nobody reads on: not worth a word.
    if result.is_err() {
        std::process::exit(1);
    }
}
