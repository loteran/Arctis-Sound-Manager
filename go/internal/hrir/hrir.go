// Package hrir is hrir_catalog.py: the bundled HeSuVi impulse responses.
package hrir

import (
	"bufio"
	"os"
	"path/filepath"
	"strings"
)

var groups = []struct {
	name string
	ids  []string
}{
	{"Dolby", []string{"atmos", "atmos-", "dh-", "dh+", "dh++", "dht", "dht-", "dvs", "dvs+"}},
	{"CMSS-3D", []string{"cmss_game", "cmss_game-", "cmss_ent", "cmss_ent-", "cmss_rx", "cmss_rx+"}},
	{"SBX Pro Studio", []string{"sbx100", "sbx100-", "sbx67", "sbx67-", "sbx33", "sbx33-"}},
	{"Sennheiser GSX", []string{"gsx", "gsx-", "gsx+", "gsx++"}},
	{"DTS Headphone:X", []string{"dtshx", "dtshx-"}},
	{"Windows Sonic", []string{"sonic", "sonic-", "sonic+"}},
	{"Razer Surround", []string{"razer", "razer_fix"}},
	{"Out Of Your Head", []string{"ooyh0", "ooyh1"}},
	{"Waves NX", []string{"waves", "waves-"}},
	{"Flux HEar", []string{"hear"}},
	{"OpenAL / DirectSound3D", []string{"oal_dflt", "oal_cia0", "oal_cia1", "oal+", "oal++", "oal+++", "ds3d", "ds3d+", "ds3d++", "ds3d+++"}},
	{"Nahimic", []string{"nahimic", "nahimic-"}},
	{"Spatial Sound Card", []string{"ssc_dub", "ssc_hu", "ssc_hu+", "ssc_ny", "ssc_ny+", "ssc_syd", "ssc_syd+"}},
	{"None", []string{"none"}},
}

// Dir is where the WAVs and info.csv live.
var Dir string

// Option is one entry of GetListOptions("hrir_files").
type Option struct {
	ID      string  `json:"id"`
	Name    string  `json:"name"`
	Group   string  `json:"-"`
	CPUCost *string `json:"cpu_cost"`
}

func Path(id string) string { return filepath.Join(Dir, id+".wav") }

// CPUCost is hrir_cpu_cost: low / medium / high, nil when the file is missing.
func CPUCost(id string) *string {
	st, err := os.Stat(Path(id))
	if err != nil {
		return nil
	}
	c := "low"
	switch {
	case st.Size() >= 512*1024:
		c = "high"
	case st.Size() >= 128*1024:
		c = "medium"
	}
	return &c
}

func parseCSV() (ids []string, desc map[string]string) {
	desc = map[string]string{}
	f, err := os.Open(filepath.Join(Dir, "info.csv"))
	if err != nil {
		return nil, desc
	}
	defer f.Close()
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		line := strings.TrimPrefix(sc.Text(), "\ufeff")
		row := strings.Split(line, ";")
		if len(row) < 2 || strings.HasPrefix(row[0], "*") {
			continue
		}
		id := strings.TrimSpace(row[0])
		if _, err := os.Stat(Path(id)); err != nil {
			continue
		}
		if _, seen := desc[id]; !seen {
			ids = append(ids, id)
		}
		desc[id] = strings.TrimSpace(row[1])
	}
	return ids, desc
}

// Options is list_hrir_options_grouped (group filled in).
func Options() []Option {
	ids, desc := parseCSV()
	var out []Option
	seen := map[string]bool{}
	for _, g := range groups {
		for _, id := range g.ids {
			if d, ok := desc[id]; ok {
				out = append(out, Option{id, d, g.name, CPUCost(id)})
				seen[id] = true
			}
		}
	}
	for _, id := range ids {
		if !seen[id] {
			out = append(out, Option{id, desc[id], "Other", CPUCost(id)})
		}
	}
	return out
}

// Valid is is_valid_hrir_id.
func Valid(id string) bool {
	for _, o := range Options() {
		if o.ID == id {
			return true
		}
	}
	return false
}
