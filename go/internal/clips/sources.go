package clips

// clip_capture.py, the half that needs no GStreamer: which app a clip is
// about, which monitors to record, the pipeline description, the X11
// fallback region, and the post-save remux and announcement.

import (
	"encoding/json"
	"fmt"
	"log/slog"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"sort"
	"strconv"
	"strings"
	"unicode"

	"github.com/loteran/arctis-sound-manager/go/internal/general"
	"github.com/loteran/arctis-sound-manager/go/internal/pw"
	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

const (
	PortalResponseTimeoutS = 120
	CaptureClientName      = "Arctis Sound Manager"
	CaptureAppID           = "com.github.loteran.arctis-sound-manager.clip"
	ClipStreamPrefix       = "asm-clip-"
	ProcessedMicSource     = "effect_output.sonar-micro-eq"
	DefaultFPS             = 60
	CPUDefaultFPS          = 30
	paInvalidIndex         = 0xFFFFFFFF
)

// FPSChoices are the capture rates offered.
var FPSChoices = []int{15, 30, 60}

// Encoder is one H.264 encoder candidate.
type Encoder struct {
	Element string
	Props   string // {gop} and {kbps} placeholders
	NeedsGL bool
}

// Encoders in preference order.
var Encoders = []Encoder{
	{"nvh264enc", "preset=low-latency-hq gop-size={gop} bitrate={kbps}", true},
	{"vah264enc", "key-int-max={gop} bitrate={kbps}", false},
	{"vah264lpenc", "key-int-max={gop} bitrate={kbps}", false},
	{"x264enc", "speed-preset=veryfast tune=zerolatency key-int-max={gop} bitrate={kbps}", false},
	{"openh264enc", "key-int-max={gop} bitrate={kbps}", false},
}

var gpuEncoders = map[string]bool{"nvh264enc": true, "vah264enc": true, "vah264lpenc": true}

// SonarMonitor is (track name, monitor source).
type SonarMonitor struct{ Track, Monitor string }

var SonarMonitors = []SonarMonitor{
	{"game", "Arctis_Game.monitor"},
	{"chat", "Arctis_Chat.monitor"},
	{"media", "Arctis_Media.monitor"},
}

// AudioTrack is (track name, PulseAudio source).
type AudioTrack struct {
	Name   string `json:"name"`
	Source string `json:"source"`
}

// NoSonarTracks is what is recorded when no Sonar channel exists.
var NoSonarTracks = []AudioTrack{{"game", "@DEFAULT_MONITOR@"}}

var notAGame = []string{
	"firefox", "chromium", "chrome", "brave", "vivaldi", "librewolf", "epiphany",
	"discord", "vesktop", "armcord", "spotify", "vlc", "mpv", "telegram",
	"speech-dispatcher", "obs", "asm-gui", "plasmashell", "kdeconnect", "zapzap",
	"haruna", "celluloid", "totem", "smplayer", "dragon", "dragonplayer",
	"elisa", "audacious", "strawberry", "clementine", "rhythmbox",
	"steam", "steamwebhelper",
	"rustdesk", "anydesk", "teamviewer", "remmina", "krdc",
	"webrtc voiceengine",
	"asm", "arctis", "notification", "notifications", "canberra", "libcanberra",
	"kded", "kded6", "kwin", "kwin_wayland", "xdg-desktop-portal",
}

var gameSinkNames = []string{"Arctis_Game", "effect_input.sonar-game-eq"}

var gameRuntimeHints = []string{
	"steamapps", "proton", "wine", "lutris", "heroic", "bottles",
	"/steam/", "gamescope", "vkd3d", "dxvk",
}

// HasGameRuntimeHint reports whether a process's cmdline + environ (lower
// case) show a game runtime: Proton, Wine, a Steam library, a launcher…
func HasGameRuntimeHint(haystack string) bool {
	for _, h := range gameRuntimeHints {
		if strings.Contains(haystack, h) {
			return true
		}
	}
	return false
}

// ClientList is pulsectl's client_list(): each audio-server client's
// properties (a variable for tests).
var ClientList = func() ([]map[string]string, error) {
	b, err := pactlJSON("list", "clients")
	if err != nil {
		return nil, err
	}
	var raw []struct {
		Props map[string]any `json:"properties"`
	}
	if err := json.Unmarshal(b, &raw); err != nil {
		return nil, err
	}
	out := make([]map[string]string, 0, len(raw))
	for _, c := range raw {
		out = append(out, strProps(c.Props))
	}
	return out, nil
}

// pyLower is str.lower (full Unicode, incl. the few expanding mappings).
func pyLower(s string) string { return strings.ToLower(s) }

// isAlnum is str.isalnum for one character.
func isAlnum(r rune) bool {
	return unicode.IsLetter(r) || unicode.IsDigit(r) || unicode.In(r, unicode.Nl, unicode.No)
}

// IsNotAGame is _is_not_a_game.
func IsNotAGame(name string) bool {
	var b strings.Builder
	for _, c := range pyLower(name) {
		if isAlnum(c) {
			b.WriteRune(c)
		} else {
			b.WriteByte(' ')
		}
	}
	words := strings.Fields(b.String())
	if len(words) == 0 {
		return true
	}
	normalised := strings.Join(words, " ")
	for _, blocked := range notAGame {
		if strings.ContainsAny(blocked, " -") {
			if strings.Contains(normalised, strings.ReplaceAll(blocked, "-", " ")) {
				return true
			}
		} else if slices.Contains(words, blocked) {
			return true
		}
	}
	return false
}

// CaptureStreamProperties is the pulsesrc stream-properties for a track.
func CaptureStreamProperties(track string) string {
	return fmt.Sprintf("props,application.id=(string)%s.%s,node.name=(string)%s%s,state.restore-target=(string)false",
		CaptureAppID, track, ClipStreamPrefix, track)
}

// TrackLabel turns an application name into a track name.
func TrackLabel(app string) string {
	var b strings.Builder
	for _, c := range pyLower(pyfmt.Strip(strings.TrimSuffix(app, ".exe"))) {
		if isAlnum(c) {
			b.WriteRune(c)
		} else {
			b.WriteByte('_')
		}
	}
	var parts []string
	for _, p := range strings.Split(b.String(), "_") {
		if p != "" {
			parts = append(parts, p)
		}
	}
	if len(parts) == 0 {
		return "app"
	}
	return strings.Join(parts, "_")
}

// UniqueTracks drops repeated sources and makes names distinct.
func UniqueTracks(tracks []AudioTrack) []AudioTrack {
	seenSrc := map[string]bool{}
	seenLbl := map[string]bool{}
	var out []AudioTrack
	for _, t := range tracks {
		if seenSrc[t.Source] {
			continue
		}
		seenSrc[t.Source] = true
		unique, suffix := t.Name, 2
		for seenLbl[unique] {
			unique, suffix = fmt.Sprintf("%s_%d", t.Name, suffix), suffix+1
		}
		seenLbl[unique] = true
		out = append(out, AudioTrack{unique, t.Source})
	}
	return out
}

// TrackTitle is _track_title: google_chrome → Google Chrome.
func TrackTitle(track string) string { return pyTitle(strings.ReplaceAll(track, "_", " ")) }

// pyTitle is str.title.
func pyTitle(s string) string {
	var b strings.Builder
	prevCased := false
	for _, r := range s {
		cased := unicode.IsUpper(r) || unicode.IsLower(r) || unicode.IsTitle(r)
		if prevCased {
			b.WriteRune(unicode.ToLower(r))
		} else {
			b.WriteRune(unicode.ToTitle(r))
		}
		prevCased = cased
	}
	return b.String()
}

// ── the audio graph, through pactl ──────────────────────────────────────────

// PulseStream is the part of a pulsectl sink-input detection reads.
type PulseStream struct {
	Index  int64             `json:"index"`
	Sink   int64             `json:"sink"`
	Client int64             `json:"client"`
	Corked bool              `json:"corked"`
	Props  map[string]string `json:"proplist"`
}

// Pulse is the PulseAudio state detection and source resolution read. Each
// method is one pactl call; a variable so tests can stand in for it.
type Pulse interface {
	Sinks() ([]pw.Sink, error)
	Sources() ([]pw.Sink, error)
	SinkInputs() ([]PulseStream, error)
	ClientProps(index int64) (map[string]string, error)
	DefaultSource() (string, error)
}

// NewPulse is the live pactl-backed Pulse.
var NewPulse = func() Pulse { return &pactlPulse{} }

type pactlPulse struct {
	clients map[int64]map[string]string
}

func pactlJSON(args ...string) ([]byte, error) {
	r, err := Run(10, append([]string{"pactl", "--format=json"}, args...)...)
	if err != nil {
		return nil, err
	}
	if r.Code != 0 {
		return nil, fmt.Errorf("pactl %s: exit %d", strings.Join(args, " "), r.Code)
	}
	return r.Stdout, nil
}

func (p *pactlPulse) Sinks() ([]pw.Sink, error) {
	b, err := pactlJSON("list", "sinks")
	if err != nil {
		return nil, err
	}
	return pw.ParseSinks(b)
}

func (p *pactlPulse) Sources() ([]pw.Sink, error) {
	b, err := pactlJSON("list", "sources")
	if err != nil {
		return nil, err
	}
	return pw.ParseSinks(b)
}

type rawStream struct {
	Index  int64          `json:"index"`
	Sink   *int64         `json:"sink"`
	Client any            `json:"client"`
	Corked bool           `json:"corked"`
	Props  map[string]any `json:"properties"`
}

func anyIndex(v any) int64 {
	switch x := v.(type) {
	case float64:
		return int64(x)
	case string:
		if n, err := strconv.ParseInt(x, 10, 64); err == nil {
			return n
		}
	}
	return paInvalidIndex
}

func strProps(m map[string]any) map[string]string {
	out := map[string]string{}
	for k, v := range m {
		switch x := v.(type) {
		case string:
			out[k] = x
		default:
			b, _ := json.Marshal(x)
			out[k] = string(b)
		}
	}
	return out
}

func (p *pactlPulse) SinkInputs() ([]PulseStream, error) {
	b, err := pactlJSON("list", "sink-inputs")
	if err != nil {
		return nil, err
	}
	var raw []rawStream
	if err := json.Unmarshal(b, &raw); err != nil {
		return nil, err
	}
	out := make([]PulseStream, 0, len(raw))
	for _, r := range raw {
		s := PulseStream{Index: r.Index, Sink: paInvalidIndex, Client: anyIndex(r.Client), Corked: r.Corked, Props: strProps(r.Props)}
		if r.Sink != nil {
			s.Sink = *r.Sink
		}
		out = append(out, s)
	}
	return out, nil
}

func (p *pactlPulse) ClientProps(index int64) (map[string]string, error) {
	if p.clients == nil {
		b, err := pactlJSON("list", "clients")
		if err != nil {
			return nil, err
		}
		var raw []struct {
			Index int64          `json:"index"`
			Props map[string]any `json:"properties"`
		}
		if err := json.Unmarshal(b, &raw); err != nil {
			return nil, err
		}
		p.clients = map[int64]map[string]string{}
		for _, c := range raw {
			p.clients[c.Index] = strProps(c.Props)
		}
	}
	c, ok := p.clients[index]
	if !ok {
		return nil, fmt.Errorf("no client %d", index)
	}
	return c, nil
}

func (p *pactlPulse) DefaultSource() (string, error) {
	b, err := pactlJSON("info")
	if err != nil {
		return "", err
	}
	var si pw.ServerInfo
	if err := json.Unmarshal(b, &si); err != nil {
		return "", err
	}
	if si.DefaultSourceName == nil {
		return "", nil
	}
	return *si.DefaultSourceName, nil
}

// ProcCmdline / ProcEnviron read /proc (variables for tests).
var ProcCmdline = func(pid int) string {
	b, err := os.ReadFile(fmt.Sprintf("/proc/%d/cmdline", pid))
	if err != nil {
		return ""
	}
	return pyLower(strings.ReplaceAll(strings.ToValidUTF8(string(b), "�"), "\x00", " "))
}

var ProcEnviron = func(pid int) string {
	b, err := os.ReadFile(fmt.Sprintf("/proc/%d/environ", pid))
	if err != nil {
		return ""
	}
	return pyLower(strings.ReplaceAll(strings.ToValidUTF8(string(b), "�"), "\x00", "\n"))
}

// ProcessEnvironDict is a process's environment, case preserved.
func ProcessEnvironDict(pid int) map[string]string {
	b, err := os.ReadFile(fmt.Sprintf("/proc/%d/environ", pid))
	if err != nil {
		return map[string]string{}
	}
	env := map[string]string{}
	for _, item := range strings.Split(string(b), "\x00") {
		k, v, ok := strings.Cut(item, "=")
		if ok && k != "" {
			env[strings.ToValidUTF8(k, "�")] = strings.ToValidUTF8(v, "�")
		}
	}
	return env
}

func isAudible(si PulseStream) bool {
	return !si.Corked && si.Sink != paInvalidIndex
}

func clientProps(p Pulse, si PulseStream) map[string]string {
	if si.Client == paInvalidIndex {
		return map[string]string{}
	}
	props, err := p.ClientProps(si.Client)
	if err != nil || props == nil {
		return map[string]string{}
	}
	return props
}

func streamLabel(si PulseStream) string {
	name := si.Props["application.name"]
	if name == "" {
		name = si.Props["application.process.binary"]
	}
	return pyfmt.Strip(strings.TrimSuffix(name, ".exe"))
}

// pyIntProp is int(props.get(key, "")): ok=false when it would raise.
func pyIntProp(props map[string]string, key string) (int, bool) {
	return pyfmt.Int(props[key])
}

// DetectGameProcess names the app a clip is most likely about, and its pid
// (-1 when unknown). ok=false when nothing matches.
func DetectGameProcess(strict bool) (string, int, bool) {
	p := NewPulse()
	pidOf := func(si PulseStream) int {
		for _, props := range []map[string]string{si.Props, nil} {
			if props == nil {
				props = clientProps(p, si)
			}
			if n, ok := pyIntProp(props, "application.process.id"); ok {
				return n
			}
		}
		return -1
	}
	all, err := p.SinkInputs()
	if err != nil {
		slog.Debug("game detection failed", "err", err)
		return "", -1, false
	}
	var streams []PulseStream
	for _, si := range all {
		if isAudible(si) {
			streams = append(streams, si)
		}
	}
	sinks, err := p.Sinks()
	if err != nil {
		slog.Debug("game detection failed", "err", err)
		return "", -1, false
	}
	gameSinks := map[int64]bool{}
	for _, s := range sinks {
		name := s.Props["node.name"]
		if name == "" {
			name = s.Name
		}
		if slices.Contains(gameSinkNames, name) {
			gameSinks[s.Index] = true
		}
	}
	for _, si := range streams {
		if !gameSinks[si.Sink] {
			continue
		}
		if name := streamLabel(si); name != "" && !IsNotAGame(name) {
			return name, pidOf(si), true
		}
	}
	for _, si := range streams {
		pid := pidOf(si)
		if pid == -1 {
			continue
		}
		hay := ProcCmdline(pid) + ProcEnviron(pid)
		for _, hint := range gameRuntimeHints {
			if strings.Contains(hay, hint) {
				if name := streamLabel(si); name != "" && !IsNotAGame(name) {
					return name, pid, true
				}
				break
			}
		}
	}
	if strict {
		return "", -1, false
	}
	for _, si := range streams {
		if name := streamLabel(si); name != "" && !IsNotAGame(name) {
			return name, pidOf(si), true
		}
	}
	return "", -1, false
}

// GameName names the game a clip is about ("" when none). It is
// DetectGame unless the program installs a better one: asm-gui and
// asm-clipd use gamepresets.GameName, which takes the title from Steam,
// Heroic or Lutris and prefers a launched game over a plain app on the Game
// channel.
var GameName = DetectGame

// DetectGame is detect_game(strict): the name, "" when none.
func DetectGame(strict bool) string {
	name, _, _ := DetectGameProcess(strict)
	return name
}

// PassthroughSinkName is external_output.passthrough_sink_name (a variable:
// it reads ASM's own settings files).
var PassthroughSinkName = func(sinks []pw.Sink) string {
	home := Home()
	return pw.NewTools(filepath.Join(home, ".config", "arctis_manager")).PassthroughSinkName(sinks)
}

// MicroInputSource is general_settings.micro_input_source (a variable).
var MicroInputSource = func() string {
	v, _ := general.Load(slog.Default(), nil).Get("micro_input_source").(string)
	return v
}

// ResolveAudioSources chooses which monitors to record.
func ResolveAudioSources() []AudioTrack {
	p := NewPulse()
	fallback := func(err error) []AudioTrack {
		slog.Warn("could not resolve audio sources", "err", err)
		return append([]AudioTrack(nil), NoSonarTracks...)
	}
	sinkList, err := p.Sinks()
	if err != nil {
		return fallback(err)
	}
	sinks := map[int64]pw.Sink{}
	var sinkOrder []int64
	present := map[string]bool{}
	for _, s := range sinkList {
		if _, dup := sinks[s.Index]; !dup {
			sinkOrder = append(sinkOrder, s.Index)
		}
		sinks[s.Index] = s
	}
	for _, s := range sinks {
		present[s.Name] = true
	}
	inputs, err := p.SinkInputs()
	if err != nil {
		return fallback(err)
	}
	apps := map[int64][]string{}
	var appOrder []int64
	for _, si := range inputs {
		name := si.Props["application.name"]
		if name == "" {
			name = si.Props["application.process.binary"]
		}
		if _, ok := sinks[si.Sink]; name != "" && ok {
			if _, seen := apps[si.Sink]; !seen {
				appOrder = append(appOrder, si.Sink)
			}
			apps[si.Sink] = append(apps[si.Sink], name)
		}
	}
	var tracks []AudioTrack
	sonar := map[string]bool{}
	for _, m := range SonarMonitors {
		base := strings.TrimSuffix(m.Monitor, ".monitor")
		sonar[base] = true
		if present[base] {
			tracks = append(tracks, AudioTrack{m.Track, m.Monitor})
		}
	}
	vals := make([]pw.Sink, 0, len(sinkOrder))
	for _, idx := range sinkOrder {
		vals = append(vals, sinks[idx])
	}
	heldFree := PassthroughSinkName(vals)
	for _, idx := range appOrder {
		sink := sinks[idx]
		if sonar[sink.Name] || (heldFree != "" && sink.Name == heldFree) {
			continue
		}
		names := uniqSorted(apps[idx])
		tracks = append(tracks, AudioTrack{TrackLabel(names[0]), sink.Name + ".monitor"})
	}
	if len(tracks) == 0 {
		tracks = append(tracks, NoSonarTracks...)
	}
	mic, err := defaultMicrophone(p)
	if err != nil {
		return fallback(err)
	}
	if mic != "" {
		tracks = append(tracks, AudioTrack{"mic", mic})
	}
	if out := UniqueTracks(tracks); len(out) > 0 {
		return out
	}
	return append([]AudioTrack(nil), NoSonarTracks...)
}

// uniqSorted is sorted(set(names)) (code-point order, like Python).
func uniqSorted(names []string) []string {
	set := map[string]bool{}
	var out []string
	for _, n := range names {
		if !set[n] {
			set[n] = true
			out = append(out, n)
		}
	}
	sort.Slice(out, func(i, j int) bool { return pyLess(out[i], out[j]) })
	return out
}

// pyLess compares by code point (Go's < compares UTF-8 bytes, which orders
// the same way for valid UTF-8).
func pyLess(a, b string) bool { return a < b }

func defaultMicrophone(p Pulse) (string, error) {
	chosen := func() (s string) {
		defer func() {
			if recover() != nil {
				s = ""
			}
		}()
		return MicroInputSource()
	}()
	all, err := p.Sources()
	if err != nil {
		return "", err
	}
	for _, s := range all {
		if s.Name == ProcessedMicSource {
			return s.Name, nil
		}
	}
	var sources []pw.Sink
	for _, s := range all {
		if !strings.HasSuffix(s.Name, ".monitor") && s.Props["device.class"] != "monitor" && !strings.HasPrefix(s.Name, "effect_") {
			sources = append(sources, s)
		}
	}
	if len(sources) == 0 {
		return "", nil
	}
	if chosen != "" && chosen != "__auto__" && chosen != "__manual__" {
		for _, s := range sources {
			if chosen == s.Name || chosen == s.Props["node.name"] {
				return s.Name, nil
			}
		}
	}
	isBT := func(s pw.Sink) bool {
		return strings.HasPrefix(s.Name, "bluez_") || s.Props["device.api"] == "bluez5" || s.Props["device.bus"] == "bluetooth"
	}
	var wired []pw.Sink
	for _, s := range sources {
		if !isBT(s) {
			wired = append(wired, s)
		}
	}
	if len(wired) == 0 {
		slog.Info("only Bluetooth microphones available — leaving the mic track out rather than forcing the headset off A2DP")
		return "", nil
	}
	def, err := p.DefaultSource()
	if err == nil {
		for _, s := range wired {
			if s.Name == def {
				return s.Name, nil
			}
		}
	}
	return wired[0].Name, nil
}

// AudioSourceIDs is the node index per source name (-1: not there).
func AudioSourceIDs(names []string) map[string]int64 {
	out := map[string]int64{}
	srcs, err := NewPulse().Sources()
	byName := map[string]int64{}
	if err == nil {
		for _, s := range srcs {
			byName[s.Name] = s.Index
		}
	}
	for _, n := range names {
		if id, ok := byName[n]; ok && err == nil {
			out[n] = id
		} else {
			out[n] = -1
		}
	}
	return out
}

// SonarSinksPresent is whether any Sonar channel exists right now.
func SonarSinksPresent() bool {
	sinks, err := NewPulse().Sinks()
	if err != nil {
		return false
	}
	present := map[string]bool{}
	for _, s := range sinks {
		present[s.Name] = true
	}
	for _, m := range SonarMonitors {
		if present[strings.TrimSuffix(m.Monitor, ".monitor")] {
			return true
		}
	}
	return false
}

// ── pipeline description ────────────────────────────────────────────────────

// ConvertChain is the colour-convert stage(s), tried in order.
func ConvertChain(needsGL bool, maxFPS int) []string {
	ceiling := fmt.Sprintf(",max-framerate=%d/1", maxFPS)
	sys := "videoconvert ! video/x-raw,format=NV12" + ceiling
	if !needsGL {
		return []string{sys}
	}
	return []string{"glupload ! glcolorconvert ! video/x-raw(memory:GLMemory),format=NV12" + ceiling, sys}
}

// VideoBranch is the video half of the capture pipeline.
func VideoBranch(source, convert, encoder string) []string {
	return []string{
		source,
		"! " + convert + " ! " + encoder,
		"! h264parse config-interval=-1",
		"! video/x-h264,stream-format=avc,alignment=au",
		"! appsink name=video emit-signals=true sync=false max-buffers=0 drop=false",
	}
}

// AudioBranch is one pulsesrc → opus → appsink branch.
func AudioBranch(name, source string) string {
	return fmt.Sprintf("pulsesrc device=%s provide-clock=false client-name=\"%s\" stream-properties=\"%s\" "+
		"! audioconvert ! audioresample ! audio/x-raw,rate=48000,channels=2 "+
		"! opusenc bitrate=128000 "+
		"! appsink name=audio_%s emit-signals=true sync=false max-buffers=0 drop=false",
		source, CaptureClientName, CaptureStreamProperties(name), name)
}

// PortalSource is the pipewiresrc source for a portal stream.
func PortalSource(fd int, node uint32) string {
	return fmt.Sprintf("pipewiresrc name=screen fd=%d path=%d do-timestamp=true keepalive-time=1000", fd, node)
}

// X11Source is the ximagesrc source for the no-portal fallback.
func X11Source(region *[4]int, maxFPS int) string {
	props := "use-damage=false show-pointer=true do-timestamp=true"
	if region != nil {
		props += fmt.Sprintf(" startx=%d starty=%d endx=%d endy=%d", region[0], region[1], region[2], region[3])
	}
	return fmt.Sprintf("ximagesrc name=screen %s ! video/x-raw,framerate=%d/1", props, maxFPS)
}

// PickEncoder is (encoder description, needs GL) for the best available one.
func PickEncoder(have func(string) bool, gop, kbps int) (string, bool, error) {
	for _, e := range Encoders {
		if have(e.Element) {
			p := strings.ReplaceAll(strings.ReplaceAll(e.Props, "{gop}", strconv.Itoa(gop)), "{kbps}", strconv.Itoa(kbps))
			return e.Element + " " + p, e.NeedsGL, nil
		}
	}
	return "", false, &Unavailable{"No usable H.264 encoder (looked for nvh264enc, vah264enc, x264enc)."}
}

// DefaultFPSFor is the ceiling to record at when none was chosen.
func DefaultFPSFor(have func(string) bool) int {
	for _, e := range Encoders {
		if have(e.Element) {
			if gpuEncoders[e.Element] {
				return DefaultFPS
			}
			return CPUDefaultFPS
		}
	}
	return CPUDefaultFPS
}

// Unavailable is ClipCaptureUnavailable.
type Unavailable struct{ Msg string }

func (e *Unavailable) Error() string { return e.Msg }

// ── X11 fallback ────────────────────────────────────────────────────────────

var (
	monitorRe = regexp.MustCompile(`(\*)?\S*\s+(\d+)/\d+x(\d+)/\d+\+(\d+)\+(\d+)`)
	pointerRe = regexp.MustCompile(`x:(\d+)\s+y:(\d+)`)
)

// ParseX11Region picks the monitor from `xrandr --listactivemonitors`
// output and an optional pointer position: (startx, starty, endx, endy).
func ParseX11Region(out string, pointer *[2]int) *[4]int {
	type mon struct {
		primary    bool
		x, y, w, h int
	}
	var monitors []mon
	for _, line := range pyfmt.Splitlines(out) {
		m := monitorRe.FindStringSubmatch(line)
		if m == nil {
			continue
		}
		a, _ := strconv.Atoi(m[2])
		b, _ := strconv.Atoi(m[3])
		c, _ := strconv.Atoi(m[4])
		d, _ := strconv.Atoi(m[5])
		monitors = append(monitors, mon{m[1] != "", c, d, a, b})
	}
	if len(monitors) == 0 {
		return nil
	}
	var chosen *mon
	if pointer != nil {
		px, py := pointer[0], pointer[1]
		for i := range monitors {
			mo := &monitors[i]
			if mo.x <= px && px < mo.x+mo.w && mo.y <= py && py < mo.y+mo.h {
				chosen = mo
				break
			}
		}
	}
	if chosen == nil {
		chosen = &monitors[0]
		for i := range monitors {
			if monitors[i].primary {
				chosen = &monitors[i]
				break
			}
		}
	}
	return &[4]int{chosen.x, chosen.y, chosen.x + chosen.w - 1, chosen.y + chosen.h - 1}
}

// ParsePointer reads `xdotool getmouselocation`.
func ParsePointer(out string) *[2]int {
	m := pointerRe.FindStringSubmatch(out)
	if m == nil {
		return nil
	}
	x, _ := strconv.Atoi(m[1])
	y, _ := strconv.Atoi(m[2])
	return &[2]int{x, y}
}

// X11CaptureRegion is the monitor to record on X11, nil for the whole screen.
func X11CaptureRegion() *[4]int {
	if Which("xrandr") == "" {
		return nil
	}
	r, err := Run(3, "xrandr", "--listactivemonitors")
	if err != nil {
		return nil
	}
	var pointer *[2]int
	if Which("xdotool") != "" {
		if pr, err := Run(2, "xdotool", "getmouselocation"); err == nil {
			pointer = ParsePointer(string(pr.Stdout))
		}
	}
	return ParseX11Region(string(r.Stdout), pointer)
}

// ── after a save ────────────────────────────────────────────────────────────

// FinishArgv is the ffmpeg remux naming the tracks and setting the default
// (_finish_matroska); nil when there is nothing to do. sizes is the encoded
// bytes held per audio track (same order as the audio tracks in order).
func FinishArgv(ffmpeg, path string, order []string, sizes map[string]int) ([]string, string, int) {
	var audio []string
	for _, t := range order {
		if t != "video" {
			audio = append(audio, t)
		}
	}
	if ffmpeg == "" || len(audio) == 0 {
		return nil, "", -1
	}
	argv := []string{ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", path, "-map", "0", "-c", "copy"}
	for i, t := range audio {
		argv = append(argv, fmt.Sprintf("-metadata:s:a:%d", i), "title="+TrackTitle(t))
	}
	loudest := -1
	if len(audio) > 1 {
		best := -1
		for i, t := range audio {
			if best < 0 || sizes[t] > best {
				best, loudest = sizes[t], i
			}
		}
		argv = append(argv, "-disposition:a", "0", fmt.Sprintf("-disposition:a:%d", loudest), "default")
	}
	temp := path + ".tagged.mkv"
	return append(argv, temp), temp, loudest
}

func finishMatroska(path string, order []string, frames map[string][]Frame) {
	sizes := map[string]int{}
	for t, fr := range frames {
		for _, f := range fr {
			sizes[t] += len(f.Payload)
		}
	}
	argv, temp, loudest := FinishArgv(Which("ffmpeg"), path, order, sizes)
	if argv == nil {
		return
	}
	r, err := Run(60, argv...)
	if err != nil {
		slog.Debug("could not name the clip's tracks", "err", err)
		os.Remove(temp)
		return
	}
	if r.Code != 0 || fileSize(temp) <= 0 {
		slog.Debug("could not name the clip's tracks", "stderr", truncate(pyfmt.Strip(string(r.Stderr)), 200))
		os.Remove(temp)
		return
	}
	if err := os.Rename(temp, path); err != nil {
		slog.Debug("could not name the clip's tracks", "err", err)
		os.Remove(temp)
		return
	}
	var audio []string
	for _, t := range order {
		if t != "video" {
			audio = append(audio, TrackTitle(t))
		}
	}
	def := ""
	if loudest >= 0 {
		def = " (default: " + audio[loudest] + ")"
	}
	slog.Info("clip tracks: " + strings.Join(audio, ", ") + def)
}

// AnnounceArgv is what announce_clip runs: the notification, then the
// first sound player that starts (candidates in order).
func AnnounceArgv(path string, seconds float64, game string) ([]string, [][]string) {
	body := pyFixed(seconds, 0) + "s"
	if game != "" {
		body += " · " + game
	}
	notify := []string{"notify-send", "--app-name=Arctis Sound Manager", "--icon=media-record",
		"--expire-time=4000", "Clip saved", body + "\n" + filepath.Base(path)}
	var players [][]string
	for _, cand := range []string{
		"/usr/share/sounds/freedesktop/stereo/camera-shutter.oga",
		"/usr/share/sounds/freedesktop/stereo/screen-capture.oga",
		"/usr/share/sounds/freedesktop/stereo/message.oga",
	} {
		if !exists(cand) {
			continue
		}
		for _, player := range []string{"paplay", "pw-play", "canberra-gtk-play"} {
			if player == "canberra-gtk-play" {
				players = append(players, []string{player, "-f", cand})
			} else {
				players = append(players, []string{player, cand})
			}
		}
	}
	return notify, players
}

// AnnounceClip says a clip was taken (clip_capture.announce_clip).
func AnnounceClip(path string, seconds float64, game string) {
	notify, players := AnnounceArgv(path, seconds, game)
	if err := Spawn(false, notify...); err != nil {
		slog.Debug("no desktop notification", "err", err)
	}
	for _, argv := range players {
		if Spawn(false, argv...) == nil {
			return
		}
	}
	slog.Debug("no sound player or cue file available for the clip cue")
}

// ClipFileName is clip_<stamp>[_<game>].mkv for a save at stamp
// ("%Y-%m-%d_%H-%M-%S").
func ClipFileName(stamp, game string) string {
	label := ""
	if game != "" {
		label = "_" + strings.ReplaceAll(game, " ", "_")
	}
	return "clip_" + stamp + label + ".mkv"
}
