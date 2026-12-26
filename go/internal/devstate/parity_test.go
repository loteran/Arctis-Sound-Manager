package devstate

import (
	"encoding/json"
	"io"
	"log/slog"
	"os"
	"reflect"
	"testing"
)

func TestParityWithPython(t *testing.T) {
	raw, err := os.ReadFile("testdata/parity.json")
	if err != nil {
		t.Skip("testdata/parity.json missing; run gen_parity.py")
	}
	var ops []struct {
		Op    string   `json:"op"`
		Args  []string `json:"args"`
		State []any    `json:"state"`
	}
	if err := json.Unmarshal(raw, &ops); err != nil {
		t.Fatal(err)
	}
	s := New()
	s.Log = slog.New(slog.NewTextHandler(io.Discard, nil))
	for i, op := range ops {
		if op.Op == "clear" {
			s.Clear()
		} else {
			a := op.Args
			s.SetCurrentDevice(a[0], a[1], a[2], a[3], a[4], a[5])
		}
		got := []any{s.IsDeviceSet(), s.PhysicalOutGame(), s.PhysicalOutChat(), s.PhysicalOut(),
			s.PhysicalIn(), s.SpatialEngine(), s.DeviceName(), s.ChannelLabel()}
		if !reflect.DeepEqual(got, op.State) {
			t.Fatalf("op %d %v: go %v py %v", i, op, got, op.State)
		}
	}
	t.Logf("%d ops checked", len(ops))
}

func TestDefaultIsCleared(t *testing.T) {
	if Default.SpatialEngine() != "hesuvi" || IsDeviceSet() {
		t.Fatal("default state")
	}
}
