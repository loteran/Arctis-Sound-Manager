package tray

import (
	"fmt"
	"os"
	"os/exec"
	"strings"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/general"
	"github.com/loteran/arctis-sound-manager/go/internal/gui/app/shared"
	"github.com/loteran/arctis-sound-manager/go/internal/hrir"
	"github.com/loteran/arctis-sound-manager/go/internal/pw"
	"github.com/loteran/arctis-sound-manager/go/internal/pwconf"
	"github.com/loteran/arctis-sound-manager/go/internal/sonarrt"
	"github.com/loteran/arctis-sound-manager/go/internal/svc"
)

// SinkLister is pulsectl's sink_list() (tests replace it).
var SinkLister = func(t *pw.Tools) ([]pw.Sink, error) { return t.PulseSinks() }

func strOf(v any) string {
	switch x := v.(type) {
	case string:
		return x
	case nil:
		return "None"
	case bool:
		if x {
			return "True"
		}
		return "False"
	}
	return fmt.Sprint(v)
}

// BuildMenu is menu_setup(): the context menu, top to bottom.
func (t *Tray) BuildMenu() []*Item {
	m := &Menu{nextID: &t.nextID}
	tr := t.tr

	// Open App
	m.Action(tr("ui", "open_app"), func() {
		if t.cfg.Hooks.OpenWindow != nil {
			t.cfg.Hooks.OpenWindow("")
		}
	})

	// Profiles
	m.Separator()
	if profiles := ListProfiles(); len(profiles) > 0 {
		active := ActiveProfileName()
		for _, p := range profiles {
			marker := "    "
			if p.Name == active && active != "" {
				marker = "● "
			}
			name := p.Name
			m.Action(marker+name, func() { t.onTrayProfile(name) })
		}
	} else {
		m.Action("— "+tr("ui", "no_profiles_saved")+" —", nil)
	}

	// EQ presets (nested submenu)
	mode := CurrentEQMode()
	modeLabel := "Custom EQ"
	if mode == "sonar" {
		modeLabel = "Sonar"
	}
	eq, eqItem := m.Sub(tr("ui", "eq_presets") + " (" + modeLabel + ")")
	if mode == "custom" {
		if presets := ListCustomPresets(); len(presets) > 0 {
			for _, name := range presets {
				n := name
				eq.Action("    "+n, func() { t.onTrayEQPreset("custom", "", n) })
			}
		} else {
			eq.Action("— "+tr("ui", "no_presets_saved")+" —", nil)
		}
	} else {
		none := "— " + tr("ui", "no_presets_saved") + " —"
		for _, ch := range SonarChannels {
			chKey := ch[0]
			sub, subItem := eq.Sub(tr("ui", chKey))
			if favs := ListSonarChannelPresets(chKey); len(favs) > 0 {
				active := SonarActivePreset(chKey)
				for _, name := range favs {
					marker := "    "
					if name == active {
						marker = "● "
					}
					n := name
					sub.Action(marker+n, func() { t.onTrayEQPreset("sonar", chKey, n) })
				}
			} else {
				sub.Action(none, nil)
			}
			eq.AddMenu(subItem, sub)
		}
	}
	m.Separator()
	m.AddMenu(eqItem, eq)

	// Per-game preset choice (only while a game is detected).
	t.addGamePresetMenu(m)

	// Reclaim audio
	m.Separator()
	m.Action(tr("ui", "reclaim_audio"), t.onReclaimAudio)

	// Output Routing (per-channel physical sink selection)
	if sinks, err := SinkLister(t.cfg.Tools); err == nil {
		outputs := LoadChannelOutputs()
		var physical []pw.Sink
		for _, s := range sinks {
			if pw.IsExternalOutputSink(s, false) {
				physical = append(physical, s)
			}
		}
		routing, routingItem := m.Sub(tr("ui", "output_routing"))
		labels := [][2]string{{"game", tr("ui", "game")}, {"chat", tr("ui", "chat")}, {"media", tr("ui", "media")}}
		if shared.Truthy(shared.ReadGeneral()["aux_enabled"]) {
			labels = append(labels, [2]string{"aux", tr("ui", "aux")})
		}
		def := tr("ui", "default_output")
		for _, l := range labels {
			chKey := l[0]
			chMenu, chItem := routing.Sub(l[1])
			current := ""
			if v, ok := outputs[chKey]; ok {
				current = strOf(v)
				if v == nil || v == "" || v == false {
					current = ""
				}
			}
			marker := "    "
			if current == "" {
				marker = "● "
			}
			chMenu.Action(marker+def, func() { t.onTrayChannelOutput(chKey, "") })
			for _, s := range physical {
				nick := firstNonEmpty(s.Props["node.description"], s.Props["node.nick"], s.Name)
				mk := "    "
				if s.Name == current {
					mk = "● "
				}
				name := s.Name
				chMenu.Action(mk+nick, func() { t.onTrayChannelOutput(chKey, name) })
			}
			routing.AddMenu(chItem, chMenu)
		}
		m.Separator()
		m.AddMenu(routingItem, routing)
	} else {
		t.log.Debug("Output routing section failed: " + err.Error())
	}

	// Maintenance
	maint, maintItem := m.Sub(tr("ui", "maintenance_menu"))
	engine := maint.Action(tr("ui", "restart_audio_engine"), t.onRestartAudioEngine)
	asm := maint.Action(tr("ui", "restart_asm"), t.onRestartASM)
	regen := maint.Action(tr("ui", "regenerate_audio_configs"), t.onRegenerateAudioConfigs)
	maint.Action(tr("ui", "report_problem_now"), t.onReportProblemNow)
	maint.Action(tr("ui", "probe_menu"), t.onOpenProbeAssistant)
	if !t.cfg.Svc.ManagerAvailable() {
		for _, a := range []*Item{engine, asm, regen} {
			a.Disabled = true
		}
	}
	m.Separator()
	m.AddMenu(maintItem, maint)

	// Headset status (power only)
	last := t.LastStatus()
	for _, k := range last.Categories() {
		obj, ok := last.M[k].(map[string]any)
		if !ok || len(obj) == 0 {
			continue
		}
		power, ok := obj["headset_power_status"].(map[string]any)
		if !ok || len(power) == 0 {
			continue
		}
		m.Separator()
		m.Action(tr("ui", "headset_status")+": "+tr("status_values", strOf(power["value"])), nil)
	}

	m.Separator()
	m.Action(tr("ui", "exit"), t.SigStop)
	return m.Items()
}

func firstNonEmpty(ss ...string) string {
	for _, s := range ss {
		if s != "" {
			return s
		}
	}
	return ""
}

func (t *Tray) menuSetup() {
	t.cfg.I18n.Refresh()
	t.mu.Lock()
	t.menuBuildCount++
	t.mu.Unlock()
	t.menu.setItems(t.BuildMenu())
}

// Items is the menu as last built (tests).
func (t *Tray) Items() []*Item {
	t.menu.mu.Lock()
	defer t.menu.mu.Unlock()
	return t.menu.root.Children
}

func (t *Tray) onTrayProfile(name string) {
	if t.cfg.Hooks.ApplyProfile == nil {
		t.log.Warn("applying a profile from the tray is not available in this build", "profile", name)
		return
	}
	if err := t.cfg.Hooks.ApplyProfile(name); err != nil {
		t.log.Warn("apply profile failed", "profile", name, "err", err)
	}
	t.menuSetup()
}

func (t *Tray) onTrayEQPreset(mode, channel, name string) {
	if mode == "custom" {
		bands, ok := CustomPresetJSON(name)
		if !ok {
			t.log.Warn(fmt.Sprintf("Custom preset '%s' not found", name))
			return
		}
		go func() {
			call := t.conn.Object(DaemonBus, SettingsPath).Go(SettingsIface+".SendEqCommand", 0, nil, bands)
			select {
			case <-call.Done:
				if call.Err != nil {
					t.log.Error("Error in send_eq_command: " + call.Err.Error())
				}
			case <-time.After(daemonCallLimit):
			}
		}()
		return
	}
	t.applySonarPreset(channel, name, nil)
}

// sonarBusy is SonarPresetApplier.is_running().
func (t *Tray) sonarBusy() bool {
	t.mu.Lock()
	defer t.mu.Unlock()
	return t.sonarRunning
}

// applySonarPreset is SonarPresetApplier.apply: false when one is already
// running (nothing started). done, when set, gets the result.
func (t *Tray) applySonarPreset(channel, name string, done func(error)) bool {
	t.mu.Lock()
	if t.sonarRunning {
		t.mu.Unlock()
		t.log.Warn("SonarPresetApplier: already running, ignoring " + channel + "/" + name)
		return false
	}
	t.sonarRunning = true
	t.mu.Unlock()
	t.sni.SetToolTip(t.tr("ui", "applying_preset") + " " + name)
	go func() {
		var err error
		if t.cfg.Hooks.ApplySonarPreset == nil {
			err = fmt.Errorf("Sonar preset apply is not available in this build")
		} else {
			err = t.cfg.Hooks.ApplySonarPreset(channel, name)
		}
		t.mu.Lock()
		t.sonarRunning = false
		t.mu.Unlock()
		// _on_sonar_preset_applied
		if err == nil {
			t.sni.SetToolTip(AppName)
			t.menuSetup()
		} else {
			t.log.Warn("Sonar preset apply failed", "channel", channel, "preset", name, "err", err)
			t.sni.SetToolTip(t.tr("ui", "preset_apply_failed") + ": " + name)
		}
		if done != nil {
			done(err)
		}
	}()
	return true
}

func (t *Tray) onReclaimAudio() {
	count, _ := t.cfg.Tools.ReclaimMisroutedStreams()
	body := t.tr("ui", "reclaim_audio_none")
	if count > 0 {
		body = fmt.Sprintf("%d — %s", count, t.tr("ui", "reclaim_audio_done"))
	}
	t.Notify(body, Information, 4000)
}

func (t *Tray) onTrayChannelOutput(channel, sink string) {
	if err := SetChannelOutput(channel, sink); err != nil {
		t.log.Warn("Failed to save channel output: " + err.Error())
	}
	t.menuSetup()
}

// runMaintenance is _run_maintenance_action: progress, then the outcome,
// both as notifications.
func (t *Tray) runMaintenance(fn func() bool, progress, done, failed string) {
	if !t.cfg.Svc.ManagerAvailable() {
		t.Notify(t.tr("ui", "service_manager_unavailable"), Warning, 5000)
		return
	}
	t.Notify(t.tr("ui", progress), Information, 3000)
	go func() {
		ok := false
		func() {
			defer func() { _ = recover() }()
			ok = fn()
		}()
		if ok {
			t.Notify(t.tr("ui", done), Information, 4000)
		} else {
			t.Notify(t.tr("ui", failed), Warning, 4000)
		}
	}()
}

func (t *Tray) reconfigMarker() string {
	home, _ := os.UserHomeDir()
	return pw.ReconfigMarkerPath(os.Getenv("XDG_RUNTIME_DIR"), home)
}

// withReconfig is `with audio_reconfiguration():`.
func (t *Tray) withReconfig(body func() bool) bool {
	ok := false
	t.cfg.Tools.AudioReconfiguration(t.reconfigMarker(), pw.DefaultReconfigWindowS, true, func(map[string]string) {
		ok = body()
	})
	return ok
}

func (t *Tray) onRestartAudioEngine() {
	t.runMaintenance(func() bool {
		return t.withReconfig(func() bool {
			return t.cfg.Svc.Restart(svc.Opts{Timeout: 20 * time.Second}, "filter-chain")
		})
	}, "restart_audio_engine_progress", "restart_audio_engine_done", "restart_audio_engine_failed")
}

func (t *Tray) onRestartASM() {
	t.runMaintenance(func() bool {
		services := []string{"arctis-manager", "filter-chain"}
		if t.cfg.Svc.IsActive("arctis-video-router") {
			services = append(services, "arctis-video-router")
		}
		return t.withReconfig(func() bool {
			return t.cfg.Svc.Restart(svc.Opts{Timeout: 20 * time.Second}, services...)
		})
	}, "restart_asm_progress", "restart_asm_done", "restart_asm_failed")
}

// sonarEnv is the pwconf environment check_and_fix_stale_configs runs in
// from the GUI process: no device_state (the daemon owns it), the general
// settings, and the real plugin / sink / HRIR lookups.
func (t *Tray) sonarEnv() *pwconf.Env {
	home, _ := os.UserHomeDir()
	g := general.Load(t.log, hrir.Valid)
	str := func(k string) string {
		if s, ok := g.Get(k).(string); ok {
			return s
		}
		return ""
	}
	env := &pwconf.Env{
		Home:                  home,
		AuxEnabled:            shared.Truthy(g.Get("aux_enabled")),
		StreamerMode:          shared.Truthy(g.Get("streamer_mode")),
		ExternalOutputSetting: str("external_output_device"),
		HrirID:                str("hrir_id"),
		Log:                   t.log,
	}
	rt := sonarrt.New(env, t.cfg.Tools, sonarrt.ControllerServices(t.cfg.Svc))
	rt.InstallEnvHooks(&sonarrt.Plugins{Home: home})
	return env
}

func (t *Tray) onRegenerateAudioConfigs() {
	t.runMaintenance(func() bool {
		t.sonarEnv().CheckAndFixStaleConfigs()
		return t.withReconfig(func() bool {
			return t.cfg.Svc.Restart(svc.Opts{Timeout: 20 * time.Second}, "filter-chain")
		})
	}, "regenerate_audio_configs_progress", "regenerate_audio_configs_done", "regenerate_audio_configs_failed")
}

func (t *Tray) onReportProblemNow() {
	if t.cfg.Hooks.ReportProblem != nil {
		t.cfg.Hooks.ReportProblem()
		return
	}
	t.log.Warn("Report a problem now: the report dialog is not part of this build; opening the window")
	if t.cfg.Hooks.OpenWindow != nil {
		t.cfg.Hooks.OpenWindow("")
	}
}

func (t *Tray) onOpenProbeAssistant() {
	if t.cfg.Hooks.Probe != nil {
		t.cfg.Hooks.Probe()
		return
	}
	t.log.Warn("Probe assistant: the dialog is not part of this build; opening the window")
	if t.cfg.Hooks.OpenWindow != nil {
		t.cfg.Hooks.OpenWindow("")
	}
}

// SigStop is QSystrayApp.sig_stop: put the default sink back (or onto the
// redirect-on-disconnect device), stop ASM's services, quit. No PipeWire
// restart on the way out.
func (t *Tray) SigStop() { t.exit(true) }

// SigTerm is the session ending (or the unit being stopped): quit, and leave
// the services alone. systemd stops them itself then, and a "systemctl stop"
// issued from here waits behind that very shutdown until it is killed.
func (t *Tray) SigTerm() { t.exit(false) }

func (t *Tray) exit(services bool) {
	t.mu.Lock()
	if t.stopping {
		t.mu.Unlock()
		return
	}
	t.mu.Unlock()
	if t.cfg.Hooks.BeforeStop != nil {
		t.cfg.Hooks.BeforeStop()
	}
	t.Stop()
	t.log.Debug("Received shutdown signal, shutting down.")
	if services && !t.cfg.NoServices {
		t.stopServices()
	}
	if t.cfg.Hooks.Quit != nil {
		t.cfg.Hooks.Quit()
	}
}

func (t *Tray) stopServices() {
	target := ""
	g := general.Load(t.log, hrir.Valid)
	if shared.Truthy(g.Get("redirect_audio_on_disconnect")) {
		if dev, _ := g.Get("redirect_audio_on_disconnect_device").(string); dev != "" {
			if sinks, err := t.cfg.Tools.PulseSinks(); err == nil {
				for _, s := range sinks {
					if s.Props["node.nick"] == dev || s.Props["node.name"] == dev || s.Name == dev {
						target = firstNonEmpty(s.Props["node.name"], s.Name)
						break
					}
				}
			} else {
				t.log.Debug(fmt.Sprintf("could not resolve redirect-on-disconnect device: %v", err))
			}
		}
	}
	pactlSet := func(sink string) {
		cmd := exec.Command("pactl", "set-default-sink", sink)
		done := make(chan error, 1)
		if err := cmd.Start(); err != nil {
			return // pactl gone
		}
		go func() { done <- cmd.Wait() }()
		select {
		case <-done:
		case <-time.After(2 * time.Second):
			_ = cmd.Process.Kill()
			t.log.Warn(fmt.Sprintf("pactl set-default-sink %s timed out", sink))
		}
	}
	prev := t.prevDefault
	if target == "" && prev != "" && !strings.HasPrefix(prev, "Arctis_") && !strings.HasPrefix(prev, "effect_input.") {
		pactlSet(prev)
	}
	ok := t.cfg.Svc.Stop(svc.Opts{Timeout: 10 * time.Second}, "arctis-manager", "arctis-video-router", "filter-chain")
	if !ok && t.cfg.Svc.DetectInit != nil && t.cfg.Svc.DetectInit() == "systemd" {
		t.log.Warn("service stop failed/timed out — killing services")
		cmd := exec.Command("systemctl", "--user", "kill", "--signal=SIGKILL",
			"arctis-manager.service", "arctis-video-router.service", "filter-chain")
		if err := cmd.Start(); err == nil {
			done := make(chan error, 1)
			go func() { done <- cmd.Wait() }()
			select {
			case <-done:
			case <-time.After(5 * time.Second):
				_ = cmd.Process.Kill()
				t.log.Warn("systemctl kill timed out")
			}
		}
	}
	if target != "" {
		pactlSet(target)
	}
}
