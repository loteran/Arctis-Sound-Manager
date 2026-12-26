package pw

import (
	"bytes"
	"encoding/json"
	"fmt"
	"strconv"
	"strings"
)

// The PulseAudio side, read through `pactl --format=json` where the Python
// used pulsectl. Each pulsectl call maps onto one pactl invocation:
//
//	sink_list()            pactl --format=json list sinks
//	sink_input_list()      pactl --format=json list sink-inputs
//	source_list()          pactl --format=json list sources
//	card_list()            pactl --format=json list cards
//	server_info()          pactl --format=json info
//	sink_input_move(i, s)  pactl move-sink-input I S
//	default_set(sink)      pactl set-default-sink NAME
//	source_default_set(n)  pactl set-default-source NAME
//	volume_set_all_chans   pactl set-sink(-input)-volume I RAW [RAW...]  (one raw value per channel)
//	card_profile_set       pactl set-card-profile CARD PROFILE

// Sink is a pulsectl sink or source.
type Sink struct {
	Index        int64             `json:"index"`
	Name         string            `json:"name"`
	Description  string            `json:"description"`
	Props        map[string]string `json:"proplist"`
	ChannelCount int               `json:"channel_count"`
	Volume       []float64         `json:"volume"`
	// Channels are the volume's channel names (pulsectl channel_list).
	Channels []string `json:"channels,omitempty"`
	// Card is the card index pactl reports, -1 when it does not (pactl's JSON
	// omits it on PipeWire; CardOf then matches device.id).
	Card int64 `json:"card"`
}

// SinkInput is a pulsectl sink-input.
type SinkInput struct {
	Index  int64             `json:"index"`
	Sink   int64             `json:"sink"`
	Props  map[string]string `json:"proplist"`
	Volume []float64         `json:"volume"`
}

// CardProfile is one entry of a card's profile_list.
type CardProfile struct {
	Name      string `json:"name"`
	Available bool   `json:"available"`
}

// Card is a pulsectl card.
type Card struct {
	Index         int64             `json:"index"`
	Name          string            `json:"name"`
	Props         map[string]string `json:"proplist"`
	Profiles      []CardProfile     `json:"profiles"`
	ActiveProfile string            `json:"active_profile"`
}

// ServerInfo is the part of pulsectl's server_info() ASM reads.
// A nil name is pulsectl's None (no default set).
type ServerInfo struct {
	DefaultSinkName   *string `json:"default_sink_name"`
	DefaultSourceName *string `json:"default_source_name"`
}

// VolumeFlat is pulsectl's value_flat: the mean of the channel volumes.
func VolumeFlat(v []float64) float64 {
	if len(v) == 0 {
		return 0
	}
	s := 0.0
	for _, x := range v {
		s += x
	}
	return s / float64(len(v))
}

// orderedObject decodes a JSON object keeping its key order.
func orderedObject(raw json.RawMessage) ([]string, map[string]json.RawMessage, error) {
	dec := json.NewDecoder(bytes.NewReader(raw))
	tok, err := dec.Token()
	if err != nil {
		return nil, nil, err
	}
	if d, ok := tok.(json.Delim); !ok || d != '{' {
		return nil, nil, nil // not an object (null, ...): empty
	}
	var keys []string
	vals := map[string]json.RawMessage{}
	for dec.More() {
		kt, err := dec.Token()
		if err != nil {
			return nil, nil, err
		}
		k, _ := kt.(string)
		var v json.RawMessage
		if err := dec.Decode(&v); err != nil {
			return nil, nil, err
		}
		if _, dup := vals[k]; !dup {
			keys = append(keys, k)
		}
		vals[k] = v
	}
	return keys, vals, nil
}

// volumeChannels is the channel names of a pactl volume object, in order
// (pulsectl's channel_list).
func volumeChannels(raw json.RawMessage) []string {
	keys, _, err := orderedObject(raw)
	if err != nil {
		return nil
	}
	return keys
}

func parseVolume(raw json.RawMessage) []float64 {
	keys, vals, err := orderedObject(raw)
	if err != nil {
		return nil
	}
	out := make([]float64, 0, len(keys))
	for _, k := range keys {
		var c struct {
			Value float64 `json:"value"`
		}
		_ = json.Unmarshal(vals[k], &c)
		out = append(out, c.Value/65536)
	}
	return out
}

func parseProps(raw json.RawMessage) map[string]string {
	var m map[string]any
	_ = json.Unmarshal(raw, &m)
	out := make(map[string]string, len(m))
	for k, v := range m {
		if s, ok := v.(string); ok {
			out[k] = s
		} else if v != nil {
			out[k] = fmt.Sprint(v)
		}
	}
	return out
}

type rawPulseObj struct {
	Index       int64           `json:"index"`
	Name        string          `json:"name"`
	Description string          `json:"description"`
	ChannelMap  string          `json:"channel_map"`
	Volume      json.RawMessage `json:"volume"`
	Properties  json.RawMessage `json:"properties"`
	Sink        *int64          `json:"sink"`
	Card        *int64          `json:"card"`
	Profiles    json.RawMessage `json:"profiles"`
	Active      string          `json:"active_profile"`
}

func channelCount(cm string) int {
	if cm == "" {
		return 0
	}
	return len(strings.Split(cm, ","))
}

// ParseSinks parses `pactl --format=json list sinks` (or sources).
func ParseSinks(b []byte) ([]Sink, error) {
	var raw []rawPulseObj
	if err := json.Unmarshal(b, &raw); err != nil {
		return nil, err
	}
	out := make([]Sink, 0, len(raw))
	for _, r := range raw {
		s := Sink{Index: r.Index, Name: r.Name, Description: r.Description,
			Props: parseProps(r.Properties), ChannelCount: channelCount(r.ChannelMap),
			Volume: parseVolume(r.Volume), Channels: volumeChannels(r.Volume), Card: -1}
		if r.Card != nil {
			s.Card = *r.Card
		}
		out = append(out, s)
	}
	return out, nil
}

// ParseSinkInputs parses `pactl --format=json list sink-inputs`.
func ParseSinkInputs(b []byte) ([]SinkInput, error) {
	var raw []rawPulseObj
	if err := json.Unmarshal(b, &raw); err != nil {
		return nil, err
	}
	out := make([]SinkInput, 0, len(raw))
	for _, r := range raw {
		si := SinkInput{Index: r.Index, Sink: -1, Props: parseProps(r.Properties), Volume: parseVolume(r.Volume)}
		if r.Sink != nil {
			si.Sink = *r.Sink
		}
		out = append(out, si)
	}
	return out, nil
}

// ParseCards parses `pactl --format=json list cards`.
func ParseCards(b []byte) ([]Card, error) {
	var raw []rawPulseObj
	if err := json.Unmarshal(b, &raw); err != nil {
		return nil, err
	}
	out := make([]Card, 0, len(raw))
	for _, r := range raw {
		c := Card{Index: r.Index, Name: r.Name, Props: parseProps(r.Properties), ActiveProfile: r.Active}
		keys, vals, _ := orderedObject(r.Profiles)
		for _, k := range keys {
			var p struct {
				Available bool `json:"available"`
			}
			_ = json.Unmarshal(vals[k], &p)
			c.Profiles = append(c.Profiles, CardProfile{Name: k, Available: p.Available})
		}
		out = append(out, c)
	}
	return out, nil
}

// CardOf is the card a sink belongs to (pulsectl's sink.card), or nil.
func CardOf(s Sink, cards []Card) *Card {
	for i := range cards {
		c := &cards[i]
		if s.Card >= 0 {
			if c.Index == s.Card {
				return c
			}
			continue
		}
		if dev := s.Props["device.id"]; dev != "" && c.Props["object.id"] == dev {
			return c
		}
	}
	return nil
}

// ── pactl calls ─────────────────────────────────────────────────────────────

const pactlTimeout = 10

func (t *Tools) pactl(args ...string) ([]byte, error) {
	r, err := t.run(pactlTimeout, nil, append([]string{"pactl"}, args...)...)
	if err != nil {
		return nil, err
	}
	if r.Code != 0 {
		return nil, fmt.Errorf("pactl %s: exit %d: %s", strings.Join(args, " "), r.Code, pyStrip(pyDecode(r.Stderr)))
	}
	return r.Stdout, nil
}

// PulseSinks is pulse.sink_list().
func (t *Tools) PulseSinks() ([]Sink, error) {
	b, err := t.pactl("--format=json", "list", "sinks")
	if err != nil {
		return nil, err
	}
	return ParseSinks(b)
}

// PulseSources is pulse.source_list().
func (t *Tools) PulseSources() ([]Sink, error) {
	b, err := t.pactl("--format=json", "list", "sources")
	if err != nil {
		return nil, err
	}
	return ParseSinks(b)
}

// PulseSinkInputs is pulse.sink_input_list().
func (t *Tools) PulseSinkInputs() ([]SinkInput, error) {
	b, err := t.pactl("--format=json", "list", "sink-inputs")
	if err != nil {
		return nil, err
	}
	return ParseSinkInputs(b)
}

// PulseCards is pulse.card_list().
func (t *Tools) PulseCards() ([]Card, error) {
	b, err := t.pactl("--format=json", "list", "cards")
	if err != nil {
		return nil, err
	}
	return ParseCards(b)
}

// PulseServerInfo is pulse.server_info().
func (t *Tools) PulseServerInfo() (ServerInfo, error) {
	var si ServerInfo
	b, err := t.pactl("--format=json", "info")
	if err != nil {
		return si, err
	}
	err = json.Unmarshal(b, &si)
	return si, err
}

// MoveSinkInput is pulse.sink_input_move.
func (t *Tools) MoveSinkInput(index, sink int64) error {
	_, err := t.pactl("move-sink-input", itoa(index), itoa(sink))
	return err
}

// SetDefaultSink is pulse.default_set(sink).
func (t *Tools) SetDefaultSink(name string) error {
	_, err := t.pactl("set-default-sink", name)
	return err
}

// SetDefaultSource is pulse.source_default_set(name).
func (t *Tools) SetDefaultSource(name string) error {
	_, err := t.pactl("set-default-source", name)
	return err
}

// SetCardProfile is pulse.card_profile_set.
func (t *Tools) SetCardProfile(card int64, profile string) error {
	_, err := t.pactl("set-card-profile", itoa(card), profile)
	return err
}

// rawVolumes is PulseVolumeInfo.to_struct: per channel
// min(PA_VOLUME_UI_MAX, round(v * PA_VOLUME_NORM)).
func rawVolumes(v float64, channels int) []string {
	raw := pyRound(v * 65536)
	if raw > 99957 {
		raw = 99957
	}
	out := make([]string, channels)
	for i := range out {
		out[i] = itoa(raw)
	}
	return out
}

// SetSinkInputVolumeAll is pulse.volume_set_all_chans(sink_input, v).
func (t *Tools) SetSinkInputVolumeAll(si SinkInput, v float64) error {
	_, err := t.pactl(append([]string{"set-sink-input-volume", itoa(si.Index)}, rawVolumes(v, len(si.Volume))...)...)
	return err
}

// SetSinkVolumeAll is pulse.volume_set_all_chans(sink, v).
func (t *Tools) SetSinkVolumeAll(s Sink, v float64) error {
	return t.setSinkVolumeAll(s, v)
}

// SetSinkVolumes is pulse.volume_set(sink, PulseVolumeInfo(values)).
func (t *Tools) SetSinkVolumes(s Sink, values []float64) error {
	args := []string{"set-sink-volume", itoa(s.Index)}
	for _, v := range values {
		args = append(args, rawVolumes(v, 1)...)
	}
	_, err := t.pactl(args...)
	return err
}

func (t *Tools) setSinkVolumeAll(s Sink, v float64) error {
	_, err := t.pactl(append([]string{"set-sink-volume", itoa(s.Index)}, rawVolumes(v, len(s.Volume))...)...)
	return err
}

func itoa(n int64) string { return strconv.FormatInt(n, 10) }
