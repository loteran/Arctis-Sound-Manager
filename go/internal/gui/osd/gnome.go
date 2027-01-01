package osd

import (
	"encoding/json"
	"log/slog"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"time"

	"github.com/godbus/dbus/v5"
)

// The GNOME Shell extension (desktop/gnome-shell/<uuid>/extension.js).
const (
	GnomeExtensionUUID = "asm-chatmix-osd@loteran.github.com"
	GnomeOSDBusName    = daemonBus + ".ChatMixOsd"
	GnomeOSDPath       = dbus.ObjectPath("/name/giacomofurlan/ArctisManager/Next/ChatMixOsd")
)

// IsGnomeSession is is_gnome_session.
func IsGnomeSession() bool {
	return strings.Contains(strings.ToLower(os.Getenv("XDG_CURRENT_DESKTOP")), "gnome")
}

// gnomeState is the JSON GnomeShellOsd._show sends: {"position", **style}.
func gnomeState(st Style, value int) string {
	m := map[string]any{
		"position": value, "left_label": st.LeftLabel, "right_label": st.RightLabel,
		"left_colors": st.LeftColors, "chat_color": st.ChatColor, "text_color": st.TextColor,
		"bg_color": st.BgColor, "border_color": st.BorderColor, "cap_color": st.CapColor,
	}
	if st.Fill {
		m["fill"] = true
	}
	b, _ := json.Marshal(m)
	return string(b)
}

// ShowGnome is GnomeShellOsd._show: a no-reply Show(json) to the extension,
// silent when it is not on the bus.
func ShowGnome(conn *dbus.Conn, st Style, value int) {
	if conn == nil {
		return
	}
	var has bool
	if conn.BusObject().Call("org.freedesktop.DBus.NameHasOwner", 0, GnomeOSDBusName).Store(&has) != nil || !has {
		return
	}
	conn.Object(GnomeOSDBusName, GnomeOSDPath).Go(GnomeOSDBusName+".Show", dbus.FlagNoReplyExpected, nil, gnomeState(st, value))
}

func gnomeExtensionInstalled() bool {
	dataHome := os.Getenv("XDG_DATA_HOME")
	if dataHome == "" {
		h, _ := os.UserHomeDir()
		dataHome = filepath.Join(h, ".local", "share")
	}
	dirs := os.Getenv("XDG_DATA_DIRS")
	if dirs == "" {
		dirs = "/usr/local/share:/usr/share"
	}
	for _, d := range append([]string{dataHome}, strings.Split(dirs, ":")...) {
		if d == "" {
			continue
		}
		if st, err := os.Stat(filepath.Join(d, "gnome-shell", "extensions", GnomeExtensionUUID)); err == nil && st.IsDir() {
			return true
		}
	}
	return false
}

func gnomeExtensionMarker() string {
	base := os.Getenv("XDG_STATE_HOME")
	if base == "" {
		h, _ := os.UserHomeDir()
		base = filepath.Join(h, ".local", "state")
	}
	return filepath.Join(base, "arctis-sound-manager", "gnome-chatmix-osd-enabled")
}

var gvStr = regexp.MustCompile(`'((?:[^'\\]|\\.)*)'|"((?:[^"\\]|\\.)*)"`)

// ParseStrv reads gsettings' printed `as` ("@as []" or "['a', 'b']").
func ParseStrv(raw string) []string {
	raw = strings.TrimSpace(strings.TrimPrefix(strings.TrimSpace(raw), "@as"))
	out := []string{}
	for _, m := range gvStr.FindAllStringSubmatch(raw, -1) {
		s := m[1]
		if s == "" {
			s = m[2]
		}
		out = append(out, strings.NewReplacer(`\'`, `'`, `\"`, `"`, `\\`, `\`).Replace(s))
	}
	return out
}

// PyStrList is str(list_of_str), which gsettings parses as an `as`.
func PyStrList(l []string) string {
	parts := make([]string, len(l))
	for i, s := range l {
		if strings.Contains(s, "'") && !strings.Contains(s, `"`) {
			parts[i] = `"` + strings.ReplaceAll(s, `\`, `\\`) + `"`
		} else {
			parts[i] = "'" + strings.NewReplacer(`\`, `\\`, `'`, `\'`).Replace(s) + "'"
		}
	}
	return "[" + strings.Join(parts, ", ") + "]"
}

func run(timeout time.Duration, name string, args ...string) ([]byte, error) {
	cmd := exec.Command(name, args...)
	done := make(chan struct{})
	var out []byte
	var err error
	go func() { out, err = cmd.Output(); close(done) }()
	select {
	case <-done:
		return out, err
	case <-time.After(timeout):
		if cmd.Process != nil {
			_ = cmd.Process.Kill()
		}
		<-done
		return nil, exec.ErrWaitDelay
	}
}

// EnableGnomeExtensionOnce is enable_gnome_extension_once.
func EnableGnomeExtensionOnce(log *slog.Logger) {
	marker := gnomeExtensionMarker()
	if !IsGnomeSession() || !gnomeExtensionInstalled() {
		return
	}
	if _, err := os.Stat(marker); err == nil {
		return
	}
	out, err := run(5*time.Second, "gsettings", "get", "org.gnome.shell", "enabled-extensions")
	if err != nil {
		log.Info("Could not enable the GNOME ChatMix OSD extension: " + err.Error())
		return
	}
	enabled := ParseStrv(string(out))
	has := false
	for _, e := range enabled {
		if e == GnomeExtensionUUID {
			has = true
		}
	}
	if !has {
		if _, err := run(5*time.Second, "gsettings", "set", "org.gnome.shell", "enabled-extensions",
			PyStrList(append(enabled, GnomeExtensionUUID))); err != nil {
			log.Info("Could not enable the GNOME ChatMix OSD extension: " + err.Error())
			return
		}
		_, _ = run(5*time.Second, "gnome-extensions", "enable", GnomeExtensionUUID)
	}
	_ = os.MkdirAll(filepath.Dir(marker), 0o755)
	if f, err := os.Create(marker); err == nil {
		f.Close()
	}
}
