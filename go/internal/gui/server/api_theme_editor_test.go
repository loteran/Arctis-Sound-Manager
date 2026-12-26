package server

import (
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"sort"
	"strings"
	"testing"
)

type themeResult struct {
	OK  json.RawMessage `json:"ok"`
	Err string          `json:"err"`
}

func (r themeResult) errText() string {
	if i := strings.Index(r.Err, ": "); i >= 0 {
		return r.Err[i+2:]
	}
	return r.Err
}

func themeFiles(dir string) map[string]string {
	out := map[string]string{}
	fs, _ := filepath.Glob(filepath.Join(dir, "*.ini"))
	sort.Strings(fs)
	for _, f := range fs {
		b, _ := os.ReadFile(f)
		out[filepath.Base(f)] = string(b)
	}
	return out
}

func TestThemeEditorParityWithPython(t *testing.T) {
	raw, err := os.ReadFile("testdata/theme_editor/parity.json")
	if err != nil {
		t.Fatal(err)
	}
	var p struct {
		Slug  [][2]string `json:"slug"`
		Saves []struct {
			Label  string            `json:"label"`
			Colors map[string]string `json:"colors"`
			ID     *string           `json:"id"`
			Result themeResult       `json:"result"`
			Files  map[string]string `json:"files"`
		} `json:"saves"`
		Imports []struct {
			Text, Stem string
			Result     themeResult       `json:"result"`
			Files      map[string]string `json:"files"`
		} `json:"imports"`
		Links []struct {
			Name   string            `json:"name"`
			Colors map[string]string `json:"colors"`
			Result themeResult       `json:"result"`
		} `json:"links"`
		Decodes []struct {
			URL    string      `json:"url"`
			IsLink bool        `json:"is_link"`
			Result themeResult `json:"result"`
		} `json:"decodes"`
	}
	if err := json.Unmarshal(raw, &p); err != nil {
		t.Fatal(err)
	}
	for _, s := range p.Slug {
		if got := Slugify(s[0]); got != s[1] {
			t.Errorf("Slugify(%q) = %q want %q", s[0], got, s[1])
		}
	}
	dir := t.TempDir()
	for i, s := range p.Saves {
		id := ""
		if s.ID != nil {
			id = *s.ID
		}
		got, err := SaveUserTheme(dir, s.Label, s.Colors, id)
		check(t, i, "save", got, err, s.Result)
		if f := themeFiles(dir); !reflect.DeepEqual(f, s.Files) {
			t.Errorf("save %d files:\n%q\nwant\n%q", i, f, s.Files)
		}
	}
	for i, s := range p.Imports {
		dir := t.TempDir()
		got, err := ImportThemeINI(dir, s.Text, s.Stem)
		check(t, i, "import", got, err, s.Result)
		if f := themeFiles(dir); !reflect.DeepEqual(f, s.Files) {
			t.Errorf("import %d files:\n%q\nwant\n%q", i, f, s.Files)
		}
	}
	for i, l := range p.Links {
		got, err := BuildThemeLink(l.Name, l.Colors)
		check(t, i, "link", got, err, l.Result)
	}
	for i, d := range p.Decodes {
		if IsThemeLink(d.URL) != d.IsLink {
			t.Errorf("decode %d %q: is_link %v", i, d.URL, !d.IsLink)
		}
		name, colors, err := DecodeThemeLink(d.URL)
		var got any
		if err == nil {
			got = map[string]any{"name": name, "colors": colors}
		}
		check(t, i, "decode", got, err, d.Result)
	}
}

func check(t *testing.T, i int, what string, got any, err error, want themeResult) {
	t.Helper()
	if want.Err != "" {
		if err == nil || err.Error() != want.errText() {
			t.Errorf("%s %d: err %v want %q", what, i, err, want.errText())
		}
		return
	}
	if err != nil {
		t.Errorf("%s %d: unexpected err %v", what, i, err)
		return
	}
	var w, g any
	json.Unmarshal(want.OK, &w)
	b, _ := json.Marshal(got)
	json.Unmarshal(b, &g)
	if !reflect.DeepEqual(g, w) {
		t.Errorf("%s %d: %v want %v", what, i, g, w)
	}
}
