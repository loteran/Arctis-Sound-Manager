// Package oled is the port of oled_manager.py, oled_renderer.py,
// oled_protocol.py and weather_service.py: the status screen of the base
// stations / DACs with an OLED (Nova Pro Wireless/Wired, Nova Elite/Omni,
// Arctis Pro GameDAC and Wireless).
//
//   - Renderer draws the screen (time, battery, mic, sonar badge, profile,
//     EQ, chat EQ, media, spare battery, ANC, weather; font sizes from the
//     settings; marquee offsets; splash) into a mode-1 Canvas, bit-identical
//     to Pillow. Text uses the glyphs FreeType rendered for Pillow
//     (assets/font.bin.gz), icons the shapes Pillow drew
//     (assets/stamps.bin.gz); assets/gen_assets.py regenerates both.
//   - Protocol builds the HID reports: NovaProtocol (0x93 strips, 0x85
//     brightness, 0x95 return-to-UI, transpose, y offset, unnumbered
//     reports) and SiberiaProtocol (0xD0/0xD1 preamble, 0xD2 frames, five
//     packings).
//   - WeatherService fetches Open-Meteo / Nominatim, cached 30 min.
//   - Manager runs the loops: 5 s refresh, splash, away / timeout dark,
//     keepalive, burn-in shift, vertical and horizontal marquees, wheel
//     wake, the busy circuit breaker. The daemon implements Host (device
//     I/O and state), Settings (*general.Settings) and Session
//     (*session.DesktopSession).
//
// The profile's `oled:` block is read with LoadConfig(profile.File).
package oled
