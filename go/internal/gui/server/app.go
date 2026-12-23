package server

import (
	"encoding/json"
	"fmt"
	"log/slog"
	"net/http"
	"sync"

	"github.com/loteran/arctis-sound-manager/go/internal/assets"
	"github.com/loteran/arctis-sound-manager/go/internal/general"
	"github.com/loteran/arctis-sound-manager/go/internal/hrir"
	"github.com/loteran/arctis-sound-manager/go/internal/version"
)

// StaticDirs are served beside the embedded front end: the Python package's
// GUI images (the same SVGs and PNGs).
func (s *Server) StaticDirs(mux *http.ServeMux) {
	mux.Handle("/img/", http.StripPrefix("/img/", http.FileServer(http.Dir(assets.Dir("ASM_GUI_IMAGES", "gui/images")))))
}

var (
	genMu sync.Mutex
	gen   *general.Settings
)

// General is general_settings.yaml, read fresh (the daemon writes it too).
func General(log *slog.Logger) *general.Settings {
	genMu.Lock()
	defer genMu.Unlock()
	gen = general.Load(log, hrir.Valid)
	return gen
}

func init() {
	// app.info → {version, theme, start_page}.
	Handle("app.info", func(s *Server, _ json.RawMessage) (any, error) {
		g := General(s.Log)
		theme, _ := g.Get("theme").(string)
		start, _ := s.State.Load("start_page")
		return map[string]any{"version": version.Version, "theme": theme, "start_page": start}, nil
	})
	// app.pending_import → the arctis-asm:// link waiting to be imported, once
	// ("" when there is none).
	Handle("app.pending_import", func(s *Server, _ json.RawMessage) (any, error) {
		u, _ := s.State.LoadAndDelete("pending_import_url")
		link, _ := u.(string)
		return link, nil
	})
	// general.get → general_settings as a dict (GeneralSettings.read_from_file).
	Handle("general.get", func(s *Server, _ json.RawMessage) (any, error) {
		return General(s.Log).ToDict(), nil
	})
	// general.set {name, value} → write one field (GeneralSettings.write_to_file).
	Handle("general.set", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Name  string `json:"name"`
			Value any    `json:"value"`
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		v := a.Value
		if f, ok := v.(float64); ok && f == float64(int(f)) {
			v = int(f)
		}
		if err := General(s.Log).Set(a.Name, v); err != nil {
			return nil, fmt.Errorf("general.set %s: %w", a.Name, err)
		}
		s.Publish("settings", map[string]any{"name": a.Name, "value": a.Value})
		return true, nil
	})
}
