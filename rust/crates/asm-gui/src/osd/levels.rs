//! The ChatMix level of each channel, followed over one PulseAudio
//! connection that sleeps until a stream changes.

use super::style::{Levels, volume_to_mix};
use libpulse_binding as pulse;
use pulse::callbacks::ListResult;
use pulse::context::introspect::SinkInputInfo;
use pulse::context::subscribe::InterestMaskSet;
use pulse::context::{Context, FlagSet, State};
use pulse::mainloop::standard::{IterateResult, Mainloop};
use pulse::volume::Volume;
use std::cell::{Cell, RefCell};
use std::rc::Rc;
use std::time::Duration;

/// The streams whose volumes the mix sets.
const STREAMS: [(&str, &str); 4] = [
    ("game", "Arctis_Game_sink_out"),
    ("chat", "Arctis_Chat_sink_out"),
    ("media", "Arctis_Media_sink_out"),
    ("aux", "Arctis_Aux_sink_out"),
];

const RECONNECT: Duration = Duration::from_secs(2);

/// Where the lowering while Chat speaks is noted: no part of the mix.
fn ducking() -> f64 {
    asm_pw::ducking_factor(&asm_base::assets::config_dir())
}

/// Reports the levels now and after every change, forever. None stands for a
/// new connection: what follows is not a move of the mix.
pub fn follow(mut on_levels: impl FnMut(Option<Levels>)) -> ! {
    loop {
        if session(&mut on_levels).is_none() {
            log::debug!("ChatMix OSD: no PulseAudio connection");
        }
        std::thread::sleep(RECONNECT);
    }
}

/// One connection, until it ends (always None: it ends by failing).
fn session(on_levels: &mut impl FnMut(Option<Levels>)) -> Option<()> {
    let mut main = Mainloop::new()?;
    let mut ctx = Context::new(&main, "Arctis Sound Manager OSD")?;
    // Never start a PulseAudio daemon next to PipeWire.
    ctx.connect(None, FlagSet::NOAUTOSPAWN, None).ok()?;
    let mut turn = |ctx: &Context| match ctx.get_state() {
        State::Failed | State::Terminated => None,
        _ => match main.iterate(true) {
            IterateResult::Success(_) => Some(()),
            _ => None,
        },
    };
    while ctx.get_state() != State::Ready {
        turn(&ctx)?;
    }
    on_levels(None);

    let changed = Rc::new(Cell::new(true));
    let c = changed.clone();
    ctx.set_subscribe_callback(Some(Box::new(move |_, _, _| c.set(true))));
    ctx.subscribe(InterestMaskSet::SINK_INPUT, |_| {});
    let answer: Rc<RefCell<(Levels, bool)>> = Rc::default();
    let mut asking = false;
    loop {
        if changed.get() && !asking {
            changed.set(false);
            asking = true;
            *answer.borrow_mut() = Default::default();
            let a = answer.clone();
            ctx.introspect().get_sink_input_info_list(move |r| {
                let (levels, done) = &mut *a.borrow_mut();
                match r {
                    ListResult::Item(i) => {
                        if let Some((channel, level)) = level(i) {
                            levels.entry(channel).or_insert(level);
                        }
                    }
                    ListResult::End | ListResult::Error => *done = true,
                }
            });
        }
        turn(&ctx)?;
        if answer.borrow().1 {
            asking = false;
            on_levels(Some(answer.take().0));
        }
    }
}

fn level(i: &SinkInputInfo) -> Option<(&'static str, i64)> {
    let name = i.proplist.get_str("node.name")?;
    let (channel, _) = STREAMS.iter().find(|(_, n)| *n == name)?;
    let v = &i.volume.get()[..usize::from(i.volume.len())];
    let sum: f64 = v.iter().map(|v| f64::from(v.0) / f64::from(Volume::NORMAL.0)).sum();
    Some((channel, volume_to_mix(sum / v.len().max(1) as f64 / asm_pw::ducking_of(channel, ducking()))))
}
