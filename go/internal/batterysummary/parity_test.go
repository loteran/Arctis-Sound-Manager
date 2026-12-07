package batterysummary

import (
	"bytes"
	"encoding/json"
	"os"
	"reflect"
	"strconv"
	"testing"
)

func tr(section, key string) string { return "<" + section + ":" + key + ">" }

func TestParityWithPython(t *testing.T) {
	raw, err := os.ReadFile("testdata/parity.json")
	if err != nil {
		t.Skip("testdata/parity.json missing; run gen_parity.py")
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	var cases []struct {
		Status any        `json:"status"`
		Text   *string    `json:"text"`
		Levels [][]string `json:"levels"`
		Case   any        `json:"case"`
	}
	if err := dec.Decode(&cases); err != nil {
		t.Fatal(err)
	}
	for i, c := range cases {
		text, ok := BudsText(c.Status, tr)
		if ok != (c.Text != nil) || (ok && text != *c.Text) {
			t.Errorf("case %d text: go %q/%v py %v", i, text, ok, c.Text)
		}
		var levels [][]string
		for _, l := range BudsLevels(c.Status, tr) {
			levels = append(levels, []string{l.Side, l.Reading})
		}
		if len(levels)+len(c.Levels) > 0 && !reflect.DeepEqual(levels, c.Levels) {
			t.Errorf("case %d levels: go %v py %v", i, levels, c.Levels)
		}
		n, ok := CasePercent(c.Status)
		var want any
		if ok {
			want = json.Number(strconv.Itoa(n))
			if b, isBool := c.Case.(bool); isBool {
				want = b == (n == 1) && b
				if !b && n == 0 {
					want = false
				}
			}
		}
		if !reflect.DeepEqual(want, c.Case) {
			t.Errorf("case %d case_percent: go %d/%v py %v", i, n, ok, c.Case)
		}
	}
	t.Logf("%d cases", len(cases))
}
