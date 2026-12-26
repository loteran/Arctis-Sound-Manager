package sonarrt

import (
	"strings"

	"github.com/loteran/arctis-sound-manager/go/internal/pw"
	"github.com/loteran/arctis-sound-manager/go/internal/pwconf"
)

// ApplyHRIRChoice is apply_hrir_choice: copy the chosen (or default) HRIR
// over the convolver WAV, restart filter-chain (the convolvers only read it
// at load) and re-own the EQ→target links. An error is the OSError Python
// raises from the copy, before any restart.
func (r *Runtime) ApplyHRIRChoice(hrirID string) error {
	if err := r.Env.InstallHRIRChoice(hrirID); err != nil {
		return err
	}
	r.RestartFilterChain()
	r.EnsureSpatialEQLinks(r.SpatialChannels(), nil, nil)
	return nil
}

// RegenerateHesuviIfChanged is regenerate_hesuvi_if_changed(live_apply):
// true when a HeSuVi conf changed in a way the running chain could not take
// live, i.e. filter-chain must be restarted.
func (r *Runtime) RegenerateHesuviIfChanged(liveApply bool) bool {
	if liveApply {
		return r.Env.RegenerateHesuviIfChanged(r.LiveApplyHesuvi)
	}
	return r.Env.RegenerateHesuviIfChanged(nil)
}

// ApplySpatialAudioChange is apply_spatial_audio_change (#169): regenerate
// the HeSuVi confs, push value-only changes live, and only on a structural
// change restart filter-chain and re-own the spatial and last-hop links.
// True when it restarted.
func (r *Runtime) ApplySpatialAudioChange() bool {
	if !r.RegenerateHesuviIfChanged(true) {
		return false
	}
	r.RestartFilterChain()
	r.EnsureSpatialEQLinks(r.SpatialChannels(), nil, nil)
	r.EnsurePhysicalOutputLinks(nil, nil)
	return true
}

// LiveApplyHesuvi is _live_apply_hesuvi: push a value-only HeSuVi change
// into the running chain(s) with pw-cli set-param. False when the change is
// structural or a node refused it (the caller then restarts).
func (r *Runtime) LiveApplyHesuvi(channel, old, new string) bool {
	controls, ok, err := DiffHesuviControls(old, new)
	if err != nil || !ok {
		// A ValueError from float() propagates in Python; the caller of
		// regenerate_hesuvi_if_changed would see it. Treated as structural.
		return false
	}
	if len(controls) == 0 {
		return true
	}
	var nodes []string
	byNode := map[string][]pw.Control{}
	for _, c := range controls {
		var node string
		switch {
		case strings.HasPrefix(c.Key, "dmix"):
			node = pwconf.DownmixInputNode(channel)
		case strings.HasPrefix(c.Key, "lvl"):
			node = pwconf.LevelsInputNode(channel)
		default:
			node = pwconf.HesuviInputNode(channel)
		}
		if _, seen := byNode[node]; !seen {
			nodes = append(nodes, node)
		}
		byNode[node] = append(byNode[node], c)
	}
	for _, n := range nodes {
		if !r.Tools.SetFilterControls(n, byNode[n]) {
			return false
		}
	}
	r.log().Info("HeSuVi: live-applied", "channel", channel, "controls", controls)
	return true
}
