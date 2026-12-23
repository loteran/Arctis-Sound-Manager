//! asm-cli: udev rules, desktop entries, channel volumes, the state of the
//! headset, and tools for bug reports.

mod args;
mod bus;
mod cli;
mod desktop;
mod diagnose;
mod eq;
mod help;
mod probe;
mod rules;
mod spec;
mod status;
#[cfg(test)]
mod tests;
mod udev;
mod usb;
mod volume;

fn main() {
    std::process::exit(cli::Cli::real().run());
}
