//! What asm-cli can be asked.

use crate::args::{Command, Kind, Opt, Parser, Rest};

const fn flag(names: &'static [&'static str], key: &'static str, help: &'static str) -> Opt {
    Opt { names, key, kind: Kind::Flag, help }
}

const fn option(names: &'static [&'static str], key: &'static str, kind: Kind, help: &'static str) -> Opt {
    Opt { names, key, kind, help }
}

const fn command(name: &'static str, help: &'static str, options: &'static [Opt]) -> Command {
    Command { name, help, parser: Parser { options, rest: Rest::Nothing } }
}

const fn group(name: &'static str, help: &'static str, commands: &'static [Command]) -> Command {
    Command { name, help, parser: Parser { options: &[], rest: Rest::Commands { key: "action", commands } } }
}

const JSON: &str = "--json";

const UDEV: &[Command] = &[
    command(
        "write-rules",
        "Write the udev rules",
        &[
            option(&["--rules-path"], "rules_path", Kind::Path, ""),
            flag(&["--create-directories"], "create_directories", ""),
            flag(&["--force"], "force", ""),
            flag(&["--reload"], "reload", ""),
        ],
    ),
    command(
        "dump-rules",
        "Print udev rules to stdout (for packaging)",
        &[
            option(
                &["--devices-dir"],
                "devices_dir",
                Kind::Path,
                "Path to device YAML directory (defaults to bundled devices)",
            ),
            flag(
                &["--uaccess"],
                "uaccess",
                "Print the 70-steelseries-arctis-uaccess.rules companion file instead",
            ),
        ],
    ),
    command("reload-rules", "Reload the udev rules", &[]),
];

const DESKTOP: &[Command] =
    &[command("write", "Write the desktop entries", &[]), command("remove", "Remove the desktop entries", &[])];

const TOOLS: &[Command] = &[
    command(
        "arctis-devices",
        "List important Arctis device(s) information, like HID interfaces, alternate configs, etc.",
        &[option(&["--vendor-id"], "vendor_id", Kind::Int, "")],
    ),
    command(
        "read-hardware-eq",
        "Read the parametric EQ curve currently stored in the headset (issue #146: Custom EQ sliders move \
         but nothing audible changes)",
        &[flag(&[JSON], "json", "Print the raw JSON reply instead of a table")],
    ),
    command(
        "probe",
        "Ask the headset for its state with read-only queries and save the raw replies (to attach to a \
         GitHub issue)",
        &[option(
            &["--output"],
            "output",
            Kind::Text,
            "Where to save the replies (default: ~/asm-probe.json)",
        )],
    ),
];

const USB: &[Command] = &[
    command(
        "reset",
        "Force a USB reset (USBDEVFS_RESET) on the connected device",
        &[option(&["--vendor-id"], "vendor_id", Kind::AnyInt, "")],
    ),
    command(
        "reenumerate",
        "Force a full unbind/rebind via sysfs authorized (root required)",
        &[option(&["--vendor-id"], "vendor_id", Kind::AnyInt, "")],
    ),
];

const COMMANDS: &[Command] = &[
    group("udev", "UDEV rules", UDEV),
    group("desktop", "Desktop entries management", DESKTOP),
    group("tools", "Reverse engineering tools", TOOLS),
    Command {
        name: "volume",
        help: "Adjust a channel volume — bind this to a key in your desktop settings (e.g. asm-cli volume \
               game +5)",
        parser: Parser {
            options: &[flag(
                &["--list"],
                "list",
                "Show each channel with its current level instead of changing it",
            )],
            rest: Rest::Words {
                key: "args",
                metavar: "CHANNEL ACTION",
                help: "pairs of channel and action: game|chat|media followed by +N, -N, a number, mute, \
                       unmute or toggle. Several pairs may be given, e.g. 'game +5 chat -5'.",
            },
        },
    },
    command(
        "status",
        "Show the headset state (battery, power, mic, channel levels)",
        &[flag(&[JSON], "json", "Print machine-readable JSON (for scripts and status bars)")],
    ),
    group("usb", "USB reset / re-enumeration tools", USB),
    command(
        "diagnose",
        "Dump diagnostic info for bug reports (local-only, nothing is sent).",
        &[option(
            &["--output", "-o"],
            "output",
            Kind::Path,
            "Write the dump to this path instead of stdout.",
        )],
    ),
];

pub static ROOT: Parser =
    Parser { options: &[], rest: Rest::Commands { key: "command", commands: COMMANDS } };
