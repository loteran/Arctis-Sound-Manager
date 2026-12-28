//! The symbols of keys, from the library the compositor reads them with. It
//! is loaded when needed: only Hyprland's users are sure to have it.

use asm_base::Value;
use libloading::{Library, Symbol};
use std::collections::{BTreeSet, HashSet};
use std::ffi::{CString, c_char, c_int, c_void};
use std::sync::OnceLock;

/// `struct xkb_rule_names`
#[repr(C)]
struct Names([*const c_char; 5]);

const NAMES: [&str; 5] = ["rules", "model", "layout", "variant", "options"];
const CASE_INSENSITIVE: c_int = 1;
const NO_ENVIRONMENT_NAMES: c_int = 2;

fn xkb() -> Result<&'static Library, String> {
    static LIBRARY: OnceLock<Option<Library>> = OnceLock::new();
    // SAFETY: loading libxkbcommon runs no code of its own.
    let load = || unsafe { Library::new("libxkbcommon.so.0") }.ok();
    LIBRARY.get_or_init(load).as_ref().ok_or_else(|| "cannot check keyboard bindings without libxkbcommon".into())
}

fn function<T>(lib: &'static Library, name: &str) -> Result<Symbol<'static, T>, String> {
    // SAFETY: the callers name the types of xkbcommon.h.
    unsafe { lib.get(name.as_bytes()) }.map_err(|e| e.to_string())
}

fn symbol_name(lib: &'static Library, symbol: u32) -> Option<String> {
    type GetName = unsafe extern "C" fn(u32, *mut c_char, usize) -> c_int;
    let get = function::<GetName>(lib, "xkb_keysym_get_name").ok()?;
    let mut name = [0u8; 128];
    // SAFETY: it writes at most the length given.
    let n = unsafe { get(symbol, name.as_mut_ptr().cast(), name.len()) };
    let name = name.get(..usize::try_from(n).ok()?).filter(|n| !n.is_empty())?;
    Some(String::from_utf8_lossy(name).to_lowercase())
}

/// The usual name of a key, in lower case: `prior` for `Page_Up`, `g` for
/// `U0067`.
pub(super) fn canonical(name: &str) -> String {
    type FromName = unsafe extern "C" fn(*const c_char, c_int) -> u32;
    let known = || {
        let lib = xkb().ok()?;
        let find = function::<FromName>(lib, "xkb_keysym_from_name").ok()?;
        let name = CString::new(name).ok()?;
        // SAFETY: a text that ends with a NUL.
        let symbol = unsafe { find(name.as_ptr(), CASE_INSENSITIVE) };
        (symbol != 0).then(|| symbol_name(lib, symbol)).flatten()
    };
    known().unwrap_or_else(|| name.to_lowercase())
}

/// Which of `codes` give which symbol without a modifier, with any layout of
/// Hyprland's keyboards: the user can change to another one.
pub(super) fn symbols(codes: &BTreeSet<u32>, keyboards: &Value) -> Result<HashSet<(u32, String)>, String> {
    let keyboards = keyboards.as_list().filter(|k| !k.is_empty()).ok_or("no Hyprland keyboard to check")?;
    let mut layouts = HashSet::new();
    for keyboard in keyboards {
        let name = |key: &&str| match keyboard.get(key) {
            Value::Null => Some(String::new()),
            v => v.as_str().map(String::from),
        };
        let names: Option<Vec<_>> = NAMES.iter().map(name).collect();
        layouts.insert(names.filter(|_| keyboard.as_dict().is_some()).ok_or("cannot read the keyboard layout")?);
    }
    let mut out = HashSet::new();
    for layout in layouts {
        of_layout(codes, layout, &mut out)?;
    }
    Ok(out)
}

fn of_layout(codes: &BTreeSet<u32>, names: Vec<String>, out: &mut HashSet<(u32, String)>) -> Result<(), String> {
    type New = unsafe extern "C" fn(c_int) -> *mut c_void;
    type Keymap = unsafe extern "C" fn(*mut c_void, *const Names, c_int) -> *mut c_void;
    type Unref = unsafe extern "C" fn(*mut c_void);
    type Layouts = unsafe extern "C" fn(*mut c_void, u32) -> u32;
    type Symbols = unsafe extern "C" fn(*mut c_void, u32, u32, u32, *mut *const u32) -> c_int;
    let lib = xkb()?;
    let new_context: Symbol<New> = function(lib, "xkb_context_new")?;
    let new_keymap: Symbol<Keymap> = function(lib, "xkb_keymap_new_from_names")?;
    let layouts: Symbol<Layouts> = function(lib, "xkb_keymap_num_layouts_for_key")?;
    let symbols: Symbol<Symbols> = function(lib, "xkb_keymap_key_get_syms_by_level")?;
    let drop_keymap: Symbol<Unref> = function(lib, "xkb_keymap_unref")?;
    let drop_context: Symbol<Unref> = function(lib, "xkb_context_unref")?;

    let owned: Vec<_> = names.into_iter().map(CString::new).collect::<Result<_, _>>().map_err(|e| e.to_string())?;
    let names = Names(std::array::from_fn(|i| owned[i].as_ptr()));
    // SAFETY: the types are those of xkbcommon.h. The names live until the
    // end, the symbols as long as the keymap, and both objects are given back
    // once.
    unsafe {
        let context = new_context(NO_ENVIRONMENT_NAMES);
        if context.is_null() {
            return Err("cannot create an XKB context".into());
        }
        let keymap = new_keymap(context, &names, 0);
        if keymap.is_null() {
            drop_context(context);
            return Err("cannot resolve the keyboard layout".into());
        }
        for &code in codes {
            for layout in 0..layouts(keymap, code) {
                let mut found = std::ptr::null();
                let n = symbols(keymap, code, layout, 0, &mut found);
                for i in 0..usize::try_from(n).unwrap_or(0) {
                    out.extend(symbol_name(lib, *found.add(i)).map(|name| (code, name)));
                }
            }
        }
        drop_keymap(keymap);
        drop_context(context);
    }
    Ok(())
}
