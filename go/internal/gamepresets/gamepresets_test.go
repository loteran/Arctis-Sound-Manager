package gamepresets

// Port of tests/test_game_presets.py.

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"testing"
)

func isolate(t *testing.T) string {
	t.Helper()
	dir := t.TempDir()
	oc, os_, oh := ConfigFile, SteamRoots, HeroicRoots
	ConfigFile = filepath.Join(dir, "cfg", "game_presets.json")
	SteamRoots = []string{filepath.Join(dir, "steam")}
	HeroicRoots = []string{filepath.Join(dir, "heroic")}
	ods, ocl, oph, ope := DetectStream, ClientList, ProcHaystack, ProcEnv
	t.Cleanup(func() {
		ConfigFile, SteamRoots, HeroicRoots = oc, os_, oh
		DetectStream, ClientList, ProcHaystack, ProcEnv = ods, ocl, oph, ope
	})
	return dir
}

func write(t *testing.T, path, text string) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(text), 0o644); err != nil {
		t.Fatal(err)
	}
}

func sp(s string) *string { return &s }

func TestNormalizeTitle(t *testing.T) {
	cases := map[string]string{
		"The Witcher® 3: Wild Hunt™":     "the witcher 3 wild hunt",
		"  Pokémon   Légendes - Arceus ": "pokemon legendes arceus",
		"":                               "",
	}
	for in, want := range cases {
		if got := NormalizeTitle(in); got != want {
			t.Errorf("NormalizeTitle(%q) = %q, want %q", in, got, want)
		}
	}
	if NormalizeTitle("Baldur's Gate") != NormalizeTitle("baldur s gate") {
		t.Error("apostrophe not treated as a separator")
	}
}

func TestMatchPresetExactOnly(t *testing.T) {
	presets := []string{"Flat", "Elden Ring", "Doom Eternal"}
	if MatchPreset("ELDEN RING™", presets) != "Elden Ring" {
		t.Error("ELDEN RING™")
	}
	for _, s := range []string{"Elden", "Doom", ""} {
		if MatchPreset(s, presets) != "" {
			t.Errorf("%q matched", s)
		}
	}
}

func steamTree(t *testing.T, dir string) {
	steam := filepath.Join(dir, "steam")
	other := filepath.Join(dir, "lib2")
	write(t, filepath.Join(steam, "steamapps", "libraryfolders.vdf"), fmt.Sprintf(
		"\"libraryfolders\"\n{\n\t\"0\"\n\t{\n\t\t\"path\"\t\t\"%s\"\n\t}\n"+
			"\t\"1\"\n\t{\n\t\t\"path\"\t\t\"%s\"\n\t\t\"apps\" { \"1245620\" \"1\" }\n\t}\n}\n", steam, other))
	write(t, filepath.Join(other, "steamapps", "appmanifest_1245620.acf"),
		"\"AppState\"\n{\n\t\"appid\"\t\"1245620\"\n\t\"name\"\t\"ELDEN RING\"\n}\n")
}

func TestParseVDF(t *testing.T) {
	got := ParseVDF(`"a" { "b" "c d" "e" { "f" "g\\h" } } "z" "1"`)
	want := map[string]any{"a": map[string]any{"b": "c d", "e": map[string]any{"f": `g\h`}}, "z": "1"}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("got %#v", got)
	}
}

func TestSteamTitleFromSecondLibrary(t *testing.T) {
	steamTree(t, isolate(t))
	g := IdentifyGame("eldenring.exe", 42, map[string]string{"SteamAppId": "1245620"})
	if g != (Game{"steam:1245620", "ELDEN RING", 42}) {
		t.Fatalf("got %+v", g)
	}
	for _, v := range []string{"SteamGameId", "STEAM_COMPAT_APP_ID"} {
		if k := IdentifyGame("x", 1, map[string]string{v: "1245620"}).Key; k != "steam:1245620" {
			t.Errorf("%s: %s", v, k)
		}
	}
}

func TestSteamFallbacks(t *testing.T) {
	isolate(t)
	g := IdentifyGame("Hades", 1, map[string]string{"SteamAppId": "1145360"})
	if g.Key != "steam:1145360" || g.Title != "Hades" {
		t.Errorf("unknown manifest: %+v", g)
	}
	if k := IdentifyGame("foo", 1, map[string]string{"SteamAppId": "0"}).Key; k != "exe:foo" {
		t.Errorf("zero appid: %s", k)
	}
}

func TestLutrisAndExe(t *testing.T) {
	isolate(t)
	if g := IdentifyGame("wine", 1, map[string]string{"GAME_NAME": "Diablo II"}); g != (Game{"lutris:Diablo II", "Diablo II", 1}) {
		t.Errorf("lutris: %+v", g)
	}
	if g := IdentifyGame("Celeste", -1, nil); g != (Game{"exe:celeste", "Celeste", -1}) {
		t.Errorf("exe: %+v", g)
	}
}

func TestHeroicTitle(t *testing.T) {
	dir := isolate(t)
	cache := filepath.Join(dir, "heroic", "store_cache")
	write(t, filepath.Join(cache, "legendary_library.json"),
		`{"library": [{"app_name": "Sugar", "title": "Fortnite"}, {"app_name": "abc", "title": "Rocket League"}]}`)
	write(t, filepath.Join(cache, "gog_library.json"), `{"games": [{"app_name": "123", "title": "Witcher"}]}`)
	if g := IdentifyGame("x", 1, map[string]string{"HEROIC_APP_NAME": "abc"}); g != (Game{"heroic:abc", "Rocket League", 1}) {
		t.Errorf("abc: %+v", g)
	}
	if g := IdentifyGame("x", 1, map[string]string{"HEROIC_APP_NAME": "123"}); g.Title != "Witcher" {
		t.Errorf("123: %+v", g)
	}
	if g := IdentifyGame("x", 1, map[string]string{"HEROIC_APP_NAME": "nope"}); g.Title != "x" {
		t.Errorf("nope: %+v", g)
	}
}

func TestHeroicCorruptCacheFallsBack(t *testing.T) {
	dir := isolate(t)
	cache := filepath.Join(dir, "heroic", "store_cache")
	write(t, filepath.Join(cache, "legendary_library.json"), `{"library": [1, 2]}`)
	write(t, filepath.Join(cache, "gog_library.json"), "not json")
	if g := IdentifyGame("fallback", 1, map[string]string{"HEROIC_APP_NAME": "abc"}); g.Title != "fallback" {
		t.Errorf("%+v", g)
	}
}

// ── config ──────────────────────────────────────────────────────────────────

func TestConfigDefaultsAndCorrupt(t *testing.T) {
	isolate(t)
	if c := Load(); c.Enabled || len(c.games) != 0 || IsEnabled() {
		t.Fatal("defaults")
	}
	write(t, ConfigFile, "{broken")
	if c := Load(); c.Enabled || len(c.games) != 0 {
		t.Fatal("corrupt")
	}
}

func TestEnabledRoundtrip(t *testing.T) {
	isolate(t)
	if err := SetEnabled(true); err != nil || !IsEnabled() {
		t.Fatal("on")
	}
	if err := SetEnabled(false); err != nil || IsEnabled() {
		t.Fatal("off")
	}
	if m, _ := filepath.Glob(filepath.Join(filepath.Dir(ConfigFile), "*.tmp")); len(m) != 0 {
		t.Fatal("tmp left behind")
	}
}

func TestAssociationSemantics(t *testing.T) {
	isolate(t)
	check := func(wantHas bool, want *string) {
		t.Helper()
		has, p := GetAssociation("steam:1")
		if has != wantHas || !reflect.DeepEqual(p, want) {
			t.Fatalf("got (%v, %v), want (%v, %v)", has, p, wantHas, want)
		}
	}
	check(false, nil)
	_ = SetAssociation("steam:1", "Game", sp("Footsteps"), false)
	check(true, sp("Footsteps"))
	_ = SetAssociation("steam:1", "Game", nil, false)
	check(true, nil)
	_ = SetAssociation("steam:1", "Game", nil, true)
	check(false, nil)
}

// The file stays what the Python version writes and reads.
func TestConfigFileFormat(t *testing.T) {
	isolate(t)
	write(t, ConfigFile, `{"enabled": true, "games": {"steam:2": {"title": "B", "preset": "PB"}, "bad": 3}}`)
	_ = SetAssociation("steam:1", "Pokémon", nil, false)
	b, _ := os.ReadFile(ConfigFile)
	want := "{\n  \"enabled\": true,\n  \"games\": {\n    \"steam:2\": {\n      \"title\": \"B\",\n      \"preset\": \"PB\"\n    },\n" +
		"    \"steam:1\": {\n      \"title\": \"Pokémon\",\n      \"preset\": null\n    }\n  }\n}"
	if string(b) != want {
		t.Fatalf("got\n%s", b)
	}
	var v map[string]any
	if json.Unmarshal(b, &v) != nil {
		t.Fatal("not JSON")
	}
	_ = SetAssociation("steam:2", "", nil, true)
	_ = SetAssociation("steam:1", "", nil, true)
	b, _ = os.ReadFile(ConfigFile)
	if string(b) != "{\n  \"enabled\": true,\n  \"games\": {}\n}" {
		t.Fatalf("empty: %s", b)
	}
}

func TestTargetPreset(t *testing.T) {
	isolate(t)
	g := Game{"steam:1", "Elden Ring", -1}
	if p := TargetPreset(g, []string{"Elden Ring"}); p == nil || *p != "Elden Ring" {
		t.Fatal("match")
	}
	_ = SetAssociation("steam:1", "Elden Ring", sp("Footsteps"), false)
	if p := TargetPreset(g, []string{"Elden Ring"}); p == nil || *p != "Footsteps" {
		t.Fatal("association")
	}
	_ = SetAssociation("steam:1", "Elden Ring", nil, false)
	if p := TargetPreset(g, []string{"Elden Ring"}); p != nil {
		t.Fatal("do not change")
	}
}

// ── controller ──────────────────────────────────────────────────────────────

var (
	gA = Game{"steam:1", "A", 1}
	gB = Game{"steam:2", "B", 2}
)

func makeController(targets map[string]string) (*Controller, map[string]string) {
	if targets == nil {
		targets = map[string]string{"steam:1": "PA", "steam:2": "PB"}
	}
	return NewController(func(g Game) *string {
		if p, ok := targets[g.Key]; ok {
			return &p
		}
		return nil
	}, nil), targets
}

func act(kind, preset string, g Game) *Action { return &Action{kind, preset, g} }

func eq(t *testing.T, got, want *Action) {
	t.Helper()
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("got %+v, want %+v", got, want)
	}
}

func TestApplyOnStart(t *testing.T) {
	c, _ := makeController(nil)
	eq(t, c.Tick(&gA, sp("Flat")), act("apply", "PA", gA))
	if *c.ActiveGame() != gA {
		t.Fatal("active game")
	}
	eq(t, c.Tick(&gA, sp("PA")), nil)
}

func TestNoopWhenAlreadyRight(t *testing.T) {
	c, _ := makeController(nil)
	eq(t, c.Tick(&gA, sp("PA")), nil)
	eq(t, c.Tick(nil, sp("PA")), nil)
}

func TestNoTargetNoAction(t *testing.T) {
	c, _ := makeController(map[string]string{})
	eq(t, c.Tick(&gA, sp("Flat")), nil)
	eq(t, c.Tick(nil, sp("Flat")), nil)
}

func TestNoActionWhenGameCloses(t *testing.T) {
	c, _ := makeController(nil)
	c.Tick(&gA, sp("Flat"))
	eq(t, c.Tick(nil, sp("PA")), nil)
	if c.ActiveGame() != nil {
		t.Fatal("still active")
	}
}

func TestChangeAfterCloseNotAttributedToGame(t *testing.T) {
	c, tg := makeController(nil)
	eq(t, c.Tick(&gA, sp("Flat")), act("apply", "PA", gA))
	eq(t, c.Tick(&gA, sp("Forza Horizon 6")), act("remember", "Forza Horizon 6", gA))
	tg["steam:1"] = "Forza Horizon 6"
	eq(t, c.Tick(nil, sp("Forza Horizon 6")), nil)
	eq(t, c.Tick(nil, sp("Palworld")), nil)
	eq(t, c.Tick(&gA, sp("Palworld")), act("apply", "Forza Horizon 6", gA))
	eq(t, c.Tick(&gA, sp("Forza Horizon 6")), nil)
}

func TestFlappingAndNewSession(t *testing.T) {
	c, _ := makeController(nil)
	c.Tick(&gA, sp("Flat"))
	c.Tick(nil, sp("PA"))
	eq(t, c.Tick(&gA, sp("PA")), nil)
	c.Tick(nil, sp("PA"))
	eq(t, c.Tick(&gA, sp("Other")), act("apply", "PA", gA))
}

func TestDirectSwitch(t *testing.T) {
	c, _ := makeController(nil)
	eq(t, c.Tick(&gA, sp("Flat")), act("apply", "PA", gA))
	eq(t, c.Tick(&gB, sp("PA")), act("apply", "PB", gB))
	c2, _ := makeController(map[string]string{"steam:1": "PA"})
	c2.Tick(&gA, sp("Flat"))
	eq(t, c2.Tick(&gB, sp("PA")), nil)
	if *c2.ActiveGame() != gB {
		t.Fatal("active game")
	}
}

func TestReassess(t *testing.T) {
	c, tg := makeController(nil)
	c.Tick(&gA, sp("Flat"))
	delete(tg, "steam:1")
	c.Reassess()
	eq(t, c.Tick(&gA, sp("PA")), nil)
	eq(t, c.Tick(&gA, sp("PA")), nil)

	c, tg = makeController(nil)
	c.Tick(&gA, sp("Flat"))
	if a := c.Tick(&gA, sp("Mine")); a == nil || a.Kind != "remember" {
		t.Fatal("remember")
	}
	tg["steam:1"] = "PX"
	c.Reassess()
	eq(t, c.Tick(&gA, sp("Mine")), act("apply", "PX", gA))
	eq(t, c.Tick(&gA, sp("PX")), nil)
}

func TestFailedApply(t *testing.T) {
	c, _ := makeController(nil)
	eq(t, c.Tick(&gA, sp("Flat")), act("apply", "PA", gA))
	c.ApplyFailed("PA")
	eq(t, c.Tick(&gA, sp("Flat")), nil)
	eq(t, c.Tick(&gA, sp("Mine")), act("remember", "Mine", gA))

	c, _ = makeController(nil)
	c.Tick(&gA, sp("Flat"))
	c.ApplyFailed("Other")
	eq(t, c.Tick(&gA, sp("Flat")), act("remember", "Flat", gA))
}

func TestReset(t *testing.T) {
	c, _ := makeController(nil)
	c.Tick(&gA, sp("Flat"))
	c.Reset()
	if c.ActiveGame() != nil {
		t.Fatal("not reset")
	}
}

// ── launch-time detection (audio-server clients) ────────────────────────────

func fakeClients(t *testing.T, clients [][2]string, hay map[int]string, envs map[int]map[string]string) {
	isolate(t)
	DetectStream = func(bool) (string, int, bool) { return "", -1, false }
	ClientList = func() ([]map[string]string, error) {
		var out []map[string]string
		for _, c := range clients {
			out = append(out, map[string]string{"application.name": c[0], "application.process.id": c[1]})
		}
		return out, nil
	}
	ProcHaystack = func(pid int) string { return hay[pid] }
	ProcEnv = func(pid int) map[string]string {
		if e, ok := envs[pid]; ok {
			return e
		}
		return map[string]string{}
	}
}

func TestClientFallbackFindsSilentGame(t *testing.T) {
	fakeClients(t, [][2]string{{"Steam", "1"}, {"EOSOverlayRenderer", "2"}, {"Steam Voice Settings", "3"}, {"Rocket League", "4"}},
		map[int]string{1: "/steam/steam", 2: "wine eosoverlayrenderer", 3: "/steam/x", 4: "z:/steamapps/common/rocketleague.exe"},
		map[int]map[string]string{4: {"SteamAppId": "252950"}})
	g := DetectCurrentGame()
	if g == nil || *g != (Game{"steam:252950", "Rocket League", 4}) {
		t.Fatalf("got %+v", g)
	}
}

func TestClientFallbackLauncherEnv(t *testing.T) {
	fakeClients(t, [][2]string{{"Celeste", "9"}}, nil, map[int]map[string]string{9: {"GAME_NAME": "Celeste"}})
	if g := DetectCurrentGame(); g == nil || g.Key != "lutris:Celeste" {
		t.Fatalf("got %+v", g)
	}
}

func TestClientFallbackIgnoresPlainApps(t *testing.T) {
	fakeClients(t, [][2]string{{"Spotify", "5"}, {"EOSOverlayRenderer", "6"}},
		map[int]string{6: "wine proton"}, map[int]map[string]string{5: {"SteamAppId": "0"}})
	if g := DetectCurrentGame(); g != nil {
		t.Fatalf("got %+v", g)
	}
}

// RustDesk routed to the Game channel while the game plays on Media: the
// launched game wins over the plain app on the Game channel.
func TestLaunchedClientBeatsPlainGameChannelStream(t *testing.T) {
	fakeClients(t, [][2]string{{"RustDesk", "7"}, {"PetitPlanet.exe", "8"}},
		map[int]string{8: "x:\\games\\heroic\\petitplanet.exe proton"},
		map[int]map[string]string{8: {"HEROIC_APP_NAME": "abc"}})
	DetectStream = func(bool) (string, int, bool) { return "RustDesk", 7, true }
	if g := DetectCurrentGame(); g == nil || g.Key != "heroic:abc" || g.Pid != 8 {
		t.Fatalf("got %+v", g)
	}
	// No launched client: the Game-channel stream still counts.
	ClientList = func() ([]map[string]string, error) { return nil, nil }
	if g := DetectCurrentGame(); g == nil || g.Key != "exe:rustdesk" {
		t.Fatalf("fallback: %+v", g)
	}
}

func TestStreamDetectionIdentifiesByPid(t *testing.T) {
	isolate(t)
	DetectStream = func(bool) (string, int, bool) { return "b1", 24576, true }
	ProcEnv = func(pid int) map[string]string {
		if pid == 24576 {
			return map[string]string{"SteamAppId": "2358720"}
		}
		return map[string]string{}
	}
	if g := DetectCurrentGame(); g == nil || g.Key != "steam:2358720" {
		t.Fatalf("got %+v", g)
	}
}

func TestGameNameForClips(t *testing.T) {
	// Heroic game behind RustDesk on the Game channel: the launcher title.
	fakeClients(t, [][2]string{{"PetitPlanet.exe", "8"}},
		map[int]string{8: "proton"}, map[int]map[string]string{8: {"HEROIC_APP_NAME": "abc"}})
	write(t, filepath.Join(HeroicRoots[0], "store_cache", "legendary_library.json"),
		`{"library": [{"app_name": "abc", "title": "Petit Planet"}]}`)
	DetectStream = func(bool) (string, int, bool) { return "RustDesk", 7, true }
	if n := GameName(false); n != "Petit Planet" {
		t.Fatalf("heroic: %q", n)
	}
	// A Wine game known only by its audio layer: its program name.
	ClientList = func() ([]map[string]string, error) { return nil, nil }
	DetectStream = func(bool) (string, int, bool) { return "ALSA plug-in [wine64-preloader]", 9, true }
	ProcHaystack = func(int) string { return "wine" }
	ProcEnv = func(int) map[string]string { return map[string]string{} }
	oldArgv0 := ProcArgv0
	t.Cleanup(func() { ProcArgv0 = oldArgv0 })
	ProcArgv0 = func(int) string { return `X:\Games\Some Game\Game-Win64.exe` }
	if n := GameName(false); n != "Game-Win64" {
		t.Fatalf("wine: %q", n)
	}
	// Nothing launched, strict: nothing; loose: the plain stream.
	DetectStream = func(strict bool) (string, int, bool) {
		if strict {
			return "", -1, false
		}
		return "Firefox", 3, true
	}
	if n := GameName(true); n != "" {
		t.Fatalf("strict: %q", n)
	}
	if n := GameName(false); n != "Firefox" {
		t.Fatalf("loose: %q", n)
	}
}
