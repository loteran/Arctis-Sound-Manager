use asm_base::{Clock, RealClock, Value, pyfmt};
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};
use std::time::Duration;

const NOMINATIM_URL: &str = "https://nominatim.openstreetmap.org/search";
const OPEN_METEO_URL: &str = "https://api.open-meteo.com/v1/forecast";
const TIMEOUT: Duration = Duration::from_secs(8);
const USER_AGENT: &str = "ArctisWeather/1.0";
/// How long a reading is good for, and how long to wait after a failure.
const TTL: f64 = 1800.0;
const RETRY: f64 = 60.0;

/// A reading, as the screen shows it.
#[derive(Clone, Debug, PartialEq)]
pub struct WeatherData {
    pub temp: f64,
    /// "°C" or "°F".
    pub unit_label: &'static str,
    pub condition: &'static str,
    /// 0 sun, 1 cloud, 2 rain, 3 snow, 4 fog, 5 storm.
    pub icon_id: u8,
    pub city: String,
}

impl WeatherData {
    pub(crate) fn temp_text(&self) -> String {
        format_g(self.temp) + self.unit_label
    }
}

/// Python's `format(x, "g")`.
pub(crate) fn format_g(x: f64) -> String {
    let scientific = format!("{x:.5e}");
    let Some((mantissa, exp)) = scientific.split_once('e').and_then(|(m, e)| Some((m, e.parse::<i32>().ok()?))) else {
        return x.to_string().to_lowercase();
    };
    let trim = |s: &str| s.trim_end_matches('0').trim_end_matches('.').to_string();
    if (-4..6).contains(&exp) {
        let fixed = format!("{x:.*}", (5 - exp) as usize);
        return if fixed.contains('.') { trim(&fixed) } else { fixed };
    }
    let sign = if exp < 0 { '-' } else { '+' };
    format!("{}e{sign}{:02}", trim(mantissa), exp.abs())
}

/// Label and icon of a WMO weather code.
fn wmo(code: i64) -> (&'static str, u8) {
    match code {
        0 => ("Clear", 0),
        1 => ("Mostly clear", 0),
        2 => ("Partly cloudy", 1),
        3 => ("Overcast", 1),
        45 => ("Fog", 4),
        48 => ("Icy fog", 4),
        51 => ("Lt drizzle", 2),
        53 => ("Drizzle", 2),
        55 => ("Hvy drizzle", 2),
        61 => ("Lt rain", 2),
        63 => ("Rain", 2),
        65 => ("Hvy rain", 2),
        71 => ("Lt snow", 3),
        73 => ("Snow", 3),
        75 => ("Hvy snow", 3),
        77 => ("Snow grains", 3),
        80 | 81 => ("Showers", 2),
        82 => ("Hvy showers", 2),
        85 => ("Snow shower", 3),
        86 => ("Hvy snow shower", 3),
        95 => ("Thunderstorm", 5),
        96 | 99 => ("T-storm+hail", 5),
        _ => ("Unknown", 1),
    }
}

/// A place found by its name.
#[derive(Clone, Debug, PartialEq)]
pub struct GeoResult {
    pub lat: f64,
    pub lon: f64,
    pub display_name: String,
}

/// Fetches a URL.
pub(crate) type Fetch = Box<dyn Fn(&str) -> Result<Vec<u8>, String> + Send + Sync>;

pub(crate) fn http_get(url: &str) -> Result<Vec<u8>, String> {
    let agent: ureq::Agent =
        ureq::Agent::config_builder().timeout_global(Some(TIMEOUT)).user_agent(USER_AGENT).build().into();
    let mut response = agent.get(url).call().map_err(|e| e.to_string())?;
    response.body_mut().read_to_vec().map_err(|e| e.to_string())
}

#[derive(Default)]
struct Cache {
    reading: Option<WeatherData>,
    /// Until then `reading` is the answer.
    good_until: Option<f64>,
}

/// The current weather from Open-Meteo, places from Nominatim.
pub struct WeatherService {
    fetch: Fetch,
    clock: Arc<dyn Clock>,
    cache: Mutex<Cache>,
}

impl Default for WeatherService {
    fn default() -> Self {
        Self::new()
    }
}

/// urllib's `quote_plus`.
fn quote(s: &str) -> String {
    let mut out = String::new();
    for b in s.bytes() {
        match b {
            b'a'..=b'z' | b'A'..=b'Z' | b'0'..=b'9' | b'-' | b'_' | b'.' | b'~' => out.push(b.into()),
            b' ' => out.push('+'),
            _ => out += &format!("%{b:02X}"),
        }
    }
    out
}

fn url(base: &str, query: &[(&str, &str)]) -> String {
    let query: Vec<String> = query.iter().map(|(k, v)| format!("{k}={}", quote(v))).collect();
    format!("{base}?{}", query.join("&"))
}

fn number(v: &Value) -> Result<f64, String> {
    pyfmt::float_of(v).ok_or_else(|| format!("not a number: {}", pyfmt::repr(v)))
}

impl WeatherService {
    pub fn new() -> WeatherService {
        Self::with(Box::new(http_get), Arc::new(RealClock))
    }

    pub(crate) fn with(fetch: Fetch, clock: Arc<dyn Clock>) -> WeatherService {
        WeatherService { fetch, clock, cache: Mutex::default() }
    }

    fn cache(&self) -> MutexGuard<'_, Cache> {
        self.cache.lock().unwrap_or_else(PoisonError::into_inner)
    }

    fn json(&self, url: &str) -> Result<Value, String> {
        let body = (self.fetch)(url)?;
        Value::loads(&String::from_utf8_lossy(&body)).map_err(|e| e.to_string())
    }

    /// The best match for a place's name; None without one or on a failure.
    pub fn geocode(&self, city: &str) -> Option<GeoResult> {
        let find = || {
            let found = self.json(&url(NOMINATIM_URL, &[("q", city), ("format", "json"), ("limit", "1")]))?;
            let Some(first) = found.as_list().ok_or("not a list")?.first() else { return Ok(None) };
            let name = first.get("display_name").as_str().unwrap_or(city);
            Ok(Some(GeoResult {
                lat: number(first.get("lat"))?,
                lon: number(first.get("lon"))?,
                display_name: pyfmt::strip(name.split(',').next().unwrap_or(name)).to_string(),
            }))
        };
        find().unwrap_or_else(|e: String| {
            log::warn!("Geocoding failed for {}: {e}", pyfmt::repr_str(city));
            None
        })
    }

    fn query(&self, lat: &Value, lon: &Value, units: &str, city: &str) -> Result<WeatherData, String> {
        let (unit, unit_label) = if units == "celsius" { ("celsius", "°C") } else { ("fahrenheit", "°F") };
        let data = self.json(&url(
            OPEN_METEO_URL,
            &[
                ("latitude", &pyfmt::str(lat)),
                ("longitude", &pyfmt::str(lon)),
                ("current", "temperature_2m,weathercode"),
                ("temperature_unit", unit),
                ("timezone", "auto"),
                ("forecast_days", "1"),
            ],
        ))?;
        // A reading left out counts as 0; one that is null is an error.
        let zero = Value::Int(0);
        let (mut temp, mut code) = (&zero, &zero);
        if let Some(current) = data.as_dict().ok_or("not an object")?.get("current") {
            let current = current.as_dict().ok_or("current is not an object")?;
            temp = current.get("temperature_2m").unwrap_or(&zero);
            code = current.get("weathercode").unwrap_or(&zero);
        }
        let temp = number(temp)?;
        let (condition, icon_id) = wmo(pyfmt::int_of(code).ok_or("weathercode is not a number")?);
        // Correctly rounded, as Python's round(x, 1).
        let temp = format!("{temp:.1}").parse().unwrap_or(temp);
        Ok(WeatherData { temp, unit_label, condition, icon_id, city: city.into() })
    }

    /// The weather at a place; the last reading while it is fresh or no newer
    /// one can be had.
    pub fn get(&self, lat: &Value, lon: &Value, units: &str, city: &str) -> Option<WeatherData> {
        {
            let cache = self.cache();
            if cache.good_until.is_some_and(|t| self.clock.monotonic() < t) {
                return cache.reading.clone();
            }
        }
        let result = self.query(lat, lon, units, city);
        let mut cache = self.cache();
        let keep = match result {
            Ok(reading) => {
                cache.reading = Some(reading);
                TTL
            }
            Err(e) => {
                log::warn!("Weather fetch failed: {e}");
                RETRY
            }
        };
        cache.good_until = Some(self.clock.monotonic() + keep);
        cache.reading.clone()
    }

    /// Makes the next [`get`](Self::get) fetch.
    pub fn invalidate(&self) {
        self.cache().good_until = None;
    }
}
