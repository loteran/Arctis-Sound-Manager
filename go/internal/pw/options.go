package pw

// Port of dbus_service.py's GetListOptions sink/source lists.

import "strings"

// Option is one {id, name} entry of GetListOptions.
type Option struct {
	ID   string `json:"id"`
	Name string `json:"name"`
}

// BuildSinkOptions is build_sink_options: the device-picker entries for
// "pulse_audio_devices" or "external_audio_devices".
func BuildSinkOptions(sinks []Sink, listName string) []Option {
	type listed struct {
		s        Sink
		nodeName string
	}
	var ls []listed
	for _, s := range sinks {
		nodeName := s.Props["node.name"]
		if listName == "external_audio_devices" &&
			!IsExternalOutputSink(Sink{Name: nodeName, Props: s.Props}, true) {
			continue
		}
		ls = append(ls, listed{s, nodeName})
	}
	unstable := UnstableNicks(sinks)
	out := []Option{}
	for _, l := range ls {
		id := firstNonEmpty(SinkIdentity(l.s, unstable), l.nodeName)
		name := firstNonEmpty(SinkLabel(l.s, unstable), l.nodeName)
		if id == "" || name == "" {
			continue
		}
		dup := false
		for _, r := range out {
			if r.ID == id {
				dup = true
				break
			}
		}
		if !dup {
			out = append(out, Option{id, name})
		}
	}
	return out
}

// Micro source synthetic ids.
const (
	MicroSourceAuto   = "__auto__"
	MicroSourceManual = "__manual__"
)

// PulseAudioSourcesOptions is _get_pulse_audio_sources_options: the "auto"
// and "manual" entries (labels already translated by the caller), then
// every real input from MicroSourceOptions.
func PulseAudioSourcesOptions(autoLabel, manualLabel string, sources []Sink) []Option {
	out := []Option{{MicroSourceAuto, autoLabel}, {MicroSourceManual, manualLabel}}
	for _, o := range MicroSourceOptions(sources) {
		out = append(out, Option(o))
	}
	return out
}

// GetPulseAudioSourcesOptions reads the sources and builds the list; an
// unreadable source list gives just the two synthetic entries.
func (t *Tools) GetPulseAudioSourcesOptions(autoLabel, manualLabel string) []Option {
	sources, err := t.PulseSources()
	if err != nil {
		sources = nil
	}
	return PulseAudioSourcesOptions(autoLabel, manualLabel, sources)
}

// MicroAutoLabel picks the "auto" entry's label the way the daemon does:
// tr looks a settings_values key up in the active language. isGeneric is
// core.generic_devices() returning a dict (genericInput its "input");
// haveDevice is device_config being set.
func MicroAutoLabel(tr func(key string) string, isGeneric bool, genericInput string, haveDevice bool) string {
	label := tr("micro_source_auto")
	if isGeneric {
		if genericInput == "" {
			genericInput = "—"
		}
		return strings.ReplaceAll(tr("micro_source_auto_generic"), "{device}", genericInput)
	}
	if !haveDevice {
		return tr("micro_source_auto_absent")
	}
	return label
}
