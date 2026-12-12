package sysdeps

import (
	"bytes"
	"os"
	"path/filepath"
)

// DeepFilterNet LADSPA (opt-in second noise-cancel engine): not packaged by
// distros, so ASM uses whatever is installed and only downloads a pinned
// build into ~/.ladspa when nothing is present.

// DeepFilterVersion is _DEEPFILTER_VERSION (the pinned fallback build).
const DeepFilterVersion = "0.5.6"

// deepFilterArchAsset is _DEEPFILTER_ARCH_ASSET.
var deepFilterArchAsset = map[string]string{
	"x86_64":  "x86_64-unknown-linux-gnu",
	"aarch64": "aarch64-unknown-linux-gnu",
	"armv7l":  "armv7-unknown-linux-gnueabihf",
	"armv8l":  "armv7-unknown-linux-gnueabihf",
}

// isMuslLibc is _is_musl_libc.
func (s *System) isMuslLibc() bool {
	s.fill()
	for _, pat := range []string{"/lib/ld-musl-*", "/usr/lib/ld-musl-*"} {
		if m, err := s.Glob(pat); err == nil && len(m) > 0 {
			return true
		}
	}
	return false
}

// DeepFilterAsset is _deepfilter_asset(): (url, filename) of the pinned
// build for this CPU, ok=false when there is no compatible asset.
func (s *System) DeepFilterAsset() (url, name string, ok bool) {
	s.fill()
	arch := deepFilterArchAsset[s.Machine]
	if arch == "" || s.isMuslLibc() {
		return "", "", false
	}
	name = "libdeep_filter_ladspa-" + DeepFilterVersion + "-" + arch + ".so"
	url = "https://github.com/Rikorose/DeepFilterNet/releases/download/v" + DeepFilterVersion + "/" + name
	return url, name, true
}

// EnsureDeepFilterPlugin is ensure_deepfilter_plugin(force_download): a
// usable DeepFilterNet LADSPA path ("" = None), downloading the pinned
// build into ~/.ladspa when none is installed.
func (s *System) EnsureDeepFilterPlugin(forceDownload bool) string {
	existing := s.FindBestDeepFilter()
	if existing != "" && !forceDownload {
		return existing
	}
	url, name, ok := s.DeepFilterAsset()
	if !ok {
		s.Log.Warn("DeepFilterNet: no prebuilt LADSPA for arch — install it manually (cargo build -p deep-filter-ladspa)", "arch", s.Machine)
		return existing
	}
	destDir := filepath.Join(s.Home, ".ladspa")
	dest := filepath.Join(destDir, name)
	if st, err := s.Stat(dest); err == nil && !forceDownload {
		if st.Size() > 100_000 {
			return dest
		}
	}
	s.Log.Info("DeepFilterNet: downloading pinned LADSPA plugin", "url", url)
	data, err := s.Download(url)
	if err != nil {
		s.Log.Warn("DeepFilterNet download failed", "url", url, "err", err)
		return existing
	}
	if len(data) < 100_000 || !bytes.HasPrefix(data, []byte("\x7fELF")) {
		s.Log.Warn("DeepFilterNet download is not a valid ELF .so — discarding", "url", url, "bytes", len(data))
		return existing
	}
	tmp := dest + ".tmp"
	if err := func() error {
		if err := os.MkdirAll(destDir, 0o777); err != nil {
			return err
		}
		if err := os.WriteFile(tmp, data, 0o644); err != nil {
			return err
		}
		if err := os.Chmod(tmp, 0o644); err != nil {
			return err
		}
		return os.Rename(tmp, dest)
	}(); err != nil {
		s.Log.Warn("DeepFilterNet: could not save plugin", "dest", dest, "err", err)
		return existing
	}
	s.Log.Info("DeepFilterNet: installed LADSPA plugin", "bytes", len(data), "dest", dest)
	return dest
}
