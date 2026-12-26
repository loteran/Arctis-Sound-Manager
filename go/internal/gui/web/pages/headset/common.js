// Shared by the Devices and DAC pages: Python value semantics, the D-Bus
// writes of dbus_wrapper.py, and the 1 s GetSettings / GetStatus feed the
// Python GUI polled while its window was visible.

const loaded = new Set();
export function loadCSS(href) {
  if (loaded.has(href)) return;
  loaded.add(href);
  document.head.append(Object.assign(document.createElement('link'), { rel: 'stylesheet', href }));
}

// ── Python semantics ─────────────────────────────────────────────────────────

// str(v) / f"{v}".
export function pyStr(v) {
  if (v === null || v === undefined) return 'None';
  if (v === true) return 'True';
  if (v === false) return 'False';
  if (typeof v === 'number') {
    if (Number.isInteger(v) && !Object.is(v, -0)) return String(v);
    if (!Number.isFinite(v)) return Number.isNaN(v) ? 'nan' : (v > 0 ? 'inf' : '-inf');
    const a = Math.abs(v);
    if (a !== 0 && (a >= 1e16 || a < 1e-4)) return v.toExponential().replace(/e([+-])(\d)$/, 'e$10$2');
    const s = String(v);
    return s.includes('.') ? s : s + '.0';
  }
  if (typeof v === 'string') return v;
  return pyDumps(v);
}

// Python ==: True == 1, 1 == 1.0, dicts and lists compared deeply.
export function pyEq(a, b) {
  const num = x => (typeof x === 'boolean' ? +x : x);
  if ((typeof a === 'number' || typeof a === 'boolean') && (typeof b === 'number' || typeof b === 'boolean')) return num(a) === num(b);
  if (a === null || b === null || typeof a !== 'object' || typeof b !== 'object') return a === b;
  if (Array.isArray(a) !== Array.isArray(b)) return false;
  if (Array.isArray(a)) return a.length === b.length && a.every((x, i) => pyEq(x, b[i]));
  const ka = Object.keys(a), kb = Object.keys(b);
  return ka.length === kb.length && ka.every(k => Object.hasOwn(b, k) && pyEq(a[k], b[k]));
}

// bool(v).
export function pyTruthy(v) {
  if (v === null || v === undefined || v === false || v === 0 || v === '') return false;
  if (Array.isArray(v)) return v.length > 0;
  if (typeof v === 'object') return Object.keys(v).length > 0;
  return true;
}

// isinstance(v, int) — bools included, as in Python.
export const pyIsInt = v => typeof v === 'boolean' || (typeof v === 'number' && Number.isInteger(v));

// json.dumps(v): ", " / ": " separators, non-ASCII escaped (ensure_ascii).
export function pyDumps(v) {
  if (v === null || v === undefined) return 'null';
  if (v === true) return 'true';
  if (v === false) return 'false';
  if (typeof v === 'number') {
    if (Number.isInteger(v)) return String(v);
    if (!Number.isFinite(v)) return Number.isNaN(v) ? 'NaN' : (v > 0 ? 'Infinity' : '-Infinity');
    return pyStr(v);
  }
  if (typeof v === 'string') {
    let out = '"';
    for (const ch of v) {
      const cp = ch.codePointAt(0);
      if (ch === '"') out += '\\"';
      else if (ch === '\\') out += '\\\\';
      else if (ch === '\n') out += '\\n';
      else if (ch === '\r') out += '\\r';
      else if (ch === '\t') out += '\\t';
      else if (ch === '\b') out += '\\b';
      else if (ch === '\f') out += '\\f';
      else if (cp < 0x20 || (cp > 0x7e && cp <= 0xffff)) out += '\\' + 'u' + cp.toString(16).padStart(4, '0');
      else if (cp > 0xffff) {
        const c = cp - 0x10000;
        out += '\\' + 'u' + (0xd800 + (c >> 10)).toString(16) + '\\' + 'u' + (0xdc00 + (c & 0x3ff)).toString(16);
      } else out += ch;
    }
    return out + '"';
  }
  if (Array.isArray(v)) return '[' + v.map(pyDumps).join(', ') + ']';
  return '{' + Object.entries(v).map(([k, x]) => pyDumps(k) + ': ' + pyDumps(x)).join(', ') + '}';
}

// The values_mapping keys in the profile's order (headset.settings adds
// _values_mapping_order: a JS object sorts integer-like keys first).
export function mappingEntries(config) {
  const m = config?.values_mapping || {};
  const order = Array.isArray(config?._values_mapping_order) ? config._values_mapping_order : Object.keys(m);
  return order.filter(k => Object.hasOwn(m, k)).map(k => [k, m[k]]);
}

// ── D-Bus writes (DbusWrapper) ───────────────────────────────────────────────

let A = null;

// DbusWrapper.change_setting: SetSetting(name, json.dumps(value)), fire and
// forget (errors only logged).
export function changeSetting(name, value) {
  A.dbus('Settings', 'SetSetting', name, pyDumps(value)).catch(e => console.error('Error in change_setting:', e));
}

// DbusWrapper.request_list_options → {name, list} or null on failure.
export async function requestListOptions(name) {
  try {
    const list = await A.dbusJSON('Settings', 'GetListOptions', name);
    return { name, list: list || [] };
  } catch (e) {
    console.error('Error in request_list_options:', e);
    return null;
  }
}

// ── the settings / status feed ───────────────────────────────────────────────

let started = false, settings = null, status = null, busy = false;
const settingsListeners = [], statusListeners = [];

function deliver(list, v) { for (const fn of list) { try { fn(v); } catch (e) { console.error(e); } } }

async function tick() {
  // The Python GUI stopped polling while its window was hidden.
  if (busy || document.visibilityState === 'hidden') return;
  busy = true;
  try {
    try {
      settings = (await A.api('headset.settings')) || {};
      deliver(settingsListeners, settings);
    } catch (e) { /* daemon away: keep the last payload, like a failed poll */ }
    try {
      status = (await A.dbusJSON('Status', 'GetStatus')) || {};
      deliver(statusListeners, status);
    } catch (e) { /* idem */ }
  } finally { busy = false; }
}

// startFeed(asm): GetSettings then GetStatus once now, then every second.
export function startFeed(asm) {
  A = asm;
  if (started) return;
  started = true;
  tick();
  setInterval(tick, 1000);
  document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') tick(); });
  asm.on('status', st => { status = st || {}; deliver(statusListeners, status); });
}

// onSettings(fn) / onStatus(fn): every payload, starting with the last one.
export function onSettings(fn) { settingsListeners.push(fn); if (settings) fn(settings); }
export function onStatus(fn) { statusListeners.push(fn); if (status) fn(status); }
export const lastSettings = () => settings;
export const lastStatus = () => status;
