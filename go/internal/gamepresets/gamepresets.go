// Package gamepresets is the Go port of game_presets.py: the automatic Sonar
// preset per game (the GG "QuickSet" behaviour).
//
// Three pieces:
//
//   - identity — turn "a process is playing audio" into a stable game key and
//     a human title, from the launcher's own environment (Steam, Lutris,
//     Heroic);
//   - configuration — which preset the user tied to which game, persisted in
//     ~/.config/arctis_manager/game_presets.json (same file and format as the
//     Python version);
//   - Controller — a pure state machine deciding when to apply a preset. The
//     tray feeds it the detected game and the active preset every few seconds
//     and executes what it returns.
package gamepresets

import (
	"bytes"
	"encoding/json"
	"log/slog"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"unicode"

	"golang.org/x/text/cases"
	"golang.org/x/text/unicode/norm"

	"github.com/loteran/arctis-sound-manager/go/internal/clips"
)

// Filesystem roots, variables so tests can point them at a temp dir.
var (
	ConfigFile = defaultConfigFile()
	SteamRoots = homePaths([]string{".local", "share", "Steam"}, []string{".steam", "steam"},
		[]string{".var", "app", "com.valvesoftware.Steam", ".local", "share", "Steam"})
	HeroicRoots = homePaths([]string{".config", "heroic"},
		[]string{".var", "app", "com.heroicgameslauncher.hgl", "config", "heroic"})
)

func home() string {
	if h, err := os.UserHomeDir(); err == nil {
		return h
	}
	return os.Getenv("HOME")
}

func defaultConfigFile() string {
	base := os.Getenv("XDG_CONFIG_HOME")
	if base == "" {
		base = filepath.Join(home(), ".config")
	}
	return filepath.Join(base, "arctis_manager", "game_presets.json")
}

func homePaths(parts ...[]string) []string {
	h := home()
	out := make([]string, 0, len(parts))
	for _, p := range parts {
		out = append(out, filepath.Join(append([]string{h}, p...)...))
	}
	return out
}

var steamEnvKeys = []string{"SteamAppId", "SteamGameId", "STEAM_COMPAT_APP_ID"}

// Game is a detected game. Pid is -1 when unknown.
type Game struct {
	Key   string // "steam:<appid>" | "lutris:<name>" | "heroic:<appname>" | "exe:<name>"
	Title string
	Pid   int
}

// ── title matching ──────────────────────────────────────────────────────────

var fold = cases.Fold()

// NormalizeTitle is the comparable form of a title: no accents, case,
// punctuation or spacing.
func NormalizeTitle(title string) string {
	var b strings.Builder
	for _, r := range title {
		if unicode.IsPunct(r) || unicode.IsSymbol(r) {
			b.WriteByte(' ') // ™ ® : - ' … (before NFKD, which turns ™ into "TM")
			continue
		}
		for _, c := range norm.NFKD.String(string(r)) {
			if !unicode.Is(unicode.M, c) {
				b.WriteRune(c)
			}
		}
	}
	return strings.Join(strings.Fields(fold.String(b.String())), " ")
}

// MatchPreset is the preset named exactly like the game once normalized —
// never fuzzy. "" when none.
func MatchPreset(title string, presets []string) string {
	wanted := NormalizeTitle(title)
	if wanted == "" {
		return ""
	}
	for _, p := range presets {
		if NormalizeTitle(p) == wanted {
			return p
		}
	}
	return ""
}

// ── identity ────────────────────────────────────────────────────────────────

var (
	vdfToken  = regexp.MustCompile(`"((?:[^"\\]|\\.)*)"|([{}])`)
	vdfEscape = regexp.MustCompile(`\\(.)`)
)

// ParseVDF is a minimal Valve KeyValues parser: quoted tokens and braces
// only. Values are string or map[string]any.
func ParseVDF(text string) map[string]any {
	root := map[string]any{}
	stack := []map[string]any{root}
	var key *string
	for _, m := range vdfToken.FindAllStringSubmatchIndex(text, -1) {
		top := stack[len(stack)-1]
		if m[4] >= 0 {
			if text[m[4]:m[5]] == "{" {
				child := map[string]any{}
				if key != nil {
					top[*key] = child
				}
				stack = append(stack, child)
			} else if len(stack) > 1 {
				stack = stack[:len(stack)-1]
			}
			key = nil
			continue
		}
		s := vdfEscape.ReplaceAllString(text[m[2]:m[3]], "$1")
		if key == nil {
			key = &s
		} else {
			top[*key] = s
			key = nil
		}
	}
	return root
}

// firstValue is next(iter(d.values()), {}) for a map parsed in file order:
// VDF files hold one root key, so any order gives the same answer.
func firstValue(d map[string]any) map[string]any {
	for _, v := range d {
		if m, ok := v.(map[string]any); ok {
			return m
		}
		return nil
	}
	return nil
}

func readText(path string) string {
	b, err := os.ReadFile(path)
	if err != nil {
		return ""
	}
	return strings.ToValidUTF8(string(b), "�")
}

func steamLibraries(root string) []string {
	libs := []string{root}
	if text := readText(filepath.Join(root, "steamapps", "libraryfolders.vdf")); text != "" {
		folders := firstValue(ParseVDF(text))
		// Numeric keys: walk them in order so the result is stable.
		keys := make([]string, 0, len(folders))
		for k := range folders {
			keys = append(keys, k)
		}
		sortNumeric(keys)
		for _, k := range keys {
			if entry, ok := folders[k].(map[string]any); ok {
				if p, ok := entry["path"].(string); ok && p != "" {
					libs = append(libs, p)
				}
			}
		}
	}
	return libs
}

func sortNumeric(keys []string) {
	less := func(a, b string) bool {
		x, ex := strconv.Atoi(a)
		y, ey := strconv.Atoi(b)
		if ex == nil && ey == nil {
			return x < y
		}
		return a < b
	}
	for i := 1; i < len(keys); i++ {
		for j := i; j > 0 && less(keys[j], keys[j-1]); j-- {
			keys[j], keys[j-1] = keys[j-1], keys[j]
		}
	}
}

// SteamTitle is "name" from appmanifest_<appid>.acf in any Steam library.
func SteamTitle(appid string) string {
	for _, root := range SteamRoots {
		for _, lib := range steamLibraries(root) {
			text := readText(filepath.Join(lib, "steamapps", "appmanifest_"+appid+".acf"))
			if text == "" {
				continue
			}
			if name, ok := firstValue(ParseVDF(text))["name"].(string); ok && strings.TrimSpace(name) != "" {
				return strings.TrimSpace(name)
			}
		}
	}
	return ""
}

// HeroicTitle is a Heroic game's title from its store_cache library files.
func HeroicTitle(appName string) string {
	names := []string{"store_cache/legendary_library.json", "store_cache/gog_library.json",
		"store_cache/nile_library.json", "sideload_apps/library.json"}
	for _, root := range HeroicRoots {
	files:
		for _, rel := range names {
			text := readText(filepath.Join(root, rel))
			if text == "" {
				continue
			}
			var data any
			if json.Unmarshal([]byte(text), &data) != nil {
				continue
			}
			var lists [][]any
			switch d := data.(type) {
			case []any:
				lists = append(lists, d)
			case map[string]any:
				for _, v := range d {
					if l, ok := v.([]any); ok {
						lists = append(lists, l)
					}
				}
			}
			for _, games := range lists {
				for _, g := range games {
					game, ok := g.(map[string]any)
					if !ok {
						continue files // unexpected shape: try the next file
					}
					if game["app_name"] == appName {
						if t, ok := game["title"].(string); ok && strings.TrimSpace(t) != "" {
							return strings.TrimSpace(t)
						}
					}
				}
			}
		}
	}
	return ""
}

// steamAppID is a non-zero all-digit appid, normalized ("" otherwise).
func steamAppID(v string) string {
	v = strings.TrimSpace(v)
	if v == "" {
		return ""
	}
	for _, r := range v {
		if r < '0' || r > '9' {
			return ""
		}
	}
	n, err := strconv.ParseUint(v, 10, 64)
	if err != nil || n == 0 {
		return ""
	}
	return strconv.FormatUint(n, 10)
}

// IdentifyGame is the stable key and human title of a game process.
func IdentifyGame(name string, pid int, env map[string]string) Game {
	for _, k := range steamEnvKeys {
		if id := steamAppID(env[k]); id != "" {
			title := SteamTitle(id)
			if title == "" {
				title = name
			}
			return Game{"steam:" + id, title, pid}
		}
	}
	if l := strings.TrimSpace(env["GAME_NAME"]); l != "" {
		return Game{"lutris:" + l, l, pid}
	}
	if h := strings.TrimSpace(env["HEROIC_APP_NAME"]); h != "" {
		title := HeroicTitle(h)
		if title == "" {
			title = name
		}
		return Game{"heroic:" + h, title, pid}
	}
	return Game{"exe:" + strings.ToLower(name), name, pid}
}

// Launcher helpers that talk to the audio server but are never the game.
var clientExcluded = []string{"eosoverlayrenderer", "epicwebhelper", "epicgameslauncher",
	"crashhandler", "gameoverlayui"}

func isLaunchedGame(env map[string]string) bool {
	for _, k := range steamEnvKeys {
		if steamAppID(env[k]) != "" {
			return true
		}
	}
	return strings.TrimSpace(env["GAME_NAME"]) != "" || strings.TrimSpace(env["HEROIC_APP_NAME"]) != ""
}

// Hooks into clip detection and /proc (variables for tests).
var (
	DetectStream = clips.DetectGameProcess
	ClientList   = func() ([]map[string]string, error) { return clips.ClientList() }
	ProcHaystack = func(pid int) string { return clips.ProcCmdline(pid) + clips.ProcEnviron(pid) }
	ProcEnv      = clips.ProcessEnvironDict
)

// detectGameClient is a game connected to the audio server that has not
// opened a stream yet: a title is a client from launch, long before its
// first sink input.
func detectGameClient() (string, int, bool) {
	cl, err := ClientList()
	if err != nil {
		slog.Debug("game client detection failed", "err", err)
		return "", -1, false
	}
	for _, props := range cl {
		pid, err := strconv.Atoi(strings.TrimSpace(props["application.process.id"]))
		if err != nil {
			continue
		}
		name := props["application.name"]
		if name == "" {
			name = props["application.process.binary"]
		}
		name = strings.TrimSpace(strings.TrimSuffix(name, ".exe"))
		if name == "" || clips.IsNotAGame(name) {
			continue
		}
		low := strings.ToLower(name)
		excluded := false
		for _, x := range clientExcluded {
			if strings.Contains(low, x) {
				excluded = true
				break
			}
		}
		if excluded {
			continue
		}
		if clips.HasGameRuntimeHint(ProcHaystack(pid)) || isLaunchedGame(ProcEnv(pid)) {
			return name, pid, true
		}
	}
	return "", -1, false
}

// looksLaunched: the process runs under a game runtime or was started by a
// launcher that exports the game's identity.
func looksLaunched(pid int) bool {
	return pid != -1 && (clips.HasGameRuntimeHint(ProcHaystack(pid)) || isLaunchedGame(ProcEnv(pid)))
}

// DetectCurrentGame is the game running right now (nil when none).
//
// Strict stream detection first (the game is already playing sound). A
// stream picked only for playing on the Game channel — a remote-desktop or
// voice app routed there, while the game itself plays on Media — gives way
// to an audio-server client that a launcher or game runtime started; it is
// used only when there is none.
func DetectCurrentGame() *Game {
	name, pid, ok := DetectStream(true)
	if !ok || !looksLaunched(pid) {
		if cn, cp, cok := detectGameClient(); cok {
			name, pid, ok = cn, cp, true
		}
	}
	if !ok {
		return nil
	}
	env := map[string]string{}
	if pid != -1 {
		env = ProcEnv(pid)
	}
	g := IdentifyGame(name, pid, env)
	return &g
}

// ── configuration ───────────────────────────────────────────────────────────

// entry is one game's association; Preset nil is "do not change".
type entry struct {
	key  string
	body json.RawMessage
}

// Config is game_presets.json: {"enabled": bool, "games": {key: {"title", "preset"}}}.
type Config struct {
	Enabled bool
	games   []entry // file order
}

// Load reads the configuration; defaults on any error.
func Load() *Config {
	cfg := &Config{}
	b, err := os.ReadFile(ConfigFile)
	if err != nil {
		return cfg
	}
	var raw map[string]json.RawMessage
	if json.Unmarshal(b, &raw) != nil {
		return cfg
	}
	var en any
	_ = json.Unmarshal(raw["enabled"], &en)
	cfg.Enabled = truthy(en)
	if g, ok := raw["games"]; ok {
		cfg.games = orderedObjects(g)
	}
	return cfg
}

func truthy(v any) bool {
	switch x := v.(type) {
	case bool:
		return x
	case float64:
		return x != 0
	case string:
		return x != ""
	case []any:
		return len(x) > 0
	case map[string]any:
		return len(x) > 0
	}
	return false
}

// orderedObjects is a JSON object's members whose values are objects, in
// file order ("games" keeps the order Python's dict kept).
func orderedObjects(b json.RawMessage) []entry {
	dec := json.NewDecoder(bytes.NewReader(b))
	if t, err := dec.Token(); err != nil || t != json.Delim('{') {
		return nil
	}
	var out []entry
	for dec.More() {
		t, err := dec.Token()
		if err != nil {
			return out
		}
		k, _ := t.(string)
		var v json.RawMessage
		if dec.Decode(&v) != nil {
			return out
		}
		if t := bytes.TrimSpace(v); len(t) > 0 && t[0] == '{' {
			out = append(out, entry{k, v})
		}
	}
	return out
}

// Save writes the configuration atomically.
func (c *Config) Save() error {
	var b bytes.Buffer
	b.WriteString("{\n  \"enabled\": ")
	b.WriteString(strconv.FormatBool(c.Enabled))
	b.WriteString(",\n  \"games\": {")
	for i, e := range c.games {
		if i > 0 {
			b.WriteByte(',')
		}
		b.WriteString("\n    ")
		b.Write(marshal(e.key))
		b.WriteString(": ")
		var ind bytes.Buffer
		if json.Indent(&ind, e.body, "    ", "  ") != nil {
			ind.Reset()
			ind.WriteString("{}")
		}
		b.Write(ind.Bytes())
	}
	if len(c.games) > 0 {
		b.WriteString("\n  ")
	}
	b.WriteString("}\n}")
	path := ConfigFile
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	tmp := path + ".tmp"
	if err := os.WriteFile(tmp, b.Bytes(), 0o644); err != nil {
		return err
	}
	return os.Rename(tmp, path)
}

// marshal is json.dumps(ensure_ascii=False) for a string.
func marshal(v any) []byte {
	var b bytes.Buffer
	enc := json.NewEncoder(&b)
	enc.SetEscapeHTML(false)
	_ = enc.Encode(v)
	return bytes.TrimRight(b.Bytes(), "\n")
}

// IsEnabled is is_enabled().
func IsEnabled() bool { return Load().Enabled }

// SetEnabled is set_enabled(on).
func SetEnabled(on bool) error {
	c := Load()
	c.Enabled = on
	return c.Save()
}

// Association is (hasEntry, preset): no entry means automatic, preset nil
// "do not change".
func (c *Config) Association(key string) (bool, *string) {
	for _, e := range c.games {
		if e.key == key {
			var body struct {
				Preset *string `json:"preset"`
			}
			_ = json.Unmarshal(e.body, &body)
			return true, body.Preset
		}
	}
	return false, nil
}

// GetAssociation is get_association(key).
func GetAssociation(key string) (bool, *string) { return Load().Association(key) }

// SetAssociation is set_association(key, title, preset, automatic=…).
func SetAssociation(key, title string, preset *string, automatic bool) error {
	c := Load()
	idx := -1
	for i, e := range c.games {
		if e.key == key {
			idx = i
			break
		}
	}
	if automatic {
		if idx >= 0 {
			c.games = append(c.games[:idx], c.games[idx+1:]...)
		}
		return c.Save()
	}
	var p any
	if preset != nil {
		p = *preset
	}
	body := []byte(`{"title": ` + string(marshal(title)) + `, "preset": ` + string(marshal(p)) + `}`)
	if idx >= 0 {
		c.games[idx].body = body
	} else {
		c.games = append(c.games, entry{key, body})
	}
	return c.Save()
}

// TargetPreset is the association first (nil = do not change), else a title
// match (nil when none).
func TargetPreset(g Game, gamePresets []string) *string {
	if has, p := GetAssociation(g.Key); has {
		return p
	}
	if m := MatchPreset(g.Title, gamePresets); m != "" {
		return &m
	}
	return nil
}

// ProcArgv0 is a process's first argument, case preserved (a variable for
// tests).
var ProcArgv0 = func(pid int) string {
	b, err := os.ReadFile("/proc/" + strconv.Itoa(pid) + "/cmdline")
	if err != nil {
		return ""
	}
	arg0, _, _ := strings.Cut(string(b), "\x00")
	return strings.ToValidUTF8(arg0, "\uFFFD")
}

// genericLabel: a stream name that says which audio layer the program uses,
// not which program it is ("ALSA plug-in [wine64-preloader]" under Wine).
func genericLabel(name string) bool {
	low := strings.ToLower(name)
	return strings.HasPrefix(low, "alsa plug-in") || strings.Contains(low, "wine64-preloader") ||
		strings.Contains(low, "wine-preloader")
}

// exeName is the program's own file name without its folder or ".exe"
// (a Windows path under Wine): "PetitPlanet" for X:\Games\…\PetitPlanet.exe.
func exeName(pid int) string {
	a := ProcArgv0(pid)
	if i := strings.LastIndexAny(a, `/\`); i >= 0 {
		a = a[i+1:]
	}
	a = strings.TrimSpace(a)
	if strings.HasSuffix(strings.ToLower(a), ".exe") {
		a = a[:len(a)-4]
	}
	return a
}

// GameName names the game for a clip (clips.GameName): the detected game's
// title, from its launcher when it has one, else its program name.
// strict=false falls back to any app playing sound, like DetectGame(false).
func GameName(strict bool) string {
	if g := DetectCurrentGame(); g != nil {
		if strings.HasPrefix(g.Key, "exe:") && genericLabel(g.Title) && g.Pid != -1 {
			if n := exeName(g.Pid); n != "" {
				return n
			}
		}
		return g.Title
	}
	if strict {
		return ""
	}
	name, pid, ok := DetectStream(false)
	if !ok {
		return ""
	}
	if genericLabel(name) && pid != -1 {
		if n := exeName(pid); n != "" {
			return n
		}
	}
	return name
}
