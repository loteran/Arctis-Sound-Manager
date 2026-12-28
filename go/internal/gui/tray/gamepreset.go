package tray

// Port of gui/game_preset_watcher.py and the tray's "Preset for <game>"
// submenu: the automatic Sonar Game preset per detected game.

import (
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/gamepresets"
	"github.com/loteran/arctis-sound-manager/go/internal/gui/app/shared"
)

const gamePollInterval = 5 * time.Second // _POLL_INTERVAL_MS

// gameWatcher is GamePresetWatcher.
type gameWatcher struct {
	t          *Tray
	mu         sync.Mutex
	ctrl       *gamepresets.Controller
	lastGame   *gamepresets.Game
	wasEnabled bool
	inFlight   bool
	pending    string // preset being applied for an "apply" action
	poke       chan struct{}
}

func newGameWatcher(t *Tray) *gameWatcher {
	w := &gameWatcher{t: t, poke: make(chan struct{}, 1)}
	w.ctrl = gamepresets.NewController(w.resolveTarget, w.canRemember)
	return w
}

// activeGamePreset is sonar_page._active_preset_name("game").
func activeGamePreset() string {
	b, err := os.ReadFile(filepath.Join(shared.CfgDir(), ".sonar_preset_game"))
	if err != nil {
		return "Flat"
	}
	return strings.TrimSpace(string(b))
}

func (w *gameWatcher) resolveTarget(g gamepresets.Game) *string {
	var presets []string
	if w.t.cfg.Hooks.ListGamePresets != nil {
		presets = w.t.cfg.Hooks.ListGamePresets()
	}
	return gamepresets.TargetPreset(g, presets)
}

// canRemember: an explicit "Do not change" is the user's choice, not ours
// to overwrite.
func (w *gameWatcher) canRemember(g gamepresets.Game) bool {
	has, p := gamepresets.GetAssociation(g.Key)
	return !(has && p == nil)
}

// currentGame is the game seen by the last tick (nil when disabled or none).
func (w *gameWatcher) currentGame() *gamepresets.Game {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.lastGame
}

// associationChanged: the user changed a per-game choice; re-evaluate now.
func (w *gameWatcher) associationChanged() {
	w.mu.Lock()
	w.ctrl.Reassess()
	w.mu.Unlock()
	select {
	case w.poke <- struct{}{}:
	default:
	}
}

func (w *gameWatcher) run(stop chan struct{}) {
	tick := time.NewTicker(gamePollInterval)
	defer tick.Stop()
	for {
		select {
		case <-stop:
			return
		case <-tick.C:
		case <-w.poke:
		}
		w.poll()
	}
}

func (w *gameWatcher) poll() {
	if !gamepresets.IsEnabled() {
		w.mu.Lock()
		if w.wasEnabled {
			w.wasEnabled = false
			w.lastGame = nil
			w.ctrl.Reset()
		}
		w.mu.Unlock()
		return
	}
	w.mu.Lock()
	w.wasEnabled = true
	busy := w.inFlight || w.t.sonarBusy()
	if !busy {
		w.inFlight = true
	}
	w.mu.Unlock()
	if busy {
		return
	}
	game := gamepresets.DetectCurrentGame()
	w.onDetected(game)
}

func (w *gameWatcher) onDetected(game *gamepresets.Game) {
	w.mu.Lock()
	w.inFlight = false
	if !gamepresets.IsEnabled() {
		w.mu.Unlock()
		return
	}
	w.lastGame = game
	if w.t.sonarBusy() {
		w.mu.Unlock()
		return
	}
	cur := activeGamePreset()
	var current *string
	if cur != "" {
		current = &cur
	}
	action := w.ctrl.Tick(game, current)
	if action == nil {
		w.mu.Unlock()
		return
	}
	if action.Kind == "remember" {
		w.mu.Unlock()
		p := action.Preset
		if err := gamepresets.SetAssociation(action.Game.Key, action.Game.Title, &p, false); err != nil {
			w.t.log.Warn("could not save game preset choice", "err", err)
			return
		}
		w.t.Notify(pyFormat(w.t.tr("ui", "auto_preset_remembered"),
			map[string]string{"preset": p, "game": action.Game.Title}), Information, 4000)
		return
	}
	w.pending = action.Preset
	w.mu.Unlock()
	name := action.Preset
	if !w.t.applySonarPreset("game", name, func(err error) { w.onApplied(name, err) }) {
		w.mu.Lock()
		w.pending = ""
		w.ctrl.ApplyFailed(name)
		w.mu.Unlock()
	}
}

func (w *gameWatcher) onApplied(name string, err error) {
	w.mu.Lock()
	pending := w.pending
	w.pending = ""
	if pending != name {
		w.mu.Unlock()
		return
	}
	if err != nil {
		w.ctrl.ApplyFailed(name)
		w.mu.Unlock()
		return
	}
	w.mu.Unlock()
	w.t.Notify(pyFormat(w.t.tr("ui", "auto_preset_applied"), map[string]string{"preset": name}), Information, 4000)
}

// pyFormat is str.format(**kw) for plain {name} fields.
func pyFormat(s string, kw map[string]string) string {
	for k, v := range kw {
		s = strings.ReplaceAll(s, "{"+k+"}", v)
	}
	return s
}

// addGamePresetMenu is _add_game_preset_menu: "Preset for <game>" while a
// game is detected and the feature is on.
func (t *Tray) addGamePresetMenu(m *Menu) {
	if t.games == nil {
		return
	}
	game := t.games.currentGame()
	if game == nil || !gamepresets.IsEnabled() {
		return
	}
	g := *game
	has, forced := gamepresets.GetAssociation(g.Key)
	sub, item := m.Sub(pyFormat(t.tr("ui", "preset_for_game"), map[string]string{"game": g.Title}))
	choice := func(label string, checked, automatic bool, preset *string) {
		marker := "    "
		if checked {
			marker = "● "
		}
		sub.Action(marker+label, func() { t.onGamePresetChoice(g, preset, automatic) })
	}
	choice(t.tr("ui", "preset_automatic"), !has, true, nil)
	choice(t.tr("ui", "preset_do_not_change"), has && forced == nil, false, nil)
	favs := ListSonarChannelPresets("game")
	if len(favs) > 0 {
		sub.Separator()
	}
	for _, name := range favs {
		n := name
		choice(n, has && forced != nil && *forced == n, false, &n)
	}
	m.AddMenu(item, sub)
}

func (t *Tray) onGamePresetChoice(g gamepresets.Game, preset *string, automatic bool) {
	if err := gamepresets.SetAssociation(g.Key, g.Title, preset, automatic); err != nil {
		t.log.Warn("Could not save game preset choice", "err", err)
		return
	}
	if t.games != nil {
		t.games.associationChanged()
	}
	t.menuSetup()
}
