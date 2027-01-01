package tray

import (
	"bufio"
	"errors"
	"log/slog"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/godbus/dbus/v5"

	"github.com/loteran/arctis-sound-manager/go/internal/gui/app/shared"
	"github.com/loteran/arctis-sound-manager/go/internal/pw"
	"github.com/loteran/arctis-sound-manager/go/internal/svc"
)

// privateBus starts a dbus-daemon of the test's own: nothing is registered
// on the live session.
func privateBus(t *testing.T) string {
	t.Helper()
	bin, err := exec.LookPath("dbus-daemon")
	if err != nil {
		t.Skip("no dbus-daemon")
	}
	dir := t.TempDir()
	conf := filepath.Join(dir, "bus.conf")
	os.WriteFile(conf, []byte(`<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig><type>session</type><listen>unix:dir=`+dir+`</listen>
<policy context="default"><allow send_destination="*" eavesdrop="true"/><allow eavesdrop="true"/><allow own="*"/></policy>
</busconfig>`), 0o644)
	cmd := exec.Command(bin, "--config-file="+conf, "--nofork", "--print-address")
	out, _ := cmd.StdoutPipe()
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { cmd.Process.Kill(); cmd.Wait() })
	addr, err := bufio.NewReader(out).ReadString('\n')
	if err != nil {
		t.Fatal(err)
	}
	return strings.TrimSpace(addr)
}

type fakeWatcher struct {
	mu  sync.Mutex
	got []string
}

func (w *fakeWatcher) RegisterStatusNotifierItem(s string) *dbus.Error {
	w.mu.Lock()
	w.got = append(w.got, s)
	w.mu.Unlock()
	return nil
}

type fakeDaemon struct{ status string }

func (d *fakeDaemon) GetStatus() (string, *dbus.Error) { return d.status, nil }
func (d *fakeDaemon) ShowSplash() *dbus.Error          { return nil }

func waitFor(t *testing.T, what string, f func() bool) {
	t.Helper()
	for i := 0; i < 200; i++ {
		if f() {
			return
		}
		time.Sleep(20 * time.Millisecond)
	}
	t.Fatal("timed out waiting for " + what)
}

func TestSNIOnPrivateBus(t *testing.T) {
	if _, err := os.Stat(IconPath()); err != nil {
		t.Skip("no GUI images")
	}
	root := repoRoot(t)
	t.Setenv("ASM_LANG_DIR", filepath.Join(root, "src", "arctis_sound_manager", "lang"))
	home := t.TempDir()
	t.Setenv("HOME", home)
	t.Setenv("XDG_CONFIG_HOME", filepath.Join(home, ".config"))
	addr := privateBus(t)

	host, err := dbus.Connect(addr)
	if err != nil {
		t.Fatal(err)
	}
	defer host.Close()
	w := &fakeWatcher{}
	host.Export(w, watcherPath, watcherName)
	host.RequestName(watcherName, 0)
	d := &fakeDaemon{status: `{"headset": {"headset_battery_charge": {"value": 64, "type": "percentage"}, "headset_power_status": {"value": "on"}}}`}
	host.Export(d, StatusPath, StatusIface)
	host.Export(d, SettingsPath, SettingsIface)
	host.RequestName(DaemonBus, 0)

	conn, err := dbus.Connect(addr)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	c := svc.New(slog.Default())
	c.LookPath = func(string) string { return "" }
	opened := make(chan string, 4)
	old := SinkLister
	SinkLister = func(*pw.Tools) ([]pw.Sink, error) { return nil, errors.New("no pulse") }
	defer func() { SinkLister = old }()
	tr, err := New(Config{Conn: conn, Svc: c, I18n: shared.LoadI18n("en", slog.Default()), NoServices: true,
		Hooks: Hooks{OpenWindow: func(tok string) { opened <- tok }}})
	if err != nil {
		t.Fatal(err)
	}
	defer tr.Stop()
	if !strings.HasPrefix(tr.Service(), "org.kde.StatusNotifierItem-") {
		t.Fatal(tr.Service())
	}
	tr.Start()
	waitFor(t, "registration", func() bool {
		w.mu.Lock()
		defer w.mu.Unlock()
		return len(w.got) == 1 && w.got[0] == tr.Service()
	})

	item := host.Object(tr.Service(), sniPath)
	waitFor(t, "battery tooltip", func() bool {
		v, err := item.GetProperty(sniIface + ".ToolTip")
		if err != nil {
			return false
		}
		s, ok := v.Value().([]any)
		return ok && len(s) == 4 && s[2] == "Arctis — 64%"
	})
	for name, want := range map[string]any{"Category": "ApplicationStatus", "Status": "Active", "Title": AppName,
		"Menu": MenuPath, "ItemIsMenu": false, "Id": AppName} {
		v, err := item.GetProperty(sniIface + "." + name)
		if err != nil || v.Value() != want {
			t.Errorf("%s = %v (%v), want %v", name, v.Value(), err, want)
		}
	}
	v, err := item.GetProperty(sniIface + ".IconPixmap")
	if err != nil {
		t.Fatal(err)
	}
	pix, ok := v.Value().([][]any)
	if !ok || len(pix) != 1 || pix[0][0] != int32(64) || len(pix[0][2].([]byte)) != 64*64*4 {
		t.Fatalf("IconPixmap %T", v.Value())
	}

	// Left click → open the window, with the activation token handed before.
	item.Call(sniIface+".ProvideXdgActivationToken", 0, "tok-1")
	if err := item.Call(sniIface+".Activate", 0, int32(0), int32(0)).Err; err != nil {
		t.Fatal(err)
	}
	select {
	case tok := <-opened:
		if tok != "tok-1" {
			t.Errorf("token %q", tok)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("Activate did not open the window")
	}

	// The menu: AboutToShow rebuilds, GetLayout carries Qt's properties.
	menu := host.Object(tr.Service(), MenuPath)
	var need bool
	if err := menu.Call(menuIface+".AboutToShow", 0, int32(0)).Store(&need); err != nil || !need {
		t.Fatalf("AboutToShow %v %v", need, err)
	}
	var rev uint32
	var lay layout
	if err := menu.Call(menuIface+".GetLayout", 0, int32(0), int32(-1), []string{}).Store(&rev, &lay); err != nil {
		t.Fatal(err)
	}
	if len(lay.Children) == 0 {
		t.Fatal("empty layout")
	}
	first := lay.Children[0].Value().([]any)
	props := first[1].(map[string]dbus.Variant)
	if props["label"].Value() != "Open Arctis Sound Manager" || props["enabled"].Value() != true || props["visible"].Value() != true {
		t.Fatalf("first item %v", props)
	}
	labels := []string{}
	var maintID int32
	for _, ch := range lay.Children {
		s := ch.Value().([]any)
		p := s[1].(map[string]dbus.Variant)
		if p["type"].Value() == "separator" {
			labels = append(labels, "--")
			continue
		}
		l := p["label"].Value().(string)
		labels = append(labels, l)
		if l == "Maintenance" {
			maintID = s[0].(int32)
			if p["children-display"].Value() != "submenu" {
				t.Error("Maintenance is not a submenu")
			}
			for _, sub := range s[2].([]dbus.Variant) {
				sp := sub.Value().([]any)[1].(map[string]dbus.Variant)
				if strings.HasPrefix(sp["label"].Value().(string), "Restart") && sp["enabled"].Value() != false {
					t.Errorf("%v enabled without a service manager", sp["label"])
				}
			}
		}
	}
	want := "Open Arctis Sound Manager|--|— No profiles saved —|--|EQ Presets (Custom EQ)|--|Bring audio to headset|--|Maintenance|--|Headset Status: On|--|Exit"
	if strings.Join(labels, "|") != want {
		t.Errorf("menu %s", strings.Join(labels, "|"))
	}
	var gp []groupProps
	if err := menu.Call(menuIface+".GetGroupProperties", 0, []int32{maintID}, []string{"label"}).Store(&gp); err != nil || len(gp) != 1 ||
		gp[0].Props["label"].Value() != "Maintenance" || len(gp[0].Props) != 1 {
		t.Errorf("GetGroupProperties %v %v", gp, err)
	}
	// Clicking "Open" opens the window.
	openID := first[0].(int32)
	if err := menu.Call(menuIface+".Event", 0, openID, "clicked", dbus.MakeVariant(int32(0)), uint32(0)).Err; err != nil {
		t.Fatal(err)
	}
	select {
	case <-opened:
	case <-time.After(2 * time.Second):
		t.Fatal("clicking Open did nothing")
	}
	menu.Call(menuIface+".Event", 0, int32(0), "closed", dbus.MakeVariant(int32(0)), uint32(0))
	tr.mu.Lock()
	polling := tr.polling
	tr.mu.Unlock()
	if polling {
		t.Error("menu closed but still polling every 2 s")
	}
}

func TestConvertMnemonic(t *testing.T) {
	for in, want := range map[string]string{"Gaming & Fun": "Gaming _ Fun", "A&B": "A_B", "end&": "end&", "plain_x": "plain_x"} {
		if got := convertMnemonic(in); got != want {
			t.Errorf("%q → %q, want %q", in, got, want)
		}
	}
}
