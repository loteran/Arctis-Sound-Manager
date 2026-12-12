package pwconf

import (
	"math"
	"regexp"
	"strconv"
	"strings"
)

var (
	pluginRefRE     = regexp.MustCompile(`plugin\s*=\s*(\S+)`)
	confVersionRE   = regexp.MustCompile(`(?m)^\s*#\s*ASM-CONF-VERSION:\s*(\d+)\s*$`)
	hesuviHeaderRE  = regexp.MustCompile(`Immersion:\s*(\d+)%\s*\|\s*Distance:\s*(\d+)%`)
	hesuviBoostRE   = regexp.MustCompile(`Boost:\s*([\d.]+)\s*dB`)
	hesuviGainsRE   = regexp.MustCompile(`(?m)Gains:\s*([^\n|]*?)\s*(?:\||$)`)
	playbackBlockRE = regexp.MustCompile(`(?s)playback\.props\s*=\s*\{(.*?)\n\s*\}`)
	passiveRE       = regexp.MustCompile(`(?m)^(\s*)node\.passive(\s*)=`)
)

// ConfHasBareLadspa is _conf_has_bare_ladspa.
func ConfHasBareLadspa(content string) bool {
	for _, line := range pySplitlines(content) {
		if strings.HasPrefix(pyLStrip(line), "#") {
			continue
		}
		if m := pluginRefRE.FindStringSubmatch(line); m != nil {
			tok := pyStrip(m[1])
			if tok != "" && !strings.HasPrefix(tok, "/") {
				return true
			}
		}
	}
	return false
}

// ConfIsOutdated is _conf_is_outdated.
func ConfIsOutdated(content string) bool {
	m := confVersionRE.FindStringSubmatch(content)
	if m == nil {
		return true
	}
	n, err := strconv.Atoi(m[1])
	return err != nil || n != ConfVersion
}

// HesuviConfHasGainDrift is _hesuvi_conf_has_gain_drift.
func HesuviConfHasGainDrift(content string, gains map[string]float64) bool {
	exp := HesuviGainsSegment(gains)
	m := hesuviGainsRE.FindStringSubmatch(content)
	if m == nil {
		return exp != ""
	}
	return exp != "  |  Gains: "+m[1]
}

// HesuviConfHasSpatialDrift is _hesuvi_conf_has_spatial_drift.
func HesuviConfHasSpatialDrift(content string, immersion, distance int) bool {
	m := hesuviHeaderRE.FindStringSubmatch(content)
	if m == nil {
		return true
	}
	a, _ := parseIntSat(m[1])
	b, _ := parseIntSat(m[2])
	return a != immersion || b != distance
}

// HesuviConfHasBoostDrift is _hesuvi_conf_has_boost_drift. (A malformed
// baked number, which raises in Python, reads as drift.)
func HesuviConfHasBoostDrift(content string, boost float64) bool {
	baked := 0.0
	if m := hesuviBoostRE.FindStringSubmatch(content); m != nil {
		f, err := strconv.ParseFloat(m[1], 64)
		if err != nil {
			return true
		}
		baked = f
	}
	return math.Abs(baked-boost) > 0.01
}

// HesuviConfHasSpeakersDrift is _hesuvi_conf_has_speakers_drift.
func (e *Env) HesuviConfHasSpeakersDrift(content, channel string) bool {
	header := ""
	for _, ln := range pySplitlines(content) {
		if strings.HasPrefix(ln, "# HeSuVi 7.1 Virtual Surround") {
			header = ln
			break
		}
	}
	segs := map[string]bool{}
	for _, s := range strings.Split(header, "|") {
		segs[pyStrip(s)] = true
	}
	return segs["Speakers"] != (e.SpeakerModeGains(channel) != nil) ||
		segs["Levels"] != (e.PassthroughLevelGains(channel) != nil)
}

// RestoreMissingTarget is _restore_missing_target ("" , false = not applicable).
func RestoreMissingTarget(content, channel, target string) (string, bool) {
	anchor := `        node.name           = "effect_output.sonar-` + channel + `-eq"` + "\n"
	if target == "" || strings.Contains(content, "node.target") || !strings.Contains(content, anchor) {
		return "", false
	}
	return strings.Replace(content, anchor, anchor+
		`        node.target         = "`+target+`"`+"\n"+
		`        target.object       = "`+target+`"`+"\n", 1), true
}
