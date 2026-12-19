package pwconf

import (
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
)

func writePlain(path, text string) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	return os.WriteFile(path, []byte(text), 0o644)
}

func bandsJSON(bands []EqBand) []any {
	out := make([]any, 0, len(bands))
	for _, b := range bands {
		out = append(out, NewObject().Set("freq", b.Freq).Set("gain", b.Gain).Set("q", b.Q).
			Set("type", b.Type).Set("enabled", b.Enabled))
	}
	return out
}

// SaveEQState is _save_eq_state (sonar_eq_state_<channel>.json).
func (e *Env) SaveEQState(channel string, bands []EqBand, basses, voix, aigus, boost float64, smartVolume any) {
	data := NewObject().Set("bands", bandsJSON(bands)).Set("basses_db", basses).Set("voix_db", voix).
		Set("aigus_db", aigus).Set("boost_db", boost).Set("smart_volume", smartVolume)
	if err := writeAtomic(e.eqStatePath(channel), JSONDumpsIndent2(data), true); err != nil {
		e.log().Warn("Could not save EQ state", "channel", channel, "err", err)
	}
}

// EQState is what _load_eq_state returns.
type EQState struct {
	Bands                              []EqBand
	BassesDB, VoixDB, AigusDB, BoostDB float64
	SmartVolume                        any // *Object or nil
}

func loadBands(raw any) ([]EqBand, bool) {
	l, ok := raw.([]any)
	if !ok {
		return nil, false
	}
	bands := []EqBand{}
	for _, it := range l {
		o, ok := it.(*Object)
		if !ok {
			return nil, false
		}
		f, err1 := pyFloatOf(o.Get("freq", 1000.0))
		g, err2 := pyFloatOf(o.Get("gain", 0.0))
		q, err3 := pyFloatOf(o.Get("q", 0.7071))
		if err1 != nil || err2 != nil || err3 != nil {
			return nil, false
		}
		bands = append(bands, EqBand{f, g, q, pyStrOf(o.Get("type", "peakingEQ")), Truthy(o.Get("enabled", true))})
	}
	return bands, true
}

func loadMacros(raw *Object) ([4]float64, bool) {
	var out [4]float64
	for i, k := range []string{"basses_db", "voix_db", "aigus_db", "boost_db"} {
		v, err := pyFloatOf(raw.Get(k, 0.0))
		if err != nil {
			return out, false
		}
		out[i] = v
	}
	return out, true
}

func loadJSONObject(path string) (*Object, bool) {
	s, err := readText(path)
	if err != nil {
		return nil, false
	}
	v, err := JSONLoads(s)
	if err != nil {
		return nil, false
	}
	o, ok := v.(*Object)
	return o, ok
}

// LoadEQState is _load_eq_state; nil when missing or malformed.
func (e *Env) LoadEQState(channel string) *EQState {
	raw, ok := loadJSONObject(e.eqStatePath(channel))
	if !ok {
		return nil
	}
	bands, ok := loadBands(raw.Get("bands", nil))
	if !ok {
		return nil
	}
	m, ok := loadMacros(raw)
	if !ok {
		return nil
	}
	sv := raw.Get("smart_volume", nil)
	if _, isObj := sv.(*Object); sv != nil && !isObj {
		sv = nil
	}
	return &EQState{bands, m[0], m[1], m[2], m[3], sv}
}

// SaveMicroState is _save_micro_state (sonar_micro_state.json).
func (e *Env) SaveMicroState(bands []EqBand, basses, voix, aigus, boost float64, nc, nr any) {
	if !Truthy(nc) {
		nc = NewObject()
	}
	if !Truthy(nr) {
		nr = NewObject()
	}
	data := NewObject().Set("bands", bandsJSON(bands)).Set("basses_db", basses).Set("voix_db", voix).
		Set("aigus_db", aigus).Set("boost_db", boost).Set("noise_canceling", nc).Set("noise_reduction", nr)
	if err := writeAtomic(e.microStatePath(), JSONDumpsIndent2(data), true); err != nil {
		e.log().Warn("Could not save micro EQ state", "err", err)
	}
}

// MicroState is what _load_micro_state returns.
type MicroState struct {
	Bands                              []EqBand
	BassesDB, VoixDB, AigusDB, BoostDB float64
	NoiseCanceling                     *Object
	NoiseReduction                     *Object
}

func sanitizeNRSub(raw any, def float64) (*Object, bool) {
	if raw == nil {
		return NewObject().Set("enabled", false).Set("value", def), true
	}
	o, ok := raw.(*Object)
	if !ok {
		return nil, false
	}
	v, err := pyFloatOf(o.Get("value", def))
	if err != nil {
		return nil, false
	}
	return NewObject().Set("enabled", Truthy(o.Get("enabled", false))).Set("value", v), true
}

// LoadMicroState is _load_micro_state; nil when missing or malformed.
func (e *Env) LoadMicroState() *MicroState {
	raw, ok := loadJSONObject(e.microStatePath())
	if !ok {
		return nil
	}
	bands, ok := loadBands(raw.Get("bands", nil))
	if !ok {
		return nil
	}
	m, ok := loadMacros(raw)
	if !ok {
		return nil
	}
	nc := NewObject()
	switch x := raw.Get("noise_canceling", nil).(type) {
	case nil:
	case *Object:
		v, err := pyFloatOf(x.Get("value", 0.9))
		if err != nil {
			return nil
		}
		nc.Set("enabled", Truthy(x.Get("enabled", false))).Set("value", v).
			Set("engine", pyStrOf(x.Get("engine", "rnnoise")))
	default:
		return nil
	}
	nrRaw := NewObject()
	switch x := raw.Get("noise_reduction", nil).(type) {
	case nil:
	case *Object:
		nrRaw = x
	default:
		return nil
	}
	nr := NewObject()
	for _, kd := range []struct {
		k string
		d float64
	}{{"bgReduction", 0.0}, {"impactReduction", 0.0}, {"noiseGate", -40.0}, {"compressor", 0.0}} {
		sub, ok := sanitizeNRSub(nrRaw.Get(kd.k, nil), kd.d)
		if !ok {
			return nil
		}
		nr.Set(kd.k, sub)
	}
	return &MicroState{bands, m[0], m[1], m[2], m[3], nc, nr}
}

// BackupConf is _backup_conf: copy *path* to <path>.bak; "" when nothing
// was backed up.
func (e *Env) BackupConf(path string) string {
	if !exists(path) {
		return ""
	}
	bak := path + ".bak"
	s, err := readText(path)
	if err == nil {
		err = os.WriteFile(bak, []byte(s), 0o644)
	}
	if err != nil {
		e.log().Warn("Could not back up conf before regenerating", "path", path, "err", err)
		return ""
	}
	return bak
}

var (
	writtenTargetRE = regexp.MustCompile(`(?m)^\s*(?:node\.target|target\.object)\s*=\s*"([^"]+)"`)
	confChannelsRE  = regexp.MustCompile(`audio\.channels\s*=\s*(\d+)`)
	confPositionRE  = regexp.MustCompile(`audio\.position\s*=\s*\[\s*([^\]]+?)\s*\]`)
)

// TargetAlreadyWritten is _target_already_written.
func TargetAlreadyWritten(path string) string {
	s, err := readText(path)
	if err != nil {
		return ""
	}
	if m := writtenTargetRE.FindStringSubmatch(s); m != nil {
		return m[1]
	}
	return ""
}

// ConfLayout is _conf_layout: (audio.channels, audio.position) in the conf.
func ConfLayout(path string) (int, string, bool) {
	s, err := readText(path)
	if err != nil {
		return 0, "", false
	}
	c := confChannelsRE.FindStringSubmatch(s)
	p := confPositionRE.FindStringSubmatch(s)
	if c == nil || p == nil {
		return 0, "", false
	}
	n, err := strconv.Atoi(c[1])
	if err != nil {
		return 0, "", false
	}
	return n, strings.Join(strings.FieldsFunc(p[1], pyIsSpace), " "), true
}
