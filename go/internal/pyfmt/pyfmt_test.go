package pyfmt

import "testing"

func TestFloat(t *testing.T) {
	for in, want := range map[float64]string{1: "1.0", 0.25: "0.25", 1700000000.8: "1700000000.8", 1e16: "1e+16", 0.0001: "0.0001", 0.00001: "1e-05", -2.5e-7: "-2.5e-07"} {
		if got := Float(in); got != want {
			t.Errorf("Float(%v) = %q, want %q", in, got, want)
		}
	}
}

func TestRepr(t *testing.T) {
	for in, want := range map[string]string{"a": "'a'", "it's": `"it's"`, `a'"b`: `'a\'"b'`, "x\ny\x01\x7f": `'x\ny\x01\x7f'`, "\u00e9\u00a0\u200b": "'\u00e9\\xa0\\u200b'"} {
		if got := ReprString(in); got != want {
			t.Errorf("Repr(%q) = %s, want %s", in, got, want)
		}
	}
}

func TestDumps(t *testing.T) {
	got := Dumps(Obj{{"a", 1}, {"b", []string{"x", "\u00e9"}}, {"c", nil}, {"d", Obj{{"e", true}}}, {"f", 0.5}})
	want := `{"a": 1, "b": ["x", "\u00e9"], "c": null, "d": {"e": true}, "f": 0.5}`
	if got != want {
		t.Fatalf("%s", got)
	}
}
