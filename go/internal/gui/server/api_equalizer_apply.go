package server

// Equalizer page backend, part 3: applying the Sonar EQ (sonar_page.
// _ApplyWorker / _ApplyAllWorker), with the minimal runtime pieces of
// sonar_to_pipewire they need ported here rather than taken from the
// sonarrt package (being written separately):
//   - diff_filter_conf (sonar_pw_diff.py), bq_* and LADSPA controls;
//   - _find_ladspa_plugin / _find_best_deepfilter_ladspa / _ladspa_plugin_ref
//     for a native (non-container) host: the absolute path is used as is;
//   - ensure_micro_capture_link (the GUI process has no device registered,
//     so "__auto__" resolves to nothing there, exactly as in Python);
//   - ensure_filter_chain_healthy, reduced to "start it if it is down".
// ensure_spatial_eq_links goes to the daemon (Config.ApplyChannelOutputs,
// which runs ensure_spatial_eq_links + ensure_physical_output_links).

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/hrir"
	"github.com/loteran/arctis-sound-manager/go/internal/pw"
	"github.com/loteran/arctis-sound-manager/go/internal/pwconf"
	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
	"github.com/loteran/arctis-sound-manager/go/internal/svc"
)

// ── LADSPA plugins (native) ─────────────────────────────────────────────────

var ladspaSystemDirs = []string{"/usr/lib64/ladspa", "/usr/lib/ladspa", "/usr/lib/x86_64-linux-gnu/ladspa"}

const deepFilterGlob = "libdeep_filter_ladspa*.so"

var deepFilterVerRE = regexp.MustCompile(`libdeep_filter_ladspa-([0-9]+)\.([0-9]+)\.([0-9]+)`)

func ladspaSearchDirs() []string {
	var dirs []string
	for _, d := range strings.Split(os.Getenv("LADSPA_PATH"), ":") {
		if d != "" {
			dirs = append(dirs, d)
		}
	}
	dirs = append(dirs, filepath.Join(eqHome(), ".ladspa"))
	dirs = append(dirs, ladspaSystemDirs...)
	seen := map[string]bool{}
	var out []string
	for _, d := range dirs {
		if !seen[d] {
			seen[d] = true
			out = append(out, d)
		}
	}
	return out
}

func listDirNames(d string) []string {
	f, err := os.Open(d)
	if err != nil {
		return nil
	}
	defer f.Close()
	names, _ := f.Readdirnames(-1)
	return names
}

func isRegular(p string) bool {
	st, err := os.Stat(p)
	return err == nil && st.Mode().IsRegular()
}

// findLadspaPlugin is _find_ladspa_plugin (local scan).
func findLadspaPlugin(pattern string) string {
	for _, d := range ladspaSearchDirs() {
		for _, n := range listDirNames(d) {
			full := filepath.Join(d, n)
			if ok, _ := filepath.Match(pattern, n); ok && isRegular(full) {
				return full
			}
		}
	}
	return ""
}

// findBestDeepFilter is _find_best_deepfilter_ladspa.
func findBestDeepFilter() string {
	type rank [4]int
	var best *rank
	bestPath := ""
	for _, d := range ladspaSearchDirs() {
		for _, n := range listDirNames(d) {
			full := filepath.Join(d, n)
			if ok, _ := filepath.Match(deepFilterGlob, n); !ok || !isRegular(full) {
				continue
			}
			r := rank{1, 0, 0, 0}
			if m := deepFilterVerRE.FindStringSubmatch(n); m != nil {
				var a, b, c int
				fmt.Sscan(m[1], &a)
				fmt.Sscan(m[2], &b)
				fmt.Sscan(m[3], &c)
				r = rank{0, a, b, c}
			}
			if best == nil || less4(*best, r) {
				rr := r
				best, bestPath = &rr, full
			}
		}
	}
	return bestPath
}

func less4(a, b [4]int) bool {
	for i := range a {
		if a[i] != b[i] {
			return a[i] < b[i]
		}
	}
	return false
}

// deepFilterAsset is _deepfilter_asset: (url, name), ok=false when there is
// no prebuilt for this machine.
func deepFilterAsset() (string, string, bool) {
	arch := map[string]string{
		"amd64": "x86_64-unknown-linux-gnu",
		"arm64": "aarch64-unknown-linux-gnu",
		"arm":   "armv7-unknown-linux-gnueabihf",
	}[runtime.GOARCH]
	if arch == "" {
		return "", "", false
	}
	for _, g := range []string{"/lib/ld-musl-*", "/usr/lib/ld-musl-*"} {
		if m, _ := filepath.Glob(g); len(m) > 0 {
			return "", "", false
		}
	}
	const ver = "0.5.6"
	name := "libdeep_filter_ladspa-" + ver + "-" + arch + ".so"
	return "https://github.com/Rikorose/DeepFilterNet/releases/download/v" + ver + "/" + name, name, true
}

// ensureDeepFilterPlugin is system_deps_checker.ensure_deepfilter_plugin.
func ensureDeepFilterPlugin(s *Server) string {
	existing := findBestDeepFilter()
	if existing != "" {
		return existing
	}
	url, name, ok := deepFilterAsset()
	if !ok {
		s.Log.Warn("DeepFilterNet: no prebuilt LADSPA for arch " + runtime.GOARCH)
		return existing
	}
	destDir := filepath.Join(eqHome(), ".ladspa")
	dest := filepath.Join(destDir, name)
	if st, err := os.Stat(dest); err == nil && st.Size() > 100_000 {
		return dest
	}
	s.Log.Info("DeepFilterNet: downloading pinned LADSPA plugin " + url)
	req, _ := http.NewRequest("GET", url, nil)
	req.Header.Set("User-Agent", "arctis-sound-manager")
	resp, err := (&http.Client{Timeout: 120 * time.Second}).Do(req)
	if err != nil {
		s.Log.Warn(fmt.Sprintf("DeepFilterNet download failed (%s): %v", url, err))
		return existing
	}
	defer resp.Body.Close()
	data, err := io.ReadAll(resp.Body)
	if err != nil || resp.StatusCode != 200 {
		s.Log.Warn(fmt.Sprintf("DeepFilterNet download failed (%s): HTTP %d %v", url, resp.StatusCode, err))
		return existing
	}
	if len(data) < 100_000 || string(data[:4]) != "\x7fELF" {
		s.Log.Warn(fmt.Sprintf("DeepFilterNet download from %s is not a valid ELF .so (%d bytes) — discarding", url, len(data)))
		return existing
	}
	if err := os.MkdirAll(destDir, 0o755); err != nil {
		return existing
	}
	tmp := dest + ".tmp"
	if err := os.WriteFile(tmp, data, 0o644); err != nil {
		return existing
	}
	_ = os.Chmod(tmp, 0o644)
	if err := os.Rename(tmp, dest); err != nil {
		return existing
	}
	return dest
}

func eqPluginState() map[string]any {
	_, _, asset := deepFilterAsset()
	return map[string]any{
		"rnnoise":          findLadspaPlugin("librnnoise*.so") != "",
		"deepfilter":       findBestDeepFilter() != "",
		"deepfilter_asset": asset,
	}
}

// ── pwconf.Env as the GUI process sees it ───────────────────────────────────

func strSetting(v any) string {
	s, _ := v.(string)
	return s
}

// eqEnv builds the generator environment of the GUI process: no device
// registered (device_state is per process), settings from the YAML.
func eqEnv(s *Server) *pwconf.Env {
	g := General(s.Log)
	t := eqTools(s.Log)
	e := &pwconf.Env{
		Home:                  eqHome(),
		AuxEnabled:            pwconf.Truthy(g.Get("aux_enabled")),
		StreamerMode:          pwconf.Truthy(g.Get("streamer_mode")),
		ExternalOutputSetting: strSetting(g.Get("external_output_device")),
		HrirID:                strSetting(g.Get("hrir_id")),
		Log:                   s.Log,
	}
	e.LadspaRef = findLadspaPlugin
	e.DeepFilterRef = findBestDeepFilter
	e.PickExternalSink = func(override string) (string, int, bool) {
		sinks, err := t.PulseSinks()
		if err != nil {
			return "", 0, false
		}
		sk := pw.PickExternalSink(sinks, override)
		if sk == nil {
			return "", 0, false
		}
		return sk.Name, sk.ChannelCount, true
	}
	e.ResolveOutputNode = func(chosen string) string {
		d := t.PwDump()
		if pw.PwNodeExists(chosen, d) {
			return chosen
		}
		return pw.ResolveDeviceName(chosen, pw.NodeCandidates(d))
	}
	e.PackageHRIRPath = func(id string) string {
		if !hrir.Valid(id) {
			return ""
		}
		p, err := filepath.EvalSymlinks(hrir.Path(id))
		if err != nil {
			return ""
		}
		p, _ = filepath.Abs(p)
		return p
	}
	return e
}

// ── diff_filter_conf ───────────────────────────────────────────────────────

const pyWS = `\t\n\v\f\r \x1c-\x1f\x85\xa0\x{1680}\x{2000}-\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}`

func pyRe(p string) *regexp.Regexp {
	p = strings.ReplaceAll(p, `\s`, `[`+pyWS+`]`)
	p = strings.ReplaceAll(p, `\S`, `[^`+pyWS+`]`)
	return regexp.MustCompile(p)
}

var (
	bqHeaderRE      = pyRe(`^\s*\{\s*type\s*=\s*builtin\s+name\s*=\s*(\S+)\s+label\s*=\s*(\S+)\s*$`)
	bqControlRE     = pyRe(`^\s*control\s*=\s*\{\s*Freq\s*=\s*([-0-9.eE]+)\s+Q\s*=\s*([-0-9.eE]+)\s+Gain\s*=\s*([-0-9.eE]+)\s*\}\s*\}\s*$`)
	ladspaHeaderRE  = pyRe(`^\s*\{\s*type\s*=\s*ladspa\s+name\s*=\s*(\S+)(?:\s|$)`)
	ladspaInlineRE  = pyRe(`^(\s*\{\s*type\s*=\s*ladspa\s+name\s*=\s*(\S+)\s.*?control\s*=\s*\{)(.*)(\}\s*\}\s*)$`)
	ladspaControlRE = pyRe(`^(\s*control\s*=\s*\{)(.*)(\}\s*\}\s*)$`)
	ladspaKVRE      = pyRe(`"([^"]+)"\s*=\s*([-0-9.eE]+)`)
)

var errDiffFloat = errors.New("ValueError: could not convert string to float")

func isPySpace(r rune) bool { return pyfmt.IsSpace(r) }

func diffParseF(s string) (float64, error) {
	f, ok := pyfmt.ParseFloat(s)
	if !ok {
		return 0, errDiffFloat
	}
	return f, nil
}

// nodeChange is one entry of diff_filter_conf's {node: {control: value}}.
type nodeChange struct {
	Node   string
	Fields []pw.Control
}

type nodeChanges struct {
	list []nodeChange
	idx  map[string]int
}

func (m *nodeChanges) slot(name string) int {
	if m.idx == nil {
		m.idx = map[string]int{}
	}
	i, ok := m.idx[name]
	if !ok {
		i = len(m.list)
		m.idx[name] = i
		m.list = append(m.list, nodeChange{Node: name})
	}
	return i
}

func setControl(list []pw.Control, k string, v float64) []pw.Control {
	for i := range list {
		if list[i].Key == k {
			list[i].Value = v
			return list
		}
	}
	return append(list, pw.Control{Key: k, Value: v})
}

func (m *nodeChanges) update(name string, fields []pw.Control) {
	i := m.slot(name)
	for _, f := range fields {
		m.list[i].Fields = setControl(m.list[i].Fields, f.Key, f.Value)
	}
}

func (m *nodeChanges) assign(name string, fields []pw.Control) { m.list[m.slot(name)].Fields = fields }

func ladspaControlDiff(oldBody, newBody string) ([]pw.Control, bool, error) {
	oldKV := ladspaKVRE.FindAllStringSubmatch(oldBody, -1)
	newKV := ladspaKVRE.FindAllStringSubmatch(newBody, -1)
	if len(oldKV) != len(newKV) {
		return nil, false, nil
	}
	for i := range oldKV {
		if oldKV[i][1] != newKV[i][1] {
			return nil, false, nil
		}
	}
	split := func(s string) []string { return strings.FieldsFunc(s, isPySpace) }
	os1, ns := split(ladspaKVRE.ReplaceAllLiteralString(oldBody, "")), split(ladspaKVRE.ReplaceAllLiteralString(newBody, ""))
	if len(os1) != len(ns) {
		return nil, false, nil
	}
	for i := range os1 {
		if os1[i] != ns[i] {
			return nil, false, nil
		}
	}
	var out []pw.Control
	for i := range oldKV {
		ov, err := diffParseF(oldKV[i][2])
		if err != nil {
			return nil, false, err
		}
		nv, err := diffParseF(newKV[i][2])
		if err != nil {
			return nil, false, err
		}
		if ov != nv {
			out = setControl(out, oldKV[i][1], nv)
		}
	}
	return out, true, nil
}

// diffFilterConf is sonar_pw_diff.diff_filter_conf: ok=false is None
// (a structural change: restart needed).
func diffFilterConf(oldText, newText string, ladspa bool) ([]nodeChange, bool, error) {
	oldLines, newLines := pyfmt.Splitlines(oldText), pyfmt.Splitlines(newText)
	if len(oldLines) != len(newLines) {
		return nil, false, nil
	}
	var changed nodeChanges
	pendingName, havePending, pendingLadspa := "", false, ""
	for i := range oldLines {
		ol, nl := oldLines[i], newLines[i]
		header := bqHeaderRE.FindStringSubmatch(ol)
		if ol == nl {
			if header != nil {
				pendingName, havePending = header[1], true
			}
			if ladspa {
				if lh := ladspaHeaderRE.FindStringSubmatch(ol); lh != nil {
					if !strings.Contains(ol, "control") {
						pendingLadspa = lh[1]
					} else {
						pendingLadspa = ""
					}
				} else if header != nil || ladspaControlRE.MatchString(ol) || bqControlRE.MatchString(ol) {
					pendingLadspa = ""
				}
			}
			continue
		}
		if ladspa {
			if strings.HasPrefix(strings.TrimLeftFunc(ol, isPySpace), "#") &&
				strings.HasPrefix(strings.TrimLeftFunc(nl, isPySpace), "#") {
				continue
			}
			oi, ni := ladspaInlineRE.FindStringSubmatch(ol), ladspaInlineRE.FindStringSubmatch(nl)
			if oi != nil && ni != nil {
				if oi[1] != ni[1] || oi[4] != ni[4] {
					return nil, false, nil
				}
				fields, ok, err := ladspaControlDiff(oi[3], ni[3])
				if err != nil || !ok {
					return nil, false, err
				}
				if len(fields) > 0 {
					changed.update(oi[2], fields)
				}
				continue
			}
			oc, nc := ladspaControlRE.FindStringSubmatch(ol), ladspaControlRE.FindStringSubmatch(nl)
			if pendingLadspa != "" && oc != nil && nc != nil && !bqControlRE.MatchString(ol) {
				fields, ok, err := ladspaControlDiff(oc[2], nc[2])
				if err != nil || !ok {
					return nil, false, err
				}
				if len(fields) > 0 {
					changed.update(pendingLadspa, fields)
				}
				pendingLadspa = ""
				continue
			}
		}
		if header != nil {
			return nil, false, nil
		}
		om, nm := bqControlRE.FindStringSubmatch(ol), bqControlRE.FindStringSubmatch(nl)
		if om == nil || nm == nil || !havePending {
			return nil, false, nil
		}
		var vals [6]float64
		for j, str := range []string{om[1], nm[1], om[2], nm[2], om[3], nm[3]} {
			v, err := diffParseF(str)
			if err != nil {
				return nil, false, err
			}
			vals[j] = v
		}
		var fields []pw.Control
		for j, k := range []string{"Freq", "Q", "Gain"} {
			if vals[2*j] != vals[2*j+1] {
				fields = append(fields, pw.Control{Key: k, Value: vals[2*j+1]})
			}
		}
		if len(fields) > 0 {
			changed.assign(pendingName, fields)
		}
		pendingName, havePending = "", false
	}
	if changed.list == nil {
		changed.list = []nodeChange{}
	}
	return changed.list, true, nil
}

func flattenControls(diff []nodeChange) []pw.Control {
	var out []pw.Control
	for _, n := range diff {
		for _, f := range n.Fields {
			out = setControl(out, n.Node+":"+f.Key, f.Value)
		}
	}
	return out
}

// ── runtime glue ───────────────────────────────────────────────────────────

// eqEnsureSpatialEQLinks: the daemon owns the routing (it has the device).
func eqEnsureSpatialEQLinks(s *Server) {
	if _, err := CallDaemon("Config", "ApplyChannelOutputs", 30*time.Second); err != nil {
		s.Log.Warn("ensure_spatial_eq_links via the daemon failed: " + err.Error())
	}
}

// eqEnsureMicroCaptureLink is ensure_micro_capture_link in the GUI process.
func eqEnsureMicroCaptureLink(s *Server) bool {
	src := strSetting(General(s.Log).Get("micro_input_source"))
	if src == "" {
		src = "__auto__"
	}
	if src == "__manual__" || src == "__auto__" { // no device_state in this process
		return false
	}
	return eqTools(s.Log).EnsureCaptureLink(src, "effect_input.sonar-micro-eq", nil)
}

var asmConfNames = []string{
	"sink-virtual-surround-7.1-hesuvi-media.conf", "sink-virtual-surround-7.1-hesuvi.conf",
	"sonar-chat-eq.conf", "sonar-game-eq.conf", "sonar-media-eq.conf", "sonar-micro-eq.conf",
	"sonar-output-eq.conf", "sonar-stream-mix.conf",
}

// eqEnsureFilterChainHealthy: the start-and-poll half of
// ensure_filter_chain_healthy (safe mode is the daemon's business).
func eqEnsureFilterChainHealthy(s *Server, env *pwconf.Env) bool {
	if fileExists(env.SafeModeMarker()) {
		return false
	}
	any := false
	for _, n := range asmConfNames {
		if fileExists(filepath.Join(env.ConfDir(), n)) {
			any = true
		}
	}
	if !any {
		return true
	}
	c := eqServices(s.Log)
	if c.IsActive("filter-chain") {
		return true
	}
	s.Log.Warn("ensure_filter_chain_healthy: filter-chain is not active — starting it")
	c.Start(svc.Opts{}, "filter-chain")
	for i := 0; i < 3; i++ {
		time.Sleep(time.Second)
		if !c.IsActive("filter-chain") {
			return false
		}
	}
	return true
}

func eqReconfigMarker() string { return pw.ReconfigMarkerPath(os.Getenv("XDG_RUNTIME_DIR"), eqHome()) }

var (
	eqRestartMu   sync.Mutex
	eqLastRestart time.Time
)

const eqMinRestartInterval = 2 * time.Second

func readOpt(path string) (string, bool) {
	b, err := os.ReadFile(path)
	if err != nil {
		return "", false
	}
	return string(b), true
}

func boostDB() float64 {
	b := eqLoadBoost()
	if !pwconf.Truthy(b.Get("enabled", false)) {
		return 0
	}
	f, _ := pyFloat(b.Get("db", 0.0))
	return f
}

// eqApply is _ApplyWorker.run.
func eqApply(s *Server, channel string, bands []pwconf.EqBand, basses, voix, aigus float64, override string) (ok bool) {
	log := s.Log
	defer func() {
		if r := recover(); r != nil {
			log.Error(fmt.Sprintf("_ApplyWorker error (channel=%s): %v", channel, r))
			ok = false
		}
	}()
	env := eqEnv(s)
	t := eqTools(log)
	bdb := boostDB()
	smart := eqLoadSmart()

	confPath := env.EQConfPath(channel)
	if channel == "micro" {
		confPath = env.MicroConfPath()
	}
	oldConf, haveOld := readOpt(confPath)

	var newConf string
	var err error
	switch {
	case channel == "micro":
		proc := eqLoadMicroProc()
		newConf, err = env.GenerateSonarMicroConf(pwconf.MicroParams{
			Bands: bands, BassesDB: basses, VoixDB: voix, AigusDB: aigus, BoostDB: bdb,
			NoiseCanceling: proc.Get("noiseCanceling", nil), NoiseReduction: proc,
		})
	case channel == "output" && eqLoadPassthrough():
		newConf, err = env.GenerateSonarEQConf("output", pwconf.EQParams{TargetOverride: override})
	default:
		newConf, err = env.GenerateSonarEQConf(channel, pwconf.EQParams{
			Bands: bands, BassesDB: basses, VoixDB: voix, AigusDB: aigus, BoostDB: bdb,
			SmartVolume: smart, TargetOverride: override,
		})
	}
	if err != nil {
		log.Error(fmt.Sprintf("_ApplyWorker error (channel=%s): %v", channel, err))
		return false
	}
	spatialCh := channel == "game" || channel == "media" || channel == "aux"

	if haveOld && newConf == oldConf {
		if spatialCh {
			eqEnsureSpatialEQLinks(s)
		}
		return true
	}

	sink := "effect_input.sonar-" + channel + "-eq"
	if haveOld {
		diff, dok, derr := diffFilterConf(oldConf, newConf, false)
		if derr != nil {
			log.Error(fmt.Sprintf("_ApplyWorker error (channel=%s): %v", channel, derr))
			return false
		}
		if dok {
			if t.SetFilterControls(sink, flattenControls(diff)) {
				if spatialCh {
					eqEnsureSpatialEQLinks(s)
				} else if channel == "micro" {
					eqEnsureMicroCaptureLink(s)
				}
				return true
			}
			missing := !pw.PwNodeExists(sink, t.PwDump())
			state := "present but refused"
			if missing {
				state = "missing"
			}
			log.Warn(fmt.Sprintf("_ApplyWorker: live-apply could not reach channel=%s (filter-chain node %s) — %s", channel, sink, state))
			if missing {
				eqEnsureFilterChainHealthy(s, env)
				if spatialCh {
					eqEnsureSpatialEQLinks(s)
				} else if channel == "micro" {
					eqEnsureMicroCaptureLink(s)
				}
				return true
			}
		}
	}

	// Restart path.
	saved := t.ReconfigSnapshot()
	_ = t.ReconfigBegin(eqReconfigMarker(), pw.DefaultReconfigWindowS)
	var savedSO []string
	if out, _, err := runOut(3*time.Second, "pactl", "list", "source-outputs", "short"); err == nil {
		savedSO = firstFields(out)
	} else {
		log.Warn(fmt.Sprintf("Could not snapshot source-outputs: %v", err))
	}

	eqRestartMu.Lock()
	if el := time.Since(eqLastRestart); el < eqMinRestartInterval {
		time.Sleep(eqMinRestartInterval - el)
	}
	eqLastRestart = time.Now()
	eqRestartMu.Unlock()

	target := "effect_input.sonar-" + channel + "-eq"
	if channel == "micro" {
		target = "effect_output.sonar-micro-eq"
	}
	giveBack := func() {
		t.ReconfigRestore(saved, 8.0)
		t.ReapplyRoutingOverrides(6.0)
		_ = t.ReconfigEnd(eqReconfigMarker())
	}
	if !eqServices(log).Restart(svc.Opts{Timeout: 15 * time.Second}, "filter-chain") {
		log.Error("audio restart failed")
		giveBack()
		return false
	}
	if !eqWaitForNode(target, 8*time.Second, 150*time.Millisecond, 2*time.Second) {
		log.Warn(fmt.Sprintf("Sonar node %s did not appear within timeout", target))
		giveBack()
		return false
	}
	if channel == "micro" {
		eqEnsureMicroCaptureLink(s)
	}
	if spatialCh {
		if _, err := CallDaemon("Config", "RecreateLoopbackSingle", 120*time.Second, channel); err != nil {
			log.Error("Error in recreate_loopback_single_sync: " + err.Error())
		}
	}
	if channel == "micro" {
		src := "effect_output.sonar-micro-eq"
		j := eqNodeJSON(src)
		_, _, _ = runOut(5*time.Second, "pw-metadata", "0", "default.configured.audio.source", j)
		_, _, _ = runOut(5*time.Second, "pw-metadata", "0", "default.audio.source", j)
		idx := eqFindPactlIndex(src, "source", log)
		if idx != "" && len(savedSO) > 0 {
			eqMoveStreams(savedSO, idx, "source", log)
		} else if idx == "" {
			log.Warn("Sonar micro source not found in pactl, cannot restore mic streams")
		}
	}
	giveBack()
	if spatialCh {
		eqEnsureSpatialEQLinks(s)
	}
	return true
}

// activeBands is the active preset's bands for an Apply-All.
func activeBands(channel string) []pwconf.EqBand {
	l := eqListPresets(channel)
	if len(l.list) == 0 {
		return nil
	}
	e, ok := l.get(eqActivePreset(channel))
	if !ok {
		e = l.list[0]
	}
	b, err := eqParsePresetFile(e.Path)
	if err != nil {
		return nil
	}
	return pwBands(b)
}

type liveConf struct {
	node, path string
	text       string
	have       bool
}

// snapshotLiveConfs is _snapshot_live_confs.
func snapshotLiveConfs(env *pwconf.Env) []liveConf {
	var out []liveConf
	for _, ch := range []string{"game", "media", "chat", "output", "micro"} {
		p := filepath.Join(env.ConfDir(), "sonar-"+ch+"-eq.conf")
		out = append(out, liveConf{node: "effect_input.sonar-" + ch + "-eq", path: p})
	}
	for _, ch := range env.SpatialChannels() {
		out = append(out, liveConf{node: pwconf.HesuviInputNode(ch), path: filepath.Join(env.ConfDir(), pwconf.HesuviConfName(ch))})
	}
	for i := range out {
		out[i].text, out[i].have = readOpt(out[i].path)
	}
	return out
}

// liveApplyConfChanges is _live_apply_conf_changes.
func liveApplyConfChanges(t *pw.Tools, before []liveConf) bool {
	type step struct {
		node string
		c    []pw.Control
	}
	var plan []step
	for _, b := range before {
		nw, have := readOpt(b.path)
		if have == b.have && nw == b.text {
			continue
		}
		if !b.have || !have {
			return false
		}
		diff, ok, err := diffFilterConf(b.text, nw, true)
		if err != nil || !ok {
			return false
		}
		if len(diff) > 0 {
			plan = append(plan, step{b.node, flattenControls(diff)})
		}
	}
	for _, p := range plan {
		if !t.SetFilterControls(p.node, p.c) {
			return false
		}
	}
	return true
}

// eqApplyAll is _ApplyAllWorker.run.
func eqApplyAll(s *Server) (ok bool) {
	log := s.Log
	defer func() {
		if r := recover(); r != nil {
			log.Error(fmt.Sprintf("_ApplyAllWorker failed: %v", r))
			ok = false
		}
	}()
	env := eqEnv(s)
	t := eqTools(log)
	bdb := boostDB()
	smart := eqLoadSmart()
	before := snapshotLiveConfs(env)
	for _, ch := range []string{"game", "media", "chat", "output"} {
		if ch == "output" && eqLoadPassthrough() {
			_, _ = env.GenerateSonarEQConf("output", pwconf.EQParams{})
			continue
		}
		b, v, a := macroTriple(eqLoadMacro(ch))
		if _, err := env.GenerateSonarEQConf(ch, pwconf.EQParams{
			Bands: activeBands(ch), BassesDB: b, VoixDB: v, AigusDB: a, BoostDB: bdb, SmartVolume: smart,
		}); err != nil {
			log.Error(fmt.Sprintf("_ApplyAllWorker failed: %v", err))
			return false
		}
	}
	b, v, a := macroTriple(eqLoadMacro("micro"))
	proc := eqLoadMicroProc()
	if _, err := env.GenerateSonarMicroConf(pwconf.MicroParams{
		Bands: activeBands("micro"), BassesDB: b, VoixDB: v, AigusDB: a, BoostDB: bdb,
		NoiseCanceling: proc.Get("noiseCanceling", nil), NoiseReduction: proc,
	}); err != nil {
		log.Error(fmt.Sprintf("_ApplyAllWorker failed: %v", err))
		return false
	}
	if _, err := CallDaemon("Config", "RegenerateHesuvi", 120*time.Second); err != nil {
		log.Error("Error in regenerate_hesuvi_sync: " + err.Error())
	}
	if liveApplyConfChanges(t, before) {
		log.Info("_ApplyAllWorker: applied live, no filter-chain restart")
		go func() {
			if _, err := CallDaemon("Config", "ApplySpatialAudio", 120*time.Second); err != nil {
				log.Error("Error in apply_spatial_audio: " + err.Error())
			}
		}()
		eqEnsureMicroCaptureLink(s)
		return true
	}
	restarted := true
	t.AudioReconfiguration(eqReconfigMarker(), pw.DefaultReconfigWindowS, true, func(map[string]string) {
		if !eqServices(log).Restart(svc.Opts{Timeout: 15 * time.Second}, "filter-chain") {
			log.Error("audio restart failed")
			restarted = false
			return
		}
		for _, n := range []string{"effect_input.sonar-game-eq", "effect_input.sonar-media-eq", "effect_input.sonar-chat-eq"} {
			if !eqWaitForNode(n, 8*time.Second, 150*time.Millisecond, 2*time.Second) {
				log.Warn(n + " did not appear")
			}
		}
		if _, err := CallDaemon("Config", "RecreateLoopbacksGameMedia", 120*time.Second); err != nil {
			log.Error("Error in recreate_loopbacks_game_media_sync: " + err.Error())
		}
	})
	if !restarted {
		return false
	}
	eqEnsureSpatialEQLinks(s)
	eqEnsureMicroCaptureLink(s)
	return true
}

// ── API ─────────────────────────────────────────────────────────────────────

func init() {
	// equalizer.apply {channel, bands, basses, voix, aigus} → ok: one
	// _ApplyWorker run (the page owns the debounce and the pending flag).
	Handle("equalizer.apply", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Channel string   `json:"channel"`
			Bands   []eqBand `json:"bands"`
			Basses  float64  `json:"basses"`
			Voix    float64  `json:"voix"`
			Aigus   float64  `json:"aigus"`
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		if err := checkChannel(a.Channel); err != nil {
			return nil, err
		}
		override := ""
		if a.Channel == "output" {
			override = eqOutputTarget(s)
		}
		return eqApply(s, a.Channel, pwBands(a.Bands), a.Basses, a.Voix, a.Aigus, override), nil
	})
	// equalizer.apply_all → ok: one _ApplyAllWorker run.
	Handle("equalizer.apply_all", func(s *Server, _ json.RawMessage) (any, error) {
		return eqApplyAll(s), nil
	})
	// equalizer.apply_preset {channel, name} → {ok[, error]}: the tray /
	// Channels page SonarPresetApplier (active preset, Spatial tuning, one
	// _ApplyWorker with the stored macros; no Output target override).
	Handle("equalizer.apply_preset", func(s *Server, raw json.RawMessage) (any, error) {
		a, err := decodeCh(raw)
		if err != nil {
			return nil, err
		}
		e, ok := eqListPresets(a.Channel).get(a.Name)
		if !ok {
			s.Log.Warn(fmt.Sprintf("Sonar preset '%s' not found for channel '%s'", a.Name, a.Channel))
			return map[string]any{"ok": false, "error": "preset not found"}, nil
		}
		bands, err := eqParsePresetFile(e.Path)
		if err != nil {
			s.Log.Error(fmt.Sprintf("Failed to parse sonar preset '%s': %v", a.Name, err))
			return map[string]any{"ok": false, "error": err.Error()}, nil
		}
		b, v, ag := macroTriple(eqLoadMacro(a.Channel))
		_ = eqSetActivePreset(a.Channel, a.Name)
		if sp := spatialChannelFor(a.Channel); sp != "" {
			if loadPresetTuning(sp, a.Channel, a.Name, presetLegacySpatial(a.Channel, a.Name)) {
				go func() {
					if _, err := CallDaemon("Config", "ApplySpatialAudio", 120*time.Second); err != nil {
						s.Log.Error("Error in apply_spatial_audio: " + err.Error())
					}
				}()
			}
		}
		if !eqApply(s, a.Channel, pwBands(bands), b, v, ag, "") {
			return map[string]any{"ok": false, "error": "apply failed"}, nil
		}
		return map[string]any{"ok": true}, nil
	})
	// equalizer.apply_all_from_files → {ok}: SonarPage.apply_all_from_files
	// (one _ApplyAllWorker after a profile switch).
	Handle("equalizer.apply_all_from_files", func(s *Server, _ json.RawMessage) (any, error) {
		if !eqApplyAll(s) {
			return map[string]any{"ok": false, "error": "apply failed"}, nil
		}
		return map[string]any{"ok": true}, nil
	})
	// equalizer.micro.install_deepfilter → {ok}: _DeepFilterInstallWorker.
	Handle("equalizer.micro.install_deepfilter", func(s *Server, _ json.RawMessage) (any, error) {
		p := ensureDeepFilterPlugin(s)
		return map[string]any{"ok": p != "", "path": p}, nil
	})
	// equalizer.safemode.reset → ok: ResetFilterChainSafeMode on the daemon
	// (restores the EQ confs and restarts the filter-chain).
	Handle("equalizer.safemode.reset", func(s *Server, _ json.RawMessage) (any, error) {
		_, err := CallDaemon("Config", "ResetFilterChainSafeMode", 180*time.Second)
		if err != nil {
			s.Log.Error("Error in reset_filter_chain_safe_mode_sync: " + err.Error())
			return map[string]any{"ok": false, "armed": fileExists(eqCfg("filter_chain_safe_mode.json"))}, nil
		}
		return map[string]any{"ok": true, "armed": fileExists(eqCfg("filter_chain_safe_mode.json"))}, nil
	})
}

var _ = sort.Strings
