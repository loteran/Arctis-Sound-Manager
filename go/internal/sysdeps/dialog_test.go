package sysdeps

import (
	"bytes"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func strp(s string) *string { return &s }

func TestRefreshViewNative(t *testing.T) {
	f := newFake(t, pySpec{OSRel: strp("ID=fedora\n"), Which: []string{"pactl", "pkexec"},
		Imports: []string{"babel", "pyudev", "pulsectl", "dbus_next", "ruamel.yaml", "PySide6", "usb", "PIL"},
		Env:     map[string]string{"DBUS_SESSION_BUS_ADDRESS": "x"}})
	v, results := f.S.Refresh(f.S.DialogHostDistro())
	if len(results) == 0 || v.AllPass {
		t.Fatalf("expected failures, got %+v", v)
	}
	if v.Sub.Key != "sysdeps_sub" || v.Sub.Args["distro"] != "fedora" {
		t.Errorf("sub = %+v", v.Sub)
	}
	if v.Status.Key != "issue_count" || v.Status.Count == nil || *v.Status.Count != len(v.Rows) {
		t.Errorf("status = %+v", v.Status)
	}
	seenDegraded := false
	byName := map[string]Row{}
	for _, r := range v.Rows {
		if r.Severity == Degraded {
			seenDegraded = true
		} else if seenDegraded {
			t.Errorf("BLOCKING row %q after a DEGRADED one", r.Name)
		}
		byName[r.Name] = r
	}
	if r := byName["HRIR file (EAC_Default.wav)"]; r.Action != "run" || r.CopyLine != "asm-setup" || !r.CopyEnabled {
		t.Errorf("hrir row = %+v", r)
	}
	if r := byName[swhName]; r.Action != "install" || r.CopyLine != "sudo dnf install -y ladspa-swh-plugins" {
		t.Errorf("swh row = %+v", r)
	}
	if !v.InstallAllOK {
		t.Error("install all should be enabled")
	}
}

const swhName = "LADSPA SWH plugins (plate_1423 / sc4m_1916 / gate_1410)"

func TestRowViewImmutableHost(t *testing.T) {
	f := newFake(t, pySpec{OSRel: strp("ID=arch\n"), Which: []string{"distrobox-host-exec"},
		Env: map[string]string{"CONTAINER_ID": "arch"},
		Runs: []pyRule{{Prefix: []string{"/usr/bin/distrobox-host-exec", "cat"}, Stdout: "ID=bazzite\n"},
			{Prefix: []string{"/usr/bin/distrobox-host-exec", "sh", "-c", "test -e"}}}})
	host := f.S.DialogHostDistro()
	if host != "bazzite" {
		t.Fatalf("host = %q", host)
	}
	var pk, udev, swh *DepCheck
	for _, c := range f.S.BuildChecks() {
		switch c.Name {
		case "pkexec (polkit)":
			pk = c
		case "udev rules":
			udev = c
		case swhName:
			swh = c
		}
	}
	r := f.S.RowView(CheckResult{Check: pk}, host)
	if r.Argv != nil || r.ImmutableScript != "bazzite.sh" || r.NoPath == nil || r.NoPath.Key != "sysdeps_immutable_host" ||
		!strings.Contains(r.CopyLine, "scripts/distrobox/bazzite.sh") || !r.CopyEnabled {
		t.Errorf("pkexec row = %+v", r)
	}
	if r := f.S.RowView(CheckResult{Check: udev}, host); r.Action != "run" || r.ImmutableScript != "" {
		t.Errorf("udev row (user-run, not blocked) = %+v", r)
	}
	if r := f.S.RowView(CheckResult{Check: swh}, host); r.CopyLine != "sudo pacman -S --noconfirm swh-plugins" {
		t.Errorf("container-scope copy line = %q", r.CopyLine)
	}
	if v := f.S.SubText(host); v.Key != "sysdeps_sub_container" || v.Args["host_distro"] != "bazzite" {
		t.Errorf("sub = %+v", v)
	}
	if v := f.S.SubText(""); v.Key != "sysdeps_sub_container_unknown_host" {
		t.Errorf("sub unknown = %+v", v)
	}
}

func TestShouldShowAndMarker(t *testing.T) {
	f := newFake(t, pySpec{OSRel: strp("ID=fedora\n")})
	marker := SkipMarkerPath(f.S.Home)
	if !f.S.ShouldShowDialog(marker, "1.2.3") {
		t.Fatal("broken system should show the dialog")
	}
	if err := WriteSkipMarker(marker, "1.2.3"); err != nil {
		t.Fatal(err)
	}
	if b, _ := os.ReadFile(marker); string(b) != "1.2.3" {
		t.Errorf("marker = %q", b)
	}
	if f.S.ShouldShowDialog(marker, "1.2.3") {
		t.Error("marker for this version should hide the dialog")
	}
	if !f.S.ShouldShowDialog(marker, "1.2.4") {
		t.Error("marker for another version must not hide it")
	}
}

func TestDeepFilter(t *testing.T) {
	f := newFake(t, pySpec{})
	f.S.Glob = func(string) ([]string, error) { return nil, nil }
	url, name, ok := f.S.DeepFilterAsset()
	if !ok || name != "libdeep_filter_ladspa-0.5.6-x86_64-unknown-linux-gnu.so" ||
		url != "https://github.com/Rikorose/DeepFilterNet/releases/download/v0.5.6/"+name {
		t.Fatalf("asset = %q %q %v", url, name, ok)
	}
	f.S.Machine = "riscv64"
	if _, _, ok := f.S.DeepFilterAsset(); ok {
		t.Error("no asset for riscv64")
	}
	f.S.Machine = "aarch64"
	f.S.Glob = func(p string) ([]string, error) {
		if p == "/usr/lib/ld-musl-*" {
			return []string{"/usr/lib/ld-musl-aarch64.so.1"}, nil
		}
		return nil, nil
	}
	if _, _, ok := f.S.DeepFilterAsset(); ok {
		t.Error("no glibc asset on musl")
	}
	f.S.Glob = func(string) ([]string, error) { return nil, nil }
	f.S.Machine = "x86_64"
	calls := 0
	f.S.Download = func(string) ([]byte, error) { calls++; return []byte("<html>nope</html>"), nil }
	if got := f.S.EnsureDeepFilterPlugin(false); got != "" || calls != 1 {
		t.Errorf("invalid payload: got %q calls %d", got, calls)
	}
	elf := append([]byte("\x7fELF"), bytes.Repeat([]byte{0}, 200_000)...)
	f.S.Download = func(string) ([]byte, error) { calls++; return elf, nil }
	got := f.S.EnsureDeepFilterPlugin(false)
	want := filepath.Join(f.S.Home, ".ladspa", "libdeep_filter_ladspa-0.5.6-x86_64-unknown-linux-gnu.so")
	if got != want {
		t.Fatalf("ensure = %q want %q", got, want)
	}
	if st, err := os.Stat(want); err != nil || st.Mode().Perm() != 0o644 {
		t.Errorf("installed file: %v %v", st, err)
	}
	// Present now: found, never re-downloaded.
	if again := f.S.EnsureDeepFilterPlugin(false); again != want || calls != 2 {
		t.Errorf("second ensure = %q (calls %d)", again, calls)
	}
}

func TestShlexQuote(t *testing.T) {
	for in, want := range map[string]string{
		"":           "''",
		"abc-1.2/x":  "abc-1.2/x",
		"a b":        "'a b'",
		"it's":       `'it'"'"'s'`,
		"$(x)":       "'$(x)'",
		"ü":          "'ü'",
		"--user=a,b": "--user=a,b",
	} {
		if got := ShlexQuote(in); got != want {
			t.Errorf("quote %q = %q want %q", in, got, want)
		}
	}
}
