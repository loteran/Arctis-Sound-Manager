package settingssanity

import (
	"bytes"
	"encoding/json"
	"os"
	"testing"
)

type mapSettings map[string]any

func (m mapSettings) Get(k string) any { return m[k] }

func canon(v any) string {
	b, _ := json.Marshal(v)
	return string(b)
}

func TestParityWithPython(t *testing.T) {
	raw, err := os.ReadFile("testdata/parity.json")
	if err != nil {
		t.Skip("testdata/parity.json missing; run gen_parity.py")
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	var cases []struct {
		Values   map[string]any `json:"values"`
		Headset  []string       `json:"headset"`
		IDs      []string       `json:"ids"`
		Findings []struct {
			Key      string `json:"key"`
			Problem  string `json:"problem"`
			Action   string `json:"action"`
			Message  string `json:"message"`
			NewValue any    `json:"new_value"`
		} `json:"findings"`
		Changed bool           `json:"changed"`
		After   map[string]any `json:"after"`
	}
	if err := dec.Decode(&cases); err != nil {
		t.Fatal(err)
	}
	total := 0
	for i, c := range cases {
		s := mapSettings(c.Values)
		got := Check(s, c.Headset, c.IDs, nil)
		if len(got) != len(c.Findings) {
			t.Fatalf("case %d: %d findings, py %d\n go %+v\n py %+v", i, len(got), len(c.Findings), got, c.Findings)
		}
		for j, f := range got {
			w := c.Findings[j]
			if f.Key != w.Key || f.Problem != w.Problem || f.Action != w.Action || f.Message != w.Message ||
				canon(f.NewValue) != canon(w.NewValue) {
				t.Fatalf("case %d finding %d:\n go %+v\n py %+v", i, j, f, w)
			}
		}
		after := mapSettings{}
		for k, v := range c.Values {
			after[k] = v
		}
		changed := Apply(s, got, func(k string, v any) { after[k] = v })
		if changed != c.Changed || canon(map[string]any(after)) != canon(c.After) {
			t.Fatalf("case %d apply: %v %s py %v %s", i, changed, canon(map[string]any(after)), c.Changed, canon(c.After))
		}
		total += len(got)
	}
	t.Logf("%d cases, %d findings", len(cases), total)
}
