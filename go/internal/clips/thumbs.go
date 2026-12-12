package clips

// clip_thumbs.py — poster frames for the clip library.

import (
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"log/slog"
	"os"
	"path/filepath"
	"strconv"
)

const (
	ThumbWidth   = 480
	TailOffsetS  = 5.0
	ThumbTimeout = 20.0
)

// ThumbCacheDir is $XDG_CACHE_HOME/arctis-sound-manager/clip-thumbs.
func ThumbCacheDir() string {
	root := os.Getenv("XDG_CACHE_HOME")
	if root == "" {
		root = filepath.Join(Home(), ".cache")
	}
	return filepath.Join(pathStr(root), "arctis-sound-manager", "clip-thumbs")
}

// ThumbCachePath is the cache file for clip's poster frame at width.
func ThumbCachePath(clip string, width int) string {
	var stamp int64
	if st, err := os.Stat(clip); err == nil {
		stamp = st.ModTime().UnixNano()
	}
	key := resolvePath(clip) + "|" + strconv.FormatInt(stamp, 10) + "|" + strconv.Itoa(width)
	sum := sha256.Sum256([]byte(key))
	return filepath.Join(ThumbCacheDir(), hex.EncodeToString(sum[:])[:32]+".jpg")
}

// ThumbCommand is the ffmpeg invocation writing clip's frame to dest.
func ThumbCommand(clip, dest string, width int, offsetS float64) []string {
	cmd := []string{ffmpegOr(), "-hide_banner", "-loglevel", "error", "-y"}
	if offsetS > 0 {
		cmd = append(cmd, "-sseof", "-"+pyFixed(offsetS, 3))
	}
	return append(cmd, "-i", clip, "-an", "-frames:v", "1",
		"-vf", fmt.Sprintf("scale=%d:-2,format=yuvj420p", width), "-q:v", "4", dest)
}

// Thumbnail is clip's poster frame, generated if the cache has none; "" when
// no frame could be made.
func Thumbnail(clip string, width int, timeoutS float64) string {
	if width == 0 {
		width = ThumbWidth
	}
	if timeoutS == 0 {
		timeoutS = ThumbTimeout
	}
	dest := ThumbCachePath(clip, width)
	if fileSize(dest) > 0 {
		return dest
	}
	if !exists(clip) {
		return ""
	}
	if Which("ffmpeg") == "" {
		slog.Debug("no ffmpeg — clip cards will use the placeholder")
		return ""
	}
	if err := os.MkdirAll(filepath.Dir(dest), 0o777); err != nil {
		slog.Debug("cannot create the thumbnail cache", "err", err)
		return ""
	}
	for _, off := range []float64{TailOffsetS, 0} {
		if extractFrame(clip, dest, width, off, timeoutS) {
			return dest
		}
	}
	slog.Debug("no frame could be extracted", "clip", filepath.Base(clip))
	return ""
}

func extractFrame(clip, dest string, width int, off, timeoutS float64) bool {
	r, err := Run(timeoutS, ThumbCommand(clip, dest, width, off)...)
	if err != nil {
		slog.Debug("thumbnail failed to run", "clip", filepath.Base(clip), "err", err)
		os.Remove(dest)
		return false
	}
	if r.Code != 0 || fileSize(dest) <= 0 {
		os.Remove(dest)
		return false
	}
	return true
}

// PruneThumbs deletes cached frames that belong to no clip in current.
func PruneThumbs(current []string, width int) int {
	if width == 0 {
		width = ThumbWidth
	}
	dir := ThumbCacheDir()
	if !exists(dir) {
		return 0
	}
	keep := map[string]bool{}
	for _, c := range current {
		keep[filepath.Base(ThumbCachePath(c, width))] = true
	}
	matches, _ := filepath.Glob(filepath.Join(dir, "*.jpg"))
	removed := 0
	for _, m := range matches {
		if !keep[filepath.Base(m)] {
			if os.Remove(m) == nil {
				removed++
			}
		}
	}
	return removed
}
