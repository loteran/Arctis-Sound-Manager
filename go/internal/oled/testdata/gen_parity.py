"""Writes parity.json.gz: oled_renderer / oled_protocol / weather_service /
oled_manager output for many states, for parity_test.go.

Run from the repo root: python3 go/internal/oled/testdata/gen_parity.py

No device and no network: the manager's core is a fake that records the
SET_REPORTs, urllib.request.urlopen is replaced, HOME is a temp dir.
"""
import gzip
import io
import json
import os
import random
import sys
import tempfile
from datetime import datetime as real_datetime
from pathlib import Path
from types import SimpleNamespace

os.environ['HOME'] = tempfile.mkdtemp(prefix='asm-oled-parity-')
sys.path.insert(0, 'src')

from PIL import Image, ImageDraw  # noqa: E402

from arctis_sound_manager import oled_manager as om  # noqa: E402
from arctis_sound_manager import weather_service as ws  # noqa: E402
from arctis_sound_manager.oled_protocol import OledProtocol, SiberiaOledProtocol  # noqa: E402
from arctis_sound_manager.oled_renderer import OledRenderer, _load_font  # noqa: E402

rng = random.Random(11)
out = {}
hexb = lambda b: bytes(b).hex()

CHARS = [chr(c) for c in range(32, 127)] + list('é°©«»±´·“”…™ﬁ€ü一\t')


def rstr(lo=0, hi=14, chars=CHARS):
    return ''.join(rng.choice(chars) for _ in range(rng.randint(lo, hi)))


# ── text ────────────────────────────────────────────────────────────────────
text = []
for i in range(1500):
    size = rng.randint(1, 64)
    s = rstr()
    if rng.random() < 0.05:
        s += '\n' + rstr(0, 6)
    w, h = 96, 64
    x, y = rng.randint(-40, 90), rng.randint(-12, 50)
    f = _load_font(size)
    img = Image.new('1', (w, h), 0)
    ImageDraw.Draw(img).text((x, y), s, font=f, fill=1)
    rec = {'size': size, 'text': s, 'x': x, 'y': y, 'w': w, 'h': h, 'img': img.tobytes().hex()}
    if '\n' not in s:
        rec.update(len0=f.getlength(s), len1=f.getlength(s, mode='1'),
                   bbox0=list(f.getbbox(s)), bbox1=list(f.getbbox(s, mode='1')),
                   measure=OledRenderer._measure_text_pixels(f, s))
    text.append(rec)
out['text'] = text

# ── renderer ────────────────────────────────────────────────────────────────
ORDER = ['sonar_mode', 'profile', 'eq', 'eq_chat', 'media', 'spare_battery', 'anc', 'weather']
NAME_CHARS = [chr(c) for c in range(32, 127)] + list('éü€一')


def rweather():
    if rng.random() < 0.3:
        return None
    temp = rng.choice([rng.randint(-30, 45), round(rng.uniform(-30, 110), 1), 0.0, -0.0, 100.5])
    return {'temp': temp, 'unit_label': rng.choice(['°C', '°F']),
            'condition': 'x', 'icon_id': rng.randint(0, 6),
            'city': rng.choice(['', 'Paris', 'Fort Worth', 'Saint-Étienne-du-Rouvray', 'NYC', rstr(0, 14, NAME_CHARS)])}


def rparams():
    order = ORDER[:]
    rng.shuffle(order)
    if rng.random() < 0.2:
        order = order[:rng.randint(0, len(order))]
    fs = {}
    for k in ('time', 'battery', 'mic', 'profile', 'eq', 'eq_chat', 'media', 'spare_battery', 'anc',
              'sonar_mode', 'weather_temp'):
        if rng.random() < 0.85:
            fs[k] = rng.choice([rng.randint(5, 32), 8, 10, 12, 16, 20])
    p = dict(
        battery_percent=rng.choice([-1, 0, 5, 37, 50, 99, 100, 120, rng.randint(-5, 105)]),
        charging=rng.random() < 0.4,
        time_str=rng.choice(['14:05', '9:07 AM', '12:59 PM', '00:00', '23:59', '1:00 PM']),
        active_profile=rng.choice(['Default', 'Gaming', 'A very long profile name for scrolling', rstr(0, 20, NAME_CHARS)]),
        connected=rng.random() < 0.8,
        blink_state=rng.random() < 0.5,
        eq_preset=rng.choice(['', 'Flat', 'Bass Boost', 'Custom', 'Extremely Long Sonar Preset Name']),
        weather=rweather(),
        show_time=rng.random() < 0.85, show_battery=rng.random() < 0.85,
        show_profile=rng.random() < 0.7, show_eq=rng.random() < 0.7,
        eq_label=rng.choice(['EQ', 'Game', 'Media', 'Chat']),
        show_mic_status=rng.random() < 0.7, show_sonar_mode=rng.random() < 0.7,
        show_eq_chat=rng.random() < 0.5, show_weather_city=rng.random() < 0.5,
        mic_status=rng.choice(['', 'muted', 'unmuted', 'on']),
        eq_mode=rng.choice(['sonar', 'custom']),
        eq_chat_preset=rng.choice(['', 'Flat', 'Voice Clarity Plus Extra']),
        eq_chat_scroll_offset=rng.choice([0, 0, 3, 17]),
        show_media=rng.random() < 0.5,
        now_playing=rng.choice(['', 'Artist - Title', 'Daft Punk - Harder, Better, Faster, Stronger', rstr(0, 30, NAME_CHARS)]),
        media_scroll_offset=rng.choice([0, 0, 5, 40]),
        display_order=None if rng.random() < 0.2 else order,
        font_sizes=None if rng.random() < 0.1 else fs,
        eq_scroll_offset=rng.choice([0, 0, 2, 30]),
        profile_scroll_offset=rng.choice([0, 0, 1, 60]),
        show_spare_battery=rng.random() < 0.5,
        spare_battery_percent=rng.choice([-1, 0, 7, 50, 100, 130]),
        show_anc=rng.random() < 0.5,
        anc_mode=rng.choice(['', 'on', 'off', 'transparent', 'Transparency ', 'weird']),
    )
    return p


def to_wd(d):
    return None if d is None else ws.WeatherData(**d)


SIZES = [(128, 64), (128, 52), (128, 48)]
render = []
for i in range(400):
    W, H = rng.choice(SIZES)
    r = OledRenderer(W, H)
    p = rparams()
    kw = dict(p, weather=to_wd(p['weather']))
    img, header_h = r.render_status_image(**kw)
    crops = []
    for _ in range(3):
        off = rng.randint(0, max(0, img.height - H) + 2)
        xo = rng.choice([-1, 0, 1])
        hh = rng.choice([header_h, header_h, 0])
        crops.append({'offset': off, 'header_h': hh, 'x_offset': xo,
                      'frame': r.crop_frame(img, off, hh, xo).hex()})
    render.append({'w': W, 'h': H, 'params': p, 'img_h': img.height, 'header_h': header_h,
                   'img': img.tobytes().hex(), 'crops': crops,
                   'measure_eq': r.measure_eq_text(p['eq_preset'], (p['font_sizes'] or {}).get('eq', 8), p['eq_label']),
                   'measure_profile': r.measure_profile_text(p['active_profile'], (p['font_sizes'] or {}).get('profile', 8)),
                   'measure_chat': r.measure_eq_chat_text(p['eq_chat_preset'], (p['font_sizes'] or {}).get('eq_chat', 8)),
                   'measure_media': r.measure_media_text(p['now_playing'], (p['font_sizes'] or {}).get('media', 8))})
out['render'] = render
out['splash'] = [{'w': w, 'h': h, 'frame': OledRenderer(w, h).render_splash_image().hex()}
                 for w, h in SIZES + [(128, 40), (96, 64), (128, 72)]]

# ── protocol ────────────────────────────────────────────────────────────────
proto = []
for i in range(150):
    W, H = rng.choice(SIZES + [(128, 40), (64, 32), (100, 30)])
    cfg = dict(report_id=rng.choice([0x00, 0x01, 0x06]), width=W, height=H,
               frame_report_size=rng.choice([1024, 521, 1036, 1025, 200]),
               control_report_size=rng.choice([64, 65, 33, 4]),
               min_brightness=rng.choice([0, 0, 1]))
    kind = rng.choice(['nova', 'nova', 'siberia'])
    if kind == 'nova':
        cfg.update(transpose=rng.random() < 0.3, y_offset=rng.choice([0, 12]))
        pr = OledProtocol(**cfg)
    else:
        cfg['packing'] = rng.choice(SiberiaOledProtocol.PACKINGS)
        pr = SiberiaOledProtocol(**cfg)
    n = ((W + 7) // 8) * H
    frame = bytes(rng.randrange(256) for _ in range(n - rng.choice([0, 0, 5])))
    proto.append({'kind': kind, 'cfg': cfg, 'pixels': frame.hex(),
                  'frames': [hexb(p) for p in pr.build_frame_packets(frame, W, H)],
                  'brightness': {str(l): hexb(pr.build_brightness_packet(l)) for l in range(-2, 13)},
                  'return_ui': hexb(pr.build_return_to_ui_packet()),
                  'preamble': [hexb(p) for p in pr.build_preamble_packets()],
                  'blank': [hexb(p) for p in pr.build_blank_frame_packets()],
                  'can_go_dark': pr.can_go_dark})
out['protocol'] = proto

# ── weather ─────────────────────────────────────────────────────────────────
BODIES = [
    {'current': {'temperature_2m': 21.46, 'weathercode': 3}},
    {'current': {'temperature_2m': -3.25, 'weathercode': 95}},
    {'current': {'temperature_2m': 70.05, 'weathercode': 61}},
    {'current': {'temperature_2m': 0.04999, 'weathercode': 7}},
    {'current': {'temperature_2m': '12.5', 'weathercode': 45.0}},
    {'current': {}},
    {},
    {'current': None},
    {'current': {'temperature_2m': None}},
    [1, 2],
    'not json',
    None,  # HTTP error
]
weather = []
for i, body in enumerate(BODIES * 2):
    calls = []

    def fake_urlopen(req, timeout=None, body=body):
        calls.append({'url': req.full_url, 'ua': req.get_header('User-agent'), 'timeout': timeout})
        if body is None:
            raise OSError('HTTP Error 503')
        raw = body if isinstance(body, str) else json.dumps(body)
        return io.BytesIO(raw.encode())

    ws.urllib.request.urlopen = fake_urlopen
    svc = ws.WeatherService()
    prev = None
    if i >= len(BODIES):  # a good reading first: failures return it
        svc._cache = prev = ws.WeatherData(temp=1.5, unit_label='°C', condition='Clear', icon_id=0, city='Old')
    lat = rng.choice([48.8566, 40, -33.86785, 0.1])
    lon = rng.choice([2.3522, -74.006, 151.20732, 100])
    units = rng.choice(['celsius', 'fahrenheit', 'kelvin'])
    res = svc.fetch(lat, lon, units, 'Paris')
    weather.append({'body': body, 'lat': lat, 'lon': lon, 'units': units, 'stale': prev is not None,
                    'calls': calls, 'result': None if res is None else res.__dict__})
geo = []
for body in [[{'lat': '48.85', 'lon': '2.35', 'display_name': 'Paris, Île-de-France, France'}],
             [{'lat': '1', 'lon': '2'}], [], 'x', None, [{'lat': 'abc', 'lon': '2'}]]:
    calls = []

    def fake_urlopen(req, timeout=None, body=body):
        calls.append({'url': req.full_url, 'ua': req.get_header('User-agent'), 'timeout': timeout})
        if body is None:
            raise OSError('boom')
        return io.BytesIO((body if isinstance(body, str) else json.dumps(body)).encode())

    ws.urllib.request.urlopen = fake_urlopen
    r = ws.WeatherService().geocode('Paris & Co, FR')
    geo.append({'body': body, 'calls': calls, 'result': None if r is None else r.__dict__})
out['weather'] = weather
out['geocode'] = geo

# ── manager ─────────────────────────────────────────────────────────────────
DEFAULTS = dict(
    oled_brightness=8, oled_screen_timeout=30, oled_scroll_speed=2, oled_eq_scroll_speed=2,
    oled_custom_display=True, oled_show_time=True, oled_show_battery=True, oled_show_profile=True,
    oled_show_eq=True, oled_show_mic_status=True, oled_show_sonar_mode=True, oled_show_eq_chat=False,
    oled_show_media=True, oled_show_weather_city=True, oled_show_spare_battery=False, oled_show_anc=False,
    oled_off_when_away=True, oled_time_24h=True, oled_display_order=ORDER[:],
    oled_font_time=20, oled_font_battery=16, oled_font_mic=12, oled_font_profile=8, oled_font_eq=8,
    oled_font_eq_chat=8, oled_font_media=8, oled_font_spare_battery=10, oled_font_anc=10,
    oled_font_sonar_mode=8, oled_font_weather_temp=20, weather_enabled=False, weather_location='',
    weather_lat=0.0, weather_lon=0.0, weather_units='celsius', weather_city_display='',
)
OLED_CFGS = {
    'none': None,
    'nova_pro_wireless': dict(interface=4, report_id=6, wvalue=0x300, width=128, height=64),
    'nova_pro_wired': dict(interface=4, report_id=6, wvalue=0x300, width=128, height=52, y_offset=12,
                           frame_report_size=521, reload_on_exit=True),
    'gamedac': dict(interface=0, report_id=0, wvalue=0x300, width=128, height=52, frame_report_size=1025,
                    control_report_size=65, transpose=True),
    'elite': dict(interface=3, report_id=1, wvalue=0x300, width=128, height=52, y_offset=12,
                  frame_report_size=1036, min_brightness=1, keepalive=False),
    'omni': dict(interface=3, report_id=1, wvalue=0x301, width=128, height=64),
    'pro_wireless': dict(protocol='siberia_840', interface=0, report_id=0, wvalue=0x300, width=128, height=48,
                         frame_report_size=1025, control_report_size=33, packing='page_lsb'),
}
FULL = dict(interface=4, report_id=6, wvalue=0x300, width=128, height=64, frame_report_size=1024,
            control_report_size=64, min_brightness=0, y_offset=0, reload_on_exit=False, transpose=False,
            protocol='nova', packing='column_msb', verified=True, keepalive=True)


class FakeClock:
    t = real_datetime(2026, 3, 5, 14, 7, 30)

    @classmethod
    def now(cls, tz=None):
        return cls.t


om.datetime = FakeClock
om.time.sleep = lambda s: None
om.parsed_status = lambda status, cfg: dict(status) if status is not None else {}
om.time.monotonic = lambda: 1000.0


class Session:
    np = ''
    away = False

    def now_playing(self):
        return self.np

    def user_away(self):
        return self.away

    def close(self):
        pass


class Dev:
    def __init__(self, sent):
        self.sent = sent

    def ctrl_transfer(self, bm, req, wvalue, iface, packet, timeout=None):
        self.sent.append([wvalue >> 8, iface, hexb(packet)])


def manager(cfg_name, settings, state):
    sent = []
    raw = OLED_CFGS[cfg_name]
    oled = None if raw is None else SimpleNamespace(**dict(FULL, **raw))
    core = SimpleNamespace(
        device_config=SimpleNamespace(oled=oled, name='Dev Name'),
        general_settings=SimpleNamespace(**settings),
        device_status=state['status'], usb_device=Dev(sent),
        _usb_write_lock=__import__('threading').Lock(),
        has_hardware_eq=lambda: state['hw_eq'], _read_eq_mode_is_sonar=lambda: False,
    )
    om.DesktopSession = Session
    m = om.OledManager(core)
    m._session.np = state['now_playing']
    m._session.away = state['away']
    om.profile_manager.active_profile_name = lambda: state['profile']
    om.playing_channels = lambda **_: state['playing']
    om._active_eq_preset = lambda ch: state['presets'].get(ch, 'Flat')
    return m, sent


def rstate():
    status = {}
    if rng.random() < 0.9:
        status['headset_battery_charge'] = rng.choice([-1, 0, 42, 100, 77.6])
    if rng.random() < 0.8:
        status['headset_power_status'] = rng.choice(['online', 'offline', 'off', 'cable_charging', 'standby', 3])
    if rng.random() < 0.5:
        status['mic_status'] = rng.choice(['muted', 'unmuted', 1])
    if rng.random() < 0.4:
        status['charge_slot_battery_charge'] = rng.choice([0, 55, 'x'])
    if rng.random() < 0.4:
        status['noise_cancelling'] = rng.choice(['on', 'off', 'transparent', 2])
    for k in ('station_volume', 'chat_mix'):
        if rng.random() < 0.3:
            status[k] = rng.randint(0, 100)
    return {'status': None if rng.random() < 0.05 else status,
            'hw_eq': rng.random() < 0.3, 'profile': rng.choice(['Gaming', 'Dev Name', 'A long profile name xx']),
            'playing': rng.choice([None, set(), {'chat'}, {'media'}, {'chat', 'aux'}, {'game', 'media'}]),
            'presets': {'game': 'Flat', 'media': 'Bass', 'aux': 'Aux EQ', 'chat': rng.choice(['Voice', 'Flat'])},
            'now_playing': rng.choice(['', 'Artist - Title']), 'away': rng.random() < 0.3}


def rsettings():
    s = dict(DEFAULTS)
    for k, v in DEFAULTS.items():
        if isinstance(v, bool) and rng.random() < 0.3:
            s[k] = not v
        elif k.startswith('oled_font_') and rng.random() < 0.3:
            s[k] = rng.randint(7, 30)
    s['oled_brightness'] = rng.randint(0, 10)
    s['oled_screen_timeout'] = rng.choice([0, 30])
    if rng.random() < 0.3:
        s.update(weather_enabled=True, weather_lat=48.85, weather_lon=2.35,
                 weather_city_display=rng.choice(['', 'Paris']), weather_location='Lyon')
    return s


def jsonable_state(st):
    d = dict(st)
    d['playing'] = None if st['playing'] is None else sorted(st['playing'])
    return d


mgr = []
for i in range(120):
    cfg_name = rng.choice(list(OLED_CFGS))
    settings = rsettings()
    state = rstate()
    FakeClock.t = real_datetime(2026, 3, 5, rng.choice([0, 9, 12, 14, 23]), rng.randint(0, 59), 30)
    m, sent = manager(cfg_name, settings, state)
    m._weather._cache = ws.WeatherData(temp=18.5, unit_label='°C', condition='x', icon_id=2, city='Paris')
    m._weather._cache_ts = 1e18  # always fresh: no fetch
    steps = []
    ops = rng.sample(['brightness', 'splash', 'update', 'update_idle', 'dark', 'hand_back', 'away',
                      'refresh', 'custom_off', 'custom_on', 'wheel', 'keep', 'stop'], 6)
    for op in ops:
        del sent[:]
        err = None
        arg = rng.randint(-1, 11)
        try:
            if op == 'brightness':
                m.set_brightness(arg)
            elif op == 'splash':
                m._show_splash()
                m._splash_until = 0.0
            elif op == 'update':
                m.update_display(activity=True)
            elif op == 'update_idle':
                m.update_display(activity=False)
            elif op == 'dark':
                m._go_dark()
            elif op == 'hand_back':
                m._hand_back_screen()
            elif op == 'away':
                m._last_update_time = 0.0
                m._apply_away(m._core.general_settings)
            elif op == 'refresh':
                m.refresh()
            elif op == 'custom_off':
                m.set_custom_display(False)
            elif op == 'custom_on':
                m.set_custom_display(True)
            elif op == 'wheel':
                m._screen_off = True
                m._wake_pending.set()  # no thread: _wake runs here
                m.on_status_changed('chat_mix', 1)
                m.on_status_changed('chat_mix', 2)
                m._wake_pending.clear()
                m._wake()
            elif op == 'keep':
                m._keep_brightness(settings['oled_brightness'])
            elif op == 'stop':
                m._thread = SimpleNamespace(join=lambda timeout=None: None)
                m.stop()
        except Exception as e:  # noqa: BLE001
            err = type(e).__name__
        lp = dict(m._last_render_params)
        if lp.get('weather') is not None:
            lp['weather'] = lp['weather'].__dict__
        steps.append({'op': op, 'arg': arg, 'params': lp, 'sent': [list(x) for x in sent], 'error': err})
    mgr.append({'cfg': cfg_name, 'settings': settings, 'state': jsonable_state(state),
                'clock': FakeClock.t.strftime('%Y-%m-%d %H:%M:%S'), 'steps': steps})
out['manager'] = mgr
out['oled_cfgs'] = {k: (None if v is None else dict(FULL, **v)) for k, v in OLED_CFGS.items()}

p = Path(__file__).parent / 'parity.json.gz'
p.write_bytes(gzip.compress(json.dumps(out).encode(), mtime=0))
print({k: len(v) for k, v in out.items()}, '->', p, p.stat().st_size)
