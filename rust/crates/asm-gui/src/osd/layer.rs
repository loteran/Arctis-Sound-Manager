//! The OSD as a wlr-layer-shell surface on a Wayland connection of its own:
//! overlay layer, anchored to the bottom edge only (centred, above the
//! panel), no keyboard, no input. The compositor picks the output.
//!
//! Lives on the GTK main thread, dispatched from its loop.

use super::paint::{HEIGHT, WIDTH, paint};
use super::style::Style;
use gtk::cairo::{Context, Format, ImageSurface};
use gtk::glib;
use std::cell::RefCell;
use std::fs::File;
use std::io::Write;
use std::os::fd::{AsFd, AsRawFd, FromRawFd, OwnedFd};
use std::rc::Rc;
use wayland_client::protocol::{
    wl_buffer, wl_compositor, wl_output, wl_region, wl_registry, wl_shm, wl_shm_pool, wl_surface,
};
use wayland_client::{Connection, Dispatch, EventQueue, Proxy, QueueHandle, delegate_noop};
use wayland_protocols::wp::fractional_scale::v1::client::{
    wp_fractional_scale_manager_v1, wp_fractional_scale_v1,
};
use wayland_protocols::wp::viewporter::client::{wp_viewport, wp_viewporter};
use wayland_protocols_wlr::layer_shell::v1::client::{zwlr_layer_shell_v1, zwlr_layer_surface_v1};

type AnyError = Box<dyn std::error::Error>;

const BOTTOM_MARGIN: i32 = super::BOTTOM_MARGIN;

/// The connection, kept while the compositor lives.
#[derive(Clone)]
pub struct Layer(Rc<RefCell<Option<Inner>>>);

struct Inner {
    queue: EventQueue<State>,
    state: State,
}

#[derive(Default)]
struct State {
    compositor: Option<wl_compositor::WlCompositor>,
    shm: Option<wl_shm::WlShm>,
    shell: Option<zwlr_layer_shell_v1::ZwlrLayerShellV1>,
    viewporter: Option<wp_viewporter::WpViewporter>,
    fractional: Option<wp_fractional_scale_manager_v1::WpFractionalScaleManagerV1>,
    /// (registry name, output, its integer scale)
    outputs: Vec<(u32, wl_output::WlOutput, i32)>,
    shown: Option<Shown>,
    content: Option<Content>,
}

pub struct Content {
    pub style: Style,
    pub value: i64,
    pub font: String,
}

struct Shown {
    surface: wl_surface::WlSurface,
    layer: zwlr_layer_surface_v1::ZwlrLayerSurfaceV1,
    scaling: Option<(wp_viewport::WpViewport, wp_fractional_scale_v1::WpFractionalScaleV1)>,
    configured: bool,
    /// The scale of the output it is on, and the preferred one ×120.
    scale: i32,
    scale120: Option<u32>,
    /// Buffers the compositor has not released yet.
    buffers: Vec<wl_buffer::WlBuffer>,
}

impl Layer {
    /// None when this session has no layer-shell.
    pub fn connect() -> Option<Layer> {
        Inner::connect().map(|inner| {
            let fd = inner.queue.as_fd().as_raw_fd();
            let l = Layer(Rc::new(RefCell::new(Some(inner))));
            l.watch(fd);
            l
        })
    }

    fn watch(&self, fd: i32) {
        use glib::IOCondition;
        let slot = Rc::downgrade(&self.0);
        let when = IOCondition::IN | IOCondition::ERR | IOCondition::HUP;
        glib::unix_fd_add_local(fd, when, move |_, cond| {
            let Some(slot) = slot.upgrade() else { return glib::ControlFlow::Break };
            let mut slot = slot.borrow_mut();
            let Some(inner) = slot.as_mut() else { return glib::ControlFlow::Break };
            if cond.contains(IOCondition::IN) && inner.read().is_ok() {
                return glib::ControlFlow::Continue;
            }
            *slot = None;
            glib::ControlFlow::Break
        });
    }

    /// Shows or repaints the bar; false when the compositor is gone.
    pub fn show(&self, content: Content) -> bool {
        let mut slot = self.0.borrow_mut();
        let Some(inner) = slot.as_mut() else { return false };
        let qh = inner.queue.handle();
        inner.state.content = Some(content);
        inner.state.show(&qh);
        inner.queue.flush().is_ok()
    }

    pub fn hide(&self) {
        if let Some(inner) = self.0.borrow_mut().as_mut() {
            inner.state.hide();
            let _ = inner.queue.flush();
        }
    }
}

impl Inner {
    fn connect() -> Option<Inner> {
        let conn = Connection::connect_to_env().ok()?;
        let mut queue = conn.new_event_queue();
        conn.display().get_registry(&queue.handle(), ());
        let mut state = State::default();
        // The globals, then their first events (output scales).
        queue.roundtrip(&mut state).ok()?;
        queue.roundtrip(&mut state).ok()?;
        let usable =
            state.compositor.is_some() && state.shm.is_some() && state.shell.is_some();
        usable.then_some(Inner { queue, state })
    }

    fn read(&mut self) -> Result<(), AnyError> {
        if let Some(guard) = self.queue.prepare_read() {
            match guard.read() {
                Err(wayland_client::backend::WaylandError::Io(e))
                    if e.kind() == std::io::ErrorKind::WouldBlock => {}
                r => drop(r?),
            }
        }
        self.queue.dispatch_pending(&mut self.state)?;
        self.queue.flush()?;
        Ok(())
    }
}

impl State {
    fn show(&mut self, qh: &QueueHandle<State>) {
        if self.shown.is_some() {
            self.draw(qh);
            return;
        }
        let (Some(compositor), Some(shell)) = (&self.compositor, &self.shell) else { return };
        let surface = compositor.create_surface(qh, ());
        let nothing = compositor.create_region(qh, ());
        surface.set_input_region(Some(&nothing));
        nothing.destroy();
        let scaling = self.viewporter.as_ref().zip(self.fractional.as_ref()).map(|(v, f)| {
            (v.get_viewport(&surface, qh, ()), f.get_fractional_scale(&surface, qh, ()))
        });
        let layer = shell.get_layer_surface(
            &surface, None, zwlr_layer_shell_v1::Layer::Overlay, "arctis-chatmix-osd".into(), qh, (),
        );
        layer.set_size(WIDTH as u32, HEIGHT as u32);
        layer.set_anchor(zwlr_layer_surface_v1::Anchor::Bottom);
        layer.set_margin(0, 0, BOTTOM_MARGIN, 0);
        layer.set_keyboard_interactivity(zwlr_layer_surface_v1::KeyboardInteractivity::None);
        surface.commit();
        self.shown = Some(Shown {
            surface, layer, scaling, configured: false, scale: 1, scale120: None,
            buffers: Vec::new(),
        });
    }

    fn hide(&mut self) {
        let Some(s) = self.shown.take() else { return };
        s.layer.destroy();
        if let Some((viewport, fractional)) = s.scaling {
            fractional.destroy();
            viewport.destroy();
        }
        s.surface.destroy();
        s.buffers.iter().for_each(wl_buffer::WlBuffer::destroy);
    }

    fn draw(&mut self, qh: &QueueHandle<State>) {
        if let Err(e) = self.try_draw(qh) {
            log::debug!("OSD: {e}");
        }
    }

    fn try_draw(&mut self, qh: &QueueHandle<State>) -> Result<(), AnyError> {
        let (Some(s), Some(c), Some(shm)) = (&mut self.shown, &self.content, &self.shm) else {
            return Ok(());
        };
        if !s.configured {
            return Ok(());
        }
        let scale = match (&s.scaling, s.scale120) {
            (Some(_), Some(p)) => f64::from(p) / 120.0,
            _ => f64::from(s.scale),
        };
        let px = |n: i32| (f64::from(n) * scale).round() as i32;
        let (w, h) = (px(WIDTH), px(HEIGHT));

        let mut img = ImageSurface::create(Format::ARgb32, w, h)?;
        {
            let cr = Context::new(&img)?;
            cr.scale(f64::from(w) / f64::from(WIDTH), f64::from(h) / f64::from(HEIGHT));
            paint(&cr, &c.style, c.value, &c.font)?;
        }
        let stride = img.stride();
        let mut file = memfd()?;
        file.write_all(&img.data()?)?;
        let pool = shm.create_pool(file.as_fd(), stride * h, qh, ());
        let buffer = pool.create_buffer(0, w, h, stride, wl_shm::Format::Argb8888, qh, ());
        pool.destroy();

        match &s.scaling {
            Some((viewport, _)) => viewport.set_destination(WIDTH, HEIGHT),
            None => s.surface.set_buffer_scale(s.scale),
        }
        s.surface.attach(Some(&buffer), 0, 0);
        if s.surface.version() >= 4 {
            s.surface.damage_buffer(0, 0, w, h);
        } else {
            s.surface.damage(0, 0, WIDTH, HEIGHT);
        }
        s.surface.commit();
        s.buffers.push(buffer);
        Ok(())
    }
}

fn memfd() -> std::io::Result<File> {
    // SAFETY: a plain syscall; a non-negative result is a new descriptor
    // that nothing else owns.
    unsafe {
        let fd = libc::memfd_create(c"asm-osd".as_ptr(), libc::MFD_CLOEXEC);
        if fd < 0 {
            return Err(std::io::Error::last_os_error());
        }
        Ok(OwnedFd::from_raw_fd(fd).into())
    }
}

impl Dispatch<wl_registry::WlRegistry, ()> for State {
    fn event(
        st: &mut Self, reg: &wl_registry::WlRegistry, ev: wl_registry::Event, _: &(),
        _: &Connection, qh: &QueueHandle<Self>,
    ) {
        match ev {
            wl_registry::Event::Global { name, interface, version } => match interface.as_str() {
                "wl_compositor" => st.compositor = Some(reg.bind(name, version.min(4), qh, ())),
                "wl_shm" => st.shm = Some(reg.bind(name, 1, qh, ())),
                "zwlr_layer_shell_v1" => st.shell = Some(reg.bind(name, version.min(3), qh, ())),
                "wp_viewporter" => st.viewporter = Some(reg.bind(name, 1, qh, ())),
                "wp_fractional_scale_manager_v1" => {
                    st.fractional = Some(reg.bind(name, 1, qh, ()));
                }
                "wl_output" if version >= 2 => {
                    st.outputs.push((name, reg.bind(name, 2, qh, ()), 1));
                }
                _ => {}
            },
            wl_registry::Event::GlobalRemove { name } => st.outputs.retain(|o| o.0 != name),
            _ => {}
        }
    }
}

impl Dispatch<wl_output::WlOutput, ()> for State {
    fn event(
        st: &mut Self, out: &wl_output::WlOutput, ev: wl_output::Event, _: &(), _: &Connection,
        _: &QueueHandle<Self>,
    ) {
        if let wl_output::Event::Scale { factor } = ev
            && let Some(o) = st.outputs.iter_mut().find(|o| o.1 == *out)
        {
            o.2 = factor.max(1);
        }
    }
}

impl Dispatch<wl_surface::WlSurface, ()> for State {
    fn event(
        st: &mut Self, surface: &wl_surface::WlSurface, ev: wl_surface::Event, _: &(),
        _: &Connection, qh: &QueueHandle<Self>,
    ) {
        let wl_surface::Event::Enter { output } = ev else { return };
        let Some(scale) = st.outputs.iter().find(|o| o.1 == output).map(|o| o.2) else { return };
        if let Some(s) = st.shown.as_mut().filter(|s| s.surface == *surface && s.scale != scale) {
            s.scale = scale;
            if s.scaling.is_none() {
                st.draw(qh);
            }
        }
    }
}

impl Dispatch<wp_fractional_scale_v1::WpFractionalScaleV1, ()> for State {
    fn event(
        st: &mut Self, _: &wp_fractional_scale_v1::WpFractionalScaleV1,
        ev: wp_fractional_scale_v1::Event, _: &(), _: &Connection, qh: &QueueHandle<Self>,
    ) {
        if let wp_fractional_scale_v1::Event::PreferredScale { scale } = ev
            && let Some(s) = st.shown.as_mut().filter(|s| s.scale120 != Some(scale))
        {
            s.scale120 = Some(scale);
            st.draw(qh);
        }
    }
}

impl Dispatch<zwlr_layer_surface_v1::ZwlrLayerSurfaceV1, ()> for State {
    fn event(
        st: &mut Self, layer: &zwlr_layer_surface_v1::ZwlrLayerSurfaceV1,
        ev: zwlr_layer_surface_v1::Event, _: &(), _: &Connection, qh: &QueueHandle<Self>,
    ) {
        let Some(s) = st.shown.as_mut().filter(|s| s.layer == *layer) else { return };
        match ev {
            zwlr_layer_surface_v1::Event::Configure { serial, .. } => {
                layer.ack_configure(serial);
                s.configured = true;
                st.draw(qh);
            }
            zwlr_layer_surface_v1::Event::Closed => st.hide(),
            _ => {}
        }
    }
}

impl Dispatch<wl_buffer::WlBuffer, ()> for State {
    fn event(
        st: &mut Self, buffer: &wl_buffer::WlBuffer, _: wl_buffer::Event, _: &(), _: &Connection,
        _: &QueueHandle<Self>,
    ) {
        // Released: every drawing gets a buffer of its own.
        if let Some(s) = &mut st.shown
            && let Some(i) = s.buffers.iter().position(|b| b == buffer)
        {
            s.buffers.swap_remove(i).destroy();
        }
    }
}

delegate_noop!(State: ignore wl_compositor::WlCompositor);
delegate_noop!(State: ignore wl_region::WlRegion);
delegate_noop!(State: ignore wl_shm::WlShm);
delegate_noop!(State: ignore wl_shm_pool::WlShmPool);
delegate_noop!(State: ignore wp_viewporter::WpViewporter);
delegate_noop!(State: ignore wp_viewport::WpViewport);
delegate_noop!(State: ignore wp_fractional_scale_manager_v1::WpFractionalScaleManagerV1);
delegate_noop!(State: ignore zwlr_layer_shell_v1::ZwlrLayerShellV1);
