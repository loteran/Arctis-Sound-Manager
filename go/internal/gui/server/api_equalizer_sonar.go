package server

// Equalizer page backend, part 2: the Sonar side's files (sonar_page.py):
// presets (bundled / own / community / synced), favourites, the active
// preset, macros, Spatial Audio (+ per-preset tuning), Volume Boost, Smart
// Volume, micro processing, Output passthrough, the stream guard and the
// automatic game preset switch.

import (
	"encoding/json"
	"errors"
	"math"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"unicode"

	"github.com/loteran/arctis-sound-manager/go/internal/assets"
	"github.com/loteran/arctis-sound-manager/go/internal/pwconf"
	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
	"github.com/loteran/arctis-sound-manager/go/internal/streamguard"
)

// eqRawPresetsDir is gui/presets (overridable in tests).
var eqRawPresetsDir = func() string { return assets.Dir("ASM_GUI_PRESETS", "gui/presets") }

func eqPresetsDir() string   { return eqCfg("sonar_presets") }
func eqSyncedDir() string    { return eqCfg("sonar_presets_synced") }
func eqCommunityDir() string { return eqCfg("sonar_presets_community") }

// channelTag is _CHANNEL_TAG.
var channelTag = map[string]string{
	"game": "[Game]", "media": "[Game]", "aux": "[Game]",
	"chat": "[Chat]", "micro": "[Mic]", "output": "[Game]",
}

func tagOf(channel string) string {
	if t, ok := channelTag[channel]; ok {
		return t
	}
	return "[Game]"
}

var eqChannels = map[string]bool{"game": true, "media": true, "aux": true, "chat": true, "micro": true, "output": true}

func checkChannel(ch string) error {
	if !eqChannels[ch] {
		return errors.New("unknown channel " + ch)
	}
	return nil
}

// ── presets ─────────────────────────────────────────────────────────────────

type presetEntry struct {
	Name   string
	Path   string
	Origin string // builtin | custom | community | synced
}

// presetList is the ordered {name: path} dict of _list_presets.
type presetList struct {
	list []presetEntry
	idx  map[string]int
}

func (l *presetList) get(name string) (presetEntry, bool) {
	i, ok := l.idx[name]
	if !ok {
		return presetEntry{}, false
	}
	return l.list[i], true
}

func globSorted(dir, pattern string) []string {
	m, _ := filepath.Glob(filepath.Join(dir, pattern))
	out := m[:0]
	for _, p := range m {
		if st, err := os.Lstat(p); err == nil && (st.Mode().IsRegular() || st.Mode()&os.ModeSymlink != 0) {
			out = append(out, p)
		}
	}
	sort.Strings(out)
	return out
}

// eqListPresets is _list_presets(channel).
func eqListPresets(channel string) *presetList {
	tag := tagOf(channel)
	suffix := " " + tag + ".json"
	l := &presetList{idx: map[string]int{}}
	add := func(dir, origin string, overwrite bool) {
		for _, p := range globSorted(dir, "*.json") {
			base := filepath.Base(p)
			if !strings.HasSuffix(base, suffix) {
				continue
			}
			stem := strings.TrimSuffix(base, ".json")
			name := pyfmt.Strip(stem[:len(stem)-len(tag)-1])
			if i, ok := l.idx[name]; ok {
				if overwrite {
					l.list[i] = presetEntry{name, p, origin}
				}
				continue
			}
			l.idx[name] = len(l.list)
			l.list = append(l.list, presetEntry{name, p, origin})
		}
	}
	add(eqRawPresetsDir(), "builtin", true)
	add(eqPresetsDir(), "custom", false)
	add(eqCommunityDir(), "community", false)
	add(eqSyncedDir(), "synced", false)
	return l
}

// eqPresetPath is _preset_path(name, tag).
func eqPresetPath(name, tag string) string {
	safe := strings.ReplaceAll(strings.ReplaceAll(name, "/", "∕"), "\x00", "")
	return filepath.Join(eqPresetsDir(), safe+" "+tag+".json")
}

func fileExists(p string) bool { _, err := os.Stat(p); return err == nil }

func eqIsCustomPreset(channel, name string) bool {
	return fileExists(eqPresetPath(name, tagOf(channel)))
}

// eqBand is EqBand as the page sees it.
type eqBand struct {
	Freq    float64 `json:"freq"`
	Gain    float64 `json:"gain"`
	Q       float64 `json:"q"`
	Type    string  `json:"type"`
	Enabled bool    `json:"enabled"`
}

func (b eqBand) pw() pwconf.EqBand {
	return pwconf.EqBand{Freq: b.Freq, Gain: b.Gain, Q: b.Q, Type: b.Type, Enabled: b.Enabled}
}

func pwBands(bs []eqBand) []pwconf.EqBand {
	out := make([]pwconf.EqBand, len(bs))
	for i, b := range bs {
		out[i] = b.pw()
	}
	return out
}

// clampPresetValue is _clamp_preset_value.
func clampPresetValue(v, lo, hi, def float64) float64 {
	if math.IsNaN(v) || math.IsInf(v, 0) {
		return def
	}
	return math.Max(lo, math.Min(hi, v))
}

func isPyDigits(s string) bool {
	if s == "" {
		return false
	}
	for _, r := range s {
		if !unicode.IsDigit(r) {
			return false
		}
	}
	return true
}

// eqParsePresetData is _parse_preset_data.
func eqParsePresetData(data any) []eqBand {
	payload := data
	if o, ok := data.(*pwconf.Object); ok {
		payload = o.Get("data", data)
	}
	po, _ := payload.(*pwconf.Object)
	eq, _ := po.Get("parametricEQ", nil).(*pwconf.Object)
	type ix struct {
		n int
		f *pwconf.Object
	}
	var items []ix
	if eq != nil {
		for _, k := range eq.Keys {
			if strings.HasPrefix(k, "filter") && isPyDigits(k[6:]) {
				n, err := strconv.Atoi(k[6:])
				if err != nil {
					continue
				}
				f, _ := eq.M[k].(*pwconf.Object)
				items = append(items, ix{n, f})
			}
		}
	}
	sort.SliceStable(items, func(i, j int) bool { return items[i].n < items[j].n })
	bands := []eqBand{}
	for _, it := range items {
		f := it.f
		num := func(key string, def float64) float64 {
			v, ok := pyFloat(f.Get(key, def))
			if !ok {
				return def
			}
			return v
		}
		typ := "peakingEQ"
		if t, ok := f.Get("type", "peakingEQ").(string); ok {
			typ = t
		}
		bands = append(bands, eqBand{
			Freq:    clampPresetValue(num("frequency", 1000), 20, 20000, 1000),
			Gain:    clampPresetValue(num("gain", 0), -12, 12, 0),
			Q:       clampPresetValue(num("qFactor", 0.707), 0.1, 10, 0.707),
			Type:    typ,
			Enabled: pwconf.Truthy(f.Get("enabled", true)),
		})
	}
	return bands
}

// eqParsePresetFile is _parse_preset(path).
func eqParsePresetFile(path string) ([]eqBand, error) {
	v, err := pyLoadFile(path)
	if err != nil {
		return nil, err
	}
	return eqParsePresetData(v), nil
}

var presetMicroKeys = [][2]string{
	{"noiseCancelingState", "noiseCanceling"},
	{"noiseReductionState", "bgReduction"},
	{"impactNoiseReductionState", "impactReduction"},
	{"noiseGateState", "noiseGate"},
	{"volumeStabilizerState", "compressor"},
}

// eqParsePresetMicroProcessing is _parse_preset_micro_processing.
func eqParsePresetMicroProcessing(data any) *pwconf.Object {
	payload := data
	if o, ok := data.(*pwconf.Object); ok {
		payload = o.Get("data", data)
	}
	po, _ := payload.(*pwconf.Object)
	out := pwconf.NewObject()
	for _, kv := range presetMicroKeys {
		state, ok := po.Get(kv[0], nil).(*pwconf.Object)
		if !ok {
			continue
		}
		entry := pwconf.NewObject().Set("enabled", pwconf.Truthy(state.Get("enabled", false)))
		if v, ok := pyFloat(state.Get("value", nil)); ok {
			lo, hi := 0.0, 1.0
			if kv[1] == "noiseGate" {
				lo, hi = -60.0, -10.0
			}
			entry.Set("value", clampPresetValue(v, lo, hi, lo))
		}
		out.Set(kv[1], entry)
	}
	if auto, ok := po.Get("automaticNoiseGateState", nil).(*pwconf.Object); ok {
		if g, ok := out.M["noiseGate"].(*pwconf.Object); ok {
			g.Set("auto", pwconf.Truthy(auto.Get("enabled", false)))
		}
	}
	if nc, ok := out.M["noiseCanceling"].(*pwconf.Object); ok && pwconf.Truthy(nc.Get("enabled", nil)) {
		for _, k := range []string{"bgReduction", "impactReduction"} {
			if e, ok := out.M[k].(*pwconf.Object); ok {
				e.Set("enabled", false)
			}
		}
	}
	return out
}

// ── favourites / active preset / macros ────────────────────────────────────

func eqLoadFavorites(channel string) []any {
	v, err := pyLoadFile(eqCfg(".sonar_favorites_" + channel + ".json"))
	if err != nil {
		return []any{}
	}
	if l, ok := v.([]any); ok {
		return l
	}
	return []any{}
}

func eqSaveFavorites(channel string, names []any) error {
	_ = os.MkdirAll(eqCfg(), 0o755)
	return writeText(eqCfg(".sonar_favorites_"+channel+".json"), pyDumps(names, pyDumpOpts{}))
}

func eqActivePreset(channel string) string {
	b, err := os.ReadFile(eqCfg(".sonar_preset_" + channel))
	if err != nil {
		return "Flat"
	}
	return pyfmt.Strip(string(b))
}

func eqSetActivePreset(channel, name string) error {
	_ = os.MkdirAll(eqCfg(), 0o755)
	return writeText(eqCfg(".sonar_preset_"+channel), name)
}

func eqLoadMacro(channel string) *pwconf.Object {
	if o, ok := pyLoadObject(eqCfg("sonar_macro_" + channel + ".json")); ok {
		return o
	}
	return pwconf.NewObject().Set("basses", 0.0).Set("voix", 0.0).Set("aigus", 0.0)
}

func eqSaveMacro(channel string, v *pwconf.Object) error {
	_ = os.MkdirAll(eqCfg(), 0o755)
	return writeText(eqCfg("sonar_macro_"+channel+".json"), pyDumps(v, pyDumpOpts{}))
}

func macroTriple(o *pwconf.Object) (float64, float64, float64) {
	f := func(k string) float64 {
		v, _ := pyFloat(o.Get(k, 0.0))
		return v
	}
	return f("basses"), f("voix"), f("aigus")
}

// ── Spatial Audio ───────────────────────────────────────────────────────────

var spatialSpeakers = []string{"FC", "FL", "FR", "SL", "SR", "RL", "RR"}

var spatialTuningKeys = []string{"immersion", "distance", "channel_gains"}

func spatialDefaults() *pwconf.Object {
	return pwconf.NewObject().Set("enabled", true).Set("auto", false).Set("mode", "headphones").
		Set("immersion", pwconf.Int("50")).Set("distance", pwconf.Int("50"))
}

func spatialFile(channel string) string {
	suffix := ""
	if channel != "game" {
		suffix = "_" + channel
	}
	return eqCfg("sonar_spatial_audio" + suffix + ".json")
}

// spatialChannelFor is _spatial_channel_for.
func spatialChannelFor(sonarChannel string) string {
	switch sonarChannel {
	case "game":
		return "game"
	case "media", "aux":
		return "media"
	}
	return ""
}

func eqLoadSpatial(channel string) *pwconf.Object {
	if o, ok := pyLoadObject(spatialFile(channel)); ok {
		return objMerge(spatialDefaults(), o)
	}
	return spatialDefaults()
}

func eqSaveSpatial(state *pwconf.Object, channel string) error {
	_ = os.MkdirAll(eqCfg(), 0o755)
	return writeText(spatialFile(channel), pyDumps(state, pyDumpOpts{Indent: 2}))
}

// spatialTuning is _spatial_tuning.
func spatialTuning(state *pwconf.Object) *pwconf.Object {
	gains := pwconf.NewObject()
	if g, ok := state.Get("channel_gains", nil).(*pwconf.Object); ok {
		gains = objCopy(g)
	}
	return pwconf.NewObject().
		Set("immersion", state.Get("immersion", pwconf.Int("50"))).
		Set("distance", state.Get("distance", pwconf.Int("50"))).
		Set("channel_gains", gains)
}

func tuningFile(channel string) string {
	suffix := ""
	if channel != "game" {
		suffix = "_" + channel
	}
	return eqCfg("sonar_spatial_tuning" + suffix + ".json")
}

type tuningStore struct {
	Default *pwconf.Object
	Presets *pwconf.Object
}

func eqLoadTuningStore(channel string) tuningStore {
	st := tuningStore{Presets: pwconf.NewObject()}
	data, ok := pyLoadObject(tuningFile(channel))
	if !ok {
		return st
	}
	if d, ok := data.Get("default", nil).(*pwconf.Object); ok {
		st.Default = d
	}
	if p, ok := data.Get("presets", nil).(*pwconf.Object); ok {
		for _, k := range p.Keys {
			if v, ok := p.M[k].(*pwconf.Object); ok {
				st.Presets.Set(k, v)
			}
		}
	}
	return st
}

func eqSaveTuningStore(st tuningStore, channel string) error {
	_ = os.MkdirAll(eqCfg(), 0o755)
	var def any
	if st.Default != nil {
		def = st.Default
	}
	o := pwconf.NewObject().Set("default", def).Set("presets", st.Presets)
	return writeText(tuningFile(channel), pyDumps(o, pyDumpOpts{Indent: 2, NoASCII: true}))
}

func spatialPresetKey(sonarChannel, preset string) string { return sonarChannel + "/" + preset }

// resolveSpatialTuning is _resolve_spatial_tuning.
func resolveSpatialTuning(st tuningStore, key string, legacy *pwconf.Object) (*pwconf.Object, string) {
	if own, ok := st.Presets.M[key].(*pwconf.Object); ok && own.Len() > 0 {
		return spatialTuning(own), "preset"
	}
	if legacy != nil {
		for _, k := range spatialTuningKeys {
			if _, ok := legacy.M[k]; ok {
				return spatialTuning(legacy), "legacy"
			}
		}
	}
	if st.Default != nil && st.Default.Len() > 0 {
		return spatialTuning(st.Default), "default"
	}
	return nil, "none"
}

// presetLegacySpatial is _preset_legacy_spatial: the Spatial block a preset
// file carries, if any.
func presetLegacySpatial(channel, name string) *pwconf.Object {
	e, ok := eqListPresets(channel).get(name)
	if !ok {
		return nil
	}
	o, ok := pyLoadObject(e.Path)
	if !ok {
		return nil
	}
	settings, _ := o.Get("settings", nil).(*pwconf.Object)
	if !pwconf.Truthy(settings) {
		return nil
	}
	sp, _ := settings.Get("spatial", nil).(*pwconf.Object)
	return sp
}

// stripPresetSpatialTuning is _strip_preset_spatial_tuning.
func stripPresetSpatialTuning(channel, name string) {
	path := eqPresetPath(name, tagOf(channel))
	data, ok := pyLoadObject(path)
	if !ok {
		return
	}
	settings, _ := data.Get("settings", nil).(*pwconf.Object)
	sp, ok := settings.Get("spatial", nil).(*pwconf.Object)
	if !ok {
		return
	}
	has := false
	for _, k := range spatialTuningKeys {
		if _, ok := sp.M[k]; ok {
			has = true
		}
	}
	if !has {
		return
	}
	for _, k := range spatialTuningKeys {
		objDelete(sp, k)
	}
	_ = writeText(path, pyDumps(data, pyDumpOpts{Indent: 2, NoASCII: true}))
}

func presetHasLegacy(sonarChannel, name string) bool {
	if name == "" {
		return false
	}
	data, ok := pyLoadObject(eqPresetPath(name, tagOf(sonarChannel)))
	if !ok {
		return false
	}
	settings, _ := data.Get("settings", nil).(*pwconf.Object)
	sp, ok := settings.Get("spatial", nil).(*pwconf.Object)
	if !ok {
		return false
	}
	for _, k := range spatialTuningKeys {
		if _, ok := sp.M[k]; ok {
			return true
		}
	}
	return false
}

// spatialSetState is SpatialAudioWidget.set_state's file half.
func spatialSetState(state, upd *pwconf.Object, channel string) {
	if upd.Len() == 0 {
		return
	}
	for _, k := range upd.Keys {
		state.Set(k, upd.M[k])
	}
	_ = eqSaveSpatial(state, channel)
}

// spatialInitStore is the first-run part of SpatialAudioWidget.__init__.
func spatialInitStore(channel string) {
	st := eqLoadTuningStore(channel)
	if st.Default == nil {
		st.Default = spatialTuning(eqLoadSpatial(channel))
		_ = eqSaveTuningStore(st, channel)
	}
}

// loadPresetTuning is SpatialAudioWidget.load_preset_tuning; true when the
// state changed (the widget then emits state_changed).
func loadPresetTuning(spChannel, sonarChannel, preset string, legacy *pwconf.Object) bool {
	st := eqLoadTuningStore(spChannel)
	tuning, _ := resolveSpatialTuning(st, spatialPresetKey(sonarChannel, preset), legacy)
	state := eqLoadSpatial(spChannel)
	if tuning == nil || pyEqual(tuning, spatialTuning(state)) {
		return false
	}
	spatialSetState(state, tuning, spChannel)
	return true
}

func hasChannelGains(state *pwconf.Object) bool {
	g, ok := state.Get("channel_gains", nil).(*pwconf.Object)
	if !ok {
		return false
	}
	for _, k := range g.Keys {
		if v, ok := pyFloat(g.M[k]); ok && math.Abs(v) >= 0.05 {
			return true
		}
	}
	return false
}

// ── Boost / Smart Volume / micro processing / passthrough ──────────────────

func boostDefaults() *pwconf.Object { return pwconf.NewObject().Set("enabled", false).Set("db", 0.0) }
func smartDefaults() *pwconf.Object {
	return pwconf.NewObject().Set("enabled", false).Set("level", 0.0).Set("loudness", "balanced")
}

func loadMerged(path string, defaults *pwconf.Object) *pwconf.Object {
	if o, ok := pyLoadObject(path); ok {
		return objMerge(defaults, o)
	}
	return defaults
}

func eqLoadBoost() *pwconf.Object { return loadMerged(eqCfg("sonar_boost.json"), boostDefaults()) }
func eqLoadSmart() *pwconf.Object {
	return loadMerged(eqCfg("sonar_smart_volume.json"), smartDefaults())
}

func eqSaveState(name string, st *pwconf.Object) error {
	_ = os.MkdirAll(eqCfg(), 0o755)
	return writeText(eqCfg(name), pyDumps(st, pyDumpOpts{Indent: 2}))
}

func microDefaults() *pwconf.Object {
	return pwconf.NewObject().
		Set("noiseCanceling", pwconf.NewObject().Set("enabled", false).Set("value", 0.9).Set("engine", "rnnoise")).
		Set("bgReduction", pwconf.NewObject().Set("enabled", false).Set("value", 0.0)).
		Set("impactReduction", pwconf.NewObject().Set("enabled", false).Set("value", 0.0)).
		Set("noiseGate", pwconf.NewObject().Set("enabled", false).Set("value", -60.0).Set("auto", false)).
		Set("compressor", pwconf.NewObject().Set("enabled", false).Set("value", 0.0))
}

// eqLoadMicroProc is _load_micro_proc.
func eqLoadMicroProc() *pwconf.Object {
	res := microDefaults()
	saved, ok := pyLoadObject(eqCfg("sonar_micro_processing.json"))
	if !ok {
		return res
	}
	for _, k := range saved.Keys {
		v := saved.M[k]
		cur, curDict := res.M[k].(*pwconf.Object)
		vd, vDict := v.(*pwconf.Object)
		if curDict && vDict {
			res.Set(k, objMerge(cur, vd))
		} else {
			res.Set(k, v)
		}
	}
	return res
}

func eqSaveMicroProc(st *pwconf.Object) error { return eqSaveState("sonar_micro_processing.json", st) }

func passthroughFile() string { return eqCfg("sonar_output_passthrough.json") }

func eqLoadPassthrough() bool {
	o, ok := pyLoadObject(passthroughFile())
	if !ok {
		return false
	}
	return pwconf.Truthy(o.Get("enabled", false))
}

func eqSavePassthrough(on bool) error {
	mkdirFor(passthroughFile())
	return writeText(passthroughFile(), pyDumps(pwconf.NewObject().Set("enabled", on), pyDumpOpts{}))
}

// ── auto game preset (game_presets.json) ───────────────────────────────────

func gamePresetsFile() string {
	base := os.Getenv("XDG_CONFIG_HOME")
	if base == "" {
		base = filepath.Join(eqHome(), ".config")
	}
	return filepath.Join(base, "arctis_manager", "game_presets.json")
}

func loadGamePresetsConfig() *pwconf.Object {
	cfg := pwconf.NewObject().Set("enabled", false).Set("games", pwconf.NewObject())
	raw, ok := pyLoadObject(gamePresetsFile())
	if !ok {
		return cfg
	}
	cfg.Set("enabled", pwconf.Truthy(raw.Get("enabled", false)))
	if g, ok := raw.Get("games", nil).(*pwconf.Object); ok {
		games := pwconf.NewObject()
		for _, k := range g.Keys {
			if _, ok := g.M[k].(*pwconf.Object); ok {
				games.Set(k, g.M[k])
			}
		}
		cfg.Set("games", games)
	}
	return cfg
}

func saveGamePresetsConfig(cfg *pwconf.Object) error {
	path := gamePresetsFile()
	tmp := path + ".tmp"
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	if err := writeText(tmp, pyDumps(cfg, pyDumpOpts{Indent: 2, NoASCII: true})); err != nil {
		return err
	}
	return os.Rename(tmp, path)
}

// ── custom preset files ─────────────────────────────────────────────────────

// eqSaveCustomPreset is _save_custom_preset.
func eqSaveCustomPreset(channel, name string, bands []eqBand, macros *pwconf.Object, settings *pwconf.Object) (string, error) {
	tag := tagOf(channel)
	if err := os.MkdirAll(eqPresetsDir(), 0o755); err != nil {
		return "", err
	}
	eq := pwconf.NewObject()
	for i, b := range bands {
		eq.Set("filter"+strconv.Itoa(i+1), pwconf.NewObject().
			Set("enabled", b.Enabled).
			Set("qFactor", pyRound(b.Q, 4)).
			Set("frequency", pyRound(b.Freq, 2)).
			Set("gain", pyRound(b.Gain, 4)).
			Set("type", b.Type))
	}
	data := pwconf.NewObject().Set("parametricEQ", eq)
	if macros != nil && macros.Len() > 0 {
		m := pwconf.NewObject()
		for _, k := range macros.Keys {
			f, _ := pyFloat(macros.M[k])
			m.Set(k, pyRound(f, 2))
		}
		data.Set("macros", m)
	}
	if settings != nil && settings.Len() > 0 {
		data.Set("settings", settings)
	}
	path := eqPresetPath(name, tag)
	return path, writeText(path, pyDumps(data, pyDumpOpts{Indent: 2, NoASCII: true}))
}

// channelWidgets: which settings sub-widgets a channel tab has.
func hasSpatial(ch string) bool { return ch == "game" || ch == "media" || ch == "aux" }
func hasBoost(ch string) bool {
	return ch == "game" || ch == "media" || ch == "aux" || ch == "chat"
}

// presetSettings is the settings block _write_preset saves.
func presetSettings(ch string) *pwconf.Object {
	s := pwconf.NewObject()
	if hasSpatial(ch) {
		s.Set("spatial", eqLoadSpatial(spatialChannelFor(ch)))
	}
	if hasBoost(ch) {
		s.Set("boost", eqLoadBoost())
		s.Set("smart_volume", eqLoadSmart())
	}
	return s
}

// favsView is the favourites with their "user preset" flag.
func favsView(channel string, favs []any) []map[string]any {
	out := []map[string]any{}
	for _, f := range favs {
		name, _ := f.(string)
		out = append(out, map[string]any{"name": jsVal(f), "custom": name != "" && eqIsCustomPreset(channel, name)})
	}
	return out
}

func favIndex(favs []any, name string) int {
	for i, f := range favs {
		if s, ok := f.(string); ok && s == name {
			return i
		}
	}
	return -1
}

// ── API ─────────────────────────────────────────────────────────────────────

type chArgs struct {
	Channel string `json:"channel"`
	Name    string `json:"name"`
}

func decodeCh(raw json.RawMessage) (chArgs, error) {
	var a chArgs
	if err := json.Unmarshal(raw, &a); err != nil {
		return a, err
	}
	return a, checkChannel(a.Channel)
}

// channelState is what a channel tab needs to draw itself.
func channelState(ch string) map[string]any {
	active := eqActivePreset(ch)
	bands := []eqBand{}
	if e, ok := eqListPresets(ch).get(active); ok {
		if b, err := eqParsePresetFile(e.Path); err == nil {
			bands = b
		}
	}
	m := eqLoadMacro(ch)
	st := map[string]any{
		"channel": ch,
		"active":  active,
		"favs":    favsView(ch, eqLoadFavorites(ch)),
		"bands":   bands,
		"macros":  jsVal(m),
	}
	if hasSpatial(ch) {
		st["spatial"] = jsVal(eqLoadSpatial(spatialChannelFor(ch)))
	}
	if hasBoost(ch) {
		st["boost"] = jsVal(eqLoadBoost())
		st["smart"] = jsVal(eqLoadSmart())
	}
	if ch == "output" {
		st["passthrough"] = eqLoadPassthrough()
	}
	return st
}

func init() {
	// equalizer.sonar.init → every channel tab's state plus the page-wide
	// switches (SonarPage.__init__, including SpatialAudioWidget's first-run
	// tuning default).
	Handle("equalizer.sonar.init", func(s *Server, _ json.RawMessage) (any, error) {
		spatialInitStore("game")
		spatialInitStore("media")
		chans := map[string]any{}
		for _, ch := range []string{"game", "media", "aux", "chat", "micro", "output"} {
			chans[ch] = channelState(ch)
		}
		micro := channelState("micro")
		micro["processing"] = jsVal(eqLoadMicroProc())
		chans["micro"] = micro
		gcfg, _ := streamguard.LoadConfig(streamguard.ConfigFile(eqHome()), streamguard.NewLogger(streamguard.WARNING))
		eqInitOutputTarget(s)
		return map[string]any{
			"channels":          chans,
			"guard":             map[string]any{"enabled": gcfg.Enabled, "channels": gcfg.Channels},
			"auto_game_preset":  pwconf.Truthy(loadGamePresetsConfig().Get("enabled", false)),
			"safe_mode":         fileExists(eqCfg("filter_chain_safe_mode.json")),
			"has_spatial":       true, // device_state.get_spatial_engine() in the GUI process
			"micro_conf_exists": fileExists(filepath.Join(eqHome(), ".config", "pipewire", "filter-chain.conf.d", "sonar-micro-eq.conf")),
			"plugins":           eqPluginState(),
		}, nil
	})
	// equalizer.sonar.channel {channel} → one tab's state again.
	Handle("equalizer.sonar.channel", func(s *Server, raw json.RawMessage) (any, error) {
		a, err := decodeCh(raw)
		if err != nil {
			return nil, err
		}
		return channelState(a.Channel), nil
	})
	// equalizer.sonar.presets {channel} → the search window's list:
	// own presets, then community, then SteelSeries' (_PresetSearchDialog).
	Handle("equalizer.sonar.presets", func(s *Server, raw json.RawMessage) (any, error) {
		a, err := decodeCh(raw)
		if err != nil {
			return nil, err
		}
		l := eqListPresets(a.Channel)
		var own, shared, rest []map[string]any
		ownDir, commDir := filepath.Clean(eqPresetsDir()), filepath.Clean(eqCommunityDir())
		for _, e := range l.list {
			item := map[string]any{"name": e.Name}
			switch filepath.Dir(e.Path) {
			case ownDir:
				item["origin"] = "custom"
				own = append(own, item)
			case commDir:
				item["origin"] = "community"
				shared = append(shared, item)
			default:
				item["origin"] = "builtin"
				rest = append(rest, item)
			}
		}
		byName := func(x []map[string]any) {
			sort.SliceStable(x, func(i, j int) bool { return x[i]["name"].(string) < x[j]["name"].(string) })
		}
		byName(own)
		byName(shared)
		out := append(append(append([]map[string]any{}, own...), shared...), rest...)
		return out, nil
	})
	// equalizer.sonar.preset_delete {channel, name}: the search window's
	// "delete" (own and community presets only).
	Handle("equalizer.sonar.preset_delete", func(s *Server, raw json.RawMessage) (any, error) {
		a, err := decodeCh(raw)
		if err != nil {
			return nil, err
		}
		e, ok := eqListPresets(a.Channel).get(a.Name)
		if !ok {
			return false, nil
		}
		d := filepath.Dir(e.Path)
		if d != filepath.Clean(eqPresetsDir()) && d != filepath.Clean(eqCommunityDir()) {
			return false, nil
		}
		if err := os.Remove(e.Path); err != nil && !os.IsNotExist(err) {
			return nil, err
		}
		return true, nil
	})
	// equalizer.sonar.load {channel, name}: _PresetBar._load_and_emit and
	// everything its signals do in SonarChannelWidget / SonarMicroWidget.
	Handle("equalizer.sonar.load", func(s *Server, raw json.RawMessage) (any, error) {
		a, err := decodeCh(raw)
		if err != nil {
			return nil, err
		}
		return eqLoadAndEmit(a.Channel, a.Name), nil
	})
	// equalizer.sonar.favorites {channel, favs} → saves; returns the view.
	Handle("equalizer.sonar.favorites", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Channel string   `json:"channel"`
			Favs    []string `json:"favs"`
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		if err := checkChannel(a.Channel); err != nil {
			return nil, err
		}
		l := make([]any, len(a.Favs))
		for i, f := range a.Favs {
			l[i] = f
		}
		if err := eqSaveFavorites(a.Channel, l); err != nil {
			return nil, err
		}
		return favsView(a.Channel, l), nil
	})
	// equalizer.sonar.star {channel}: _on_star.
	Handle("equalizer.sonar.star", func(s *Server, raw json.RawMessage) (any, error) {
		a, err := decodeCh(raw)
		if err != nil {
			return nil, err
		}
		favs := eqLoadFavorites(a.Channel)
		if a.Name != "" && favIndex(favs, a.Name) < 0 {
			favs = append(favs, a.Name)
			if err := eqSaveFavorites(a.Channel, favs); err != nil {
				return nil, err
			}
		}
		return favsView(a.Channel, favs), nil
	})
	// equalizer.sonar.delete_custom {channel, name}: a favourite slot's
	// "delete" (_on_delete_custom) → {favs, active}.
	Handle("equalizer.sonar.delete_custom", func(s *Server, raw json.RawMessage) (any, error) {
		a, err := decodeCh(raw)
		if err != nil {
			return nil, err
		}
		path := eqPresetPath(a.Name, tagOf(a.Channel))
		if fileExists(path) {
			_ = os.Remove(path)
		}
		var favs []any
		for _, f := range eqLoadFavorites(a.Channel) {
			if str, ok := f.(string); !ok || str != a.Name {
				favs = append(favs, f)
			}
		}
		if favs == nil {
			favs = []any{}
		}
		if err := eqSaveFavorites(a.Channel, favs); err != nil {
			return nil, err
		}
		active := eqActivePreset(a.Channel)
		if active == a.Name {
			active = "Flat"
			_ = eqSetActivePreset(a.Channel, "Flat")
		}
		return map[string]any{"favs": favsView(a.Channel, favs), "active": active}, nil
	})
	// equalizer.sonar.macro {channel, basses, voix, aigus}: _save_macro.
	Handle("equalizer.sonar.macro", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Channel             string
			Basses, Voix, Aigus float64
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		if err := checkChannel(a.Channel); err != nil {
			return nil, err
		}
		return true, eqSaveMacro(a.Channel, pwconf.NewObject().Set("basses", a.Basses).Set("voix", a.Voix).Set("aigus", a.Aigus))
	})
	// equalizer.sonar.save {channel, name, bands, macros, quick}: _write_preset.
	// quick: only when the active preset is the user's own (#152) → {saved}.
	Handle("equalizer.sonar.save", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Channel string    `json:"channel"`
			Name    string    `json:"name"`
			Quick   bool      `json:"quick"`
			Bands   []eqBand  `json:"bands"`
			Macros  []float64 `json:"macros"`
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		if err := checkChannel(a.Channel); err != nil {
			return nil, err
		}
		name := a.Name
		if a.Quick {
			name = eqActivePreset(a.Channel)
			// a.Name is what the page shows: never write its bands over
			// another preset that became active meanwhile.
			if name == "" || (a.Name != "" && a.Name != name) || !eqIsCustomPreset(a.Channel, name) {
				return map[string]any{"saved": false}, nil
			}
		}
		if len(a.Macros) != 3 {
			return nil, errors.New("macros: want 3 values")
		}
		macros := pwconf.NewObject().Set("basses", a.Macros[0]).Set("voix", a.Macros[1]).Set("aigus", a.Macros[2])
		settings := presetSettings(a.Channel)
		if _, err := eqSaveCustomPreset(a.Channel, name, a.Bands, macros, settings); err != nil {
			return nil, err
		}
		_ = eqSetActivePreset(a.Channel, name)
		return map[string]any{"saved": true, "name": name, "favs": favsView(a.Channel, eqLoadFavorites(a.Channel))}, nil
	})
	// equalizer.spatial.set {channel, key, value, speaker}: SpatialAudioWidget
	// slots (_on_toggle, _on_auto, _on_mode, _on_slider, _on_channel_gain,
	// _reset_channel_gains) → {state, changed}.
	Handle("equalizer.spatial.set", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Channel string          `json:"channel"`
			Key     string          `json:"key"`
			Value   json.RawMessage `json:"value"`
			Speaker string          `json:"speaker"`
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		if a.Channel != "game" && a.Channel != "media" {
			return nil, errors.New("spatial: channel must be game or media")
		}
		st := eqLoadSpatial(a.Channel)
		var b bool
		var f float64
		var str string
		changed := true
		switch a.Key {
		case "enabled", "auto":
			if err := json.Unmarshal(a.Value, &b); err != nil {
				return nil, err
			}
			st.Set(a.Key, b)
		case "mode":
			if err := json.Unmarshal(a.Value, &str); err != nil {
				return nil, err
			}
			cur := "headphones"
			if m, _ := st.Get("mode", nil).(string); m == "speakers" {
				cur = "speakers"
			}
			if str == cur {
				changed = false
				break
			}
			st.Set("mode", str)
		case "immersion", "distance":
			if err := json.Unmarshal(a.Value, &f); err != nil {
				return nil, err
			}
			st.Set(a.Key, int(f))
		case "gain":
			if err := json.Unmarshal(a.Value, &f); err != nil {
				return nil, err
			}
			gains := pwconf.NewObject()
			if g, ok := st.Get("channel_gains", nil).(*pwconf.Object); ok {
				gains = objCopy(g)
			}
			gains.Set(a.Speaker, f)
			st.Set("channel_gains", gains)
		case "reset_gains":
			if !hasChannelGains(st) {
				changed = false
				break
			}
			g := pwconf.NewObject()
			for _, ch := range spatialSpeakers {
				g.Set(ch, 0.0)
			}
			st.Set("channel_gains", g)
		default:
			return nil, errors.New("spatial: unknown key " + a.Key)
		}
		if changed {
			if err := eqSaveSpatial(st, a.Channel); err != nil {
				return nil, err
			}
		}
		return map[string]any{"state": jsVal(st), "changed": changed}, nil
	})
	// equalizer.spatial.menu {channel, sonar_channel, name} → what the ⋮ menu
	// offers (_open_save_menu).
	Handle("equalizer.spatial.menu", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Channel      string `json:"channel"`
			SonarChannel string `json:"sonar_channel"`
			Name         string `json:"name"`
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		st := eqLoadTuningStore(a.Channel)
		hasOwn := false
		if a.Name != "" {
			_, inStore := st.Presets.M[spatialPresetKey(a.SonarChannel, a.Name)]
			hasOwn = inStore || presetHasLegacy(a.SonarChannel, a.Name)
		}
		return map[string]any{"has_own": hasOwn}, nil
	})
	// equalizer.spatial.tuning {op, channel, sonar_channel, name}:
	// save_tuning_for_preset / save_tuning_for_all / forget_preset_tuning →
	// {state, changed}.
	Handle("equalizer.spatial.tuning", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Op           string `json:"op"`
			Channel      string `json:"channel"`
			SonarChannel string `json:"sonar_channel"`
			Name         string `json:"name"`
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		if a.Channel != "game" && a.Channel != "media" {
			return nil, errors.New("spatial: channel must be game or media")
		}
		state := eqLoadSpatial(a.Channel)
		st := eqLoadTuningStore(a.Channel)
		changed := false
		switch a.Op {
		case "save_preset":
			if a.Name == "" {
				break
			}
			st.Presets.Set(spatialPresetKey(a.SonarChannel, a.Name), spatialTuning(state))
			if err := eqSaveTuningStore(st, a.Channel); err != nil {
				return nil, err
			}
		case "save_all":
			st.Default = spatialTuning(state)
			prefix := a.SonarChannel + "/"
			for _, k := range append([]string{}, st.Presets.Keys...) {
				if strings.HasPrefix(k, prefix) {
					objDelete(st.Presets, k)
				}
			}
			if err := eqSaveTuningStore(st, a.Channel); err != nil {
				return nil, err
			}
			tag := tagOf(a.SonarChannel)
			files, _ := filepath.Glob(filepath.Join(eqPresetsDir(), "* "+tag+".json"))
			for _, f := range files {
				base := filepath.Base(f)
				stripPresetSpatialTuning(a.SonarChannel, base[:len(base)-len(" "+tag+".json")])
			}
		case "forget":
			if a.Name == "" {
				break
			}
			objDelete(st.Presets, spatialPresetKey(a.SonarChannel, a.Name))
			if err := eqSaveTuningStore(st, a.Channel); err != nil {
				return nil, err
			}
			stripPresetSpatialTuning(a.SonarChannel, a.Name)
			if st.Default != nil && st.Default.Len() > 0 && !pyEqual(st.Default, spatialTuning(state)) {
				spatialSetState(state, objCopy(st.Default), a.Channel)
				changed = true
			}
		default:
			return nil, errors.New("spatial: unknown op " + a.Op)
		}
		return map[string]any{"state": jsVal(state), "changed": changed}, nil
	})
	// equalizer.boost.set {enabled?, db?} / equalizer.smart.set {enabled?,
	// level?, loudness?}: BoostVolumeWidget / SmartVolumeWidget slots.
	Handle("equalizer.boost.set", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Enabled *bool    `json:"enabled"`
			DB      *float64 `json:"db"`
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		st := eqLoadBoost()
		if a.Enabled != nil {
			st.Set("enabled", *a.Enabled)
		}
		if a.DB != nil {
			st.Set("db", *a.DB)
		}
		return jsVal(st), eqSaveState("sonar_boost.json", st)
	})
	Handle("equalizer.smart.set", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Enabled  *bool    `json:"enabled"`
			Level    *float64 `json:"level"`
			Loudness *string  `json:"loudness"`
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		st := eqLoadSmart()
		if a.Enabled != nil {
			st.Set("enabled", *a.Enabled)
		}
		if a.Loudness != nil {
			st.Set("loudness", *a.Loudness)
		}
		if a.Level != nil {
			st.Set("level", *a.Level)
		}
		return jsVal(st), eqSaveState("sonar_smart_volume.json", st)
	})
	// equalizer.micro.set {changes: [[key, field, value], ...]}: the micro
	// cards' edits, saved with _save_micro_proc.
	Handle("equalizer.micro.set", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Changes [][3]any `json:"changes"`
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		st := eqLoadMicroProc()
		for _, c := range a.Changes {
			key, _ := c[0].(string)
			field, _ := c[1].(string)
			sub, ok := st.M[key].(*pwconf.Object)
			if !ok {
				sub = pwconf.NewObject()
				st.Set(key, sub)
			}
			switch field {
			case "enabled", "auto":
				b, _ := c[2].(bool)
				sub.Set(field, b)
			case "value":
				f, _ := c[2].(float64)
				sub.Set(field, f)
			case "engine":
				str, _ := c[2].(string)
				sub.Set(field, str)
			default:
				return nil, errors.New("micro: unknown field " + field)
			}
		}
		return jsVal(st), eqSaveMicroProc(st)
	})
	// equalizer.output.passthrough {enabled}: _save_output_passthrough.
	Handle("equalizer.output.passthrough", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Enabled bool `json:"enabled"`
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		return true, eqSavePassthrough(a.Enabled)
	})
	// equalizer.reapply_overrides {timeout}: pw_utils.reapply_routing_overrides.
	Handle("equalizer.reapply_overrides", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Timeout float64 `json:"timeout"`
		}
		_ = json.Unmarshal(raw, &a)
		if a.Timeout <= 0 {
			a.Timeout = 6.0
		}
		return eqTools(s.Log).ReapplyRoutingOverrides(a.Timeout), nil
	})
	// equalizer.guard.set {enabled, channels}: _StreamGuardBar._on_changed.
	Handle("equalizer.guard.set", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Enabled  bool     `json:"enabled"`
			Channels []string `json:"channels"`
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		if err := streamguard.SaveConfig(streamguard.NewGuardConfig(a.Enabled, a.Channels), streamguard.ConfigFile(eqHome())); err != nil {
			s.Log.Warn("Could not save stream guard config: " + err.Error())
		}
		return true, nil
	})
	// equalizer.autogame.set {enabled}: game_presets.set_enabled.
	Handle("equalizer.autogame.set", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Enabled bool `json:"enabled"`
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		cfg := loadGamePresetsConfig()
		cfg.Set("enabled", a.Enabled)
		if err := saveGamePresetsConfig(cfg); err != nil {
			s.Log.Warn("could not save " + gamePresetsFile() + ": " + err.Error())
		}
		return true, nil
	})
	// equalizer.safemode → armed (the on-disk marker).
	Handle("equalizer.safemode", func(s *Server, _ json.RawMessage) (any, error) {
		return fileExists(eqCfg("filter_chain_safe_mode.json")), nil
	})
}

// eqLoadAndEmit is _load_and_emit plus its listeners: active preset,
// Spatial tuning (Game/Media/Aux), macros, Boost/Smart Volume settings and
// the micro processing a Sonar preset carries.
func eqLoadAndEmit(ch, name string) map[string]any {
	e, ok := eqListPresets(ch).get(name)
	if !ok {
		return map[string]any{"ok": false}
	}
	data, err := pyLoadFile(e.Path)
	if err != nil {
		return map[string]any{"ok": false}
	}
	bands := eqParsePresetData(data)
	_ = eqSetActivePreset(ch, name)
	out := map[string]any{"ok": true, "name": name, "bands": bands}
	obj, _ := data.(*pwconf.Object)

	// preset_selected → SonarChannelWidget._on_preset_selected
	if hasSpatial(ch) {
		sp := spatialChannelFor(ch)
		changed := loadPresetTuning(sp, ch, name, presetLegacySpatial(ch, name))
		out["spatial"] = map[string]any{"changed": changed, "state": jsVal(eqLoadSpatial(sp))}
	}
	// macros_loaded → _MacroSliders.set_values(emit=False)
	m := pwconf.NewObject()
	if mac, ok := obj.Get("macros", nil).(*pwconf.Object); ok && mac.Len() > 0 {
		m.Set("basses", mac.Get("basses", 0.0)).Set("voix", mac.Get("voix", 0.0)).Set("aigus", mac.Get("aigus", 0.0))
	} else {
		m.Set("basses", 0.0).Set("voix", 0.0).Set("aigus", 0.0)
	}
	_ = eqSaveMacro(ch, m)
	out["macros"] = jsVal(m)
	// settings_loaded → _on_settings_loaded (Boost / Smart Volume only)
	if set, ok := obj.Get("settings", nil).(*pwconf.Object); ok && set.Len() > 0 && hasBoost(ch) {
		if b, ok := set.M["boost"].(*pwconf.Object); ok && b.Len() > 0 {
			st := eqLoadBoost()
			for _, k := range b.Keys {
				st.Set(k, b.M[k])
			}
			_ = eqSaveState("sonar_boost.json", st)
		}
		if b, ok := set.M["smart_volume"].(*pwconf.Object); ok && b.Len() > 0 {
			st := eqLoadSmart()
			for _, k := range b.Keys {
				st.Set(k, b.M[k])
			}
			_ = eqSaveState("sonar_smart_volume.json", st)
		}
	}
	if hasBoost(ch) {
		out["boost"] = jsVal(eqLoadBoost())
		out["smart"] = jsVal(eqLoadSmart())
	}
	// processing_loaded → SonarMicroWidget._on_preset_processing
	if ch == "micro" {
		proc := eqParsePresetMicroProcessing(data)
		if proc.Len() > 0 {
			st := eqLoadMicroProc()
			for _, k := range proc.Keys {
				sub, ok := st.M[k].(*pwconf.Object)
				if !ok {
					sub = pwconf.NewObject()
					st.Set(k, sub)
				}
				vals := proc.M[k].(*pwconf.Object)
				for _, f := range vals.Keys {
					sub.Set(f, vals.M[f])
				}
			}
			_ = eqSaveMicroProc(st)
			out["processing"] = jsVal(st)
		}
	}
	return out
}

// ListPresetNames is list(_list_presets(channel).keys()): every preset's
// name for a channel, in the order the preset picker shows them.
func ListPresetNames(channel string) []string {
	l := eqListPresets(channel)
	out := make([]string, 0, len(l.list))
	for _, e := range l.list {
		out = append(out, e.Name)
	}
	return out
}
