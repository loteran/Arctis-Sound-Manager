package clips

// clip_feedback.py — a shutter sound and a desktop notification on a save.

import (
	"log/slog"
	"path/filepath"
)

const (
	ShutterSoundID = "camera-shutter"
	ShutterStream  = "ASM clip shutter"
	FeedbackApp    = "Arctis Sound Manager"
	FeedbackIcon   = "arctis-manager"
)

var soundPaths = []string{
	"/usr/share/sounds/freedesktop/stereo/camera-shutter.oga",
	"/usr/share/sounds/freedesktop/stereo/complete.oga",
}

// SoundCommand is how to play the shutter, nil when nothing can.
//
// The file players come first: canberra plays it with the "event" role, and
// the desktop's "Notification sounds" mute or volume then silences the
// shutter too. Under a name of its own the stream also keeps clear of the
// volume, mute and routing saved for pw-play / paplay in general.
func SoundCommand() []string {
	for _, player := range []string{"pw-play", "paplay"} {
		bin := Which(player)
		if bin == "" {
			continue
		}
		for _, s := range soundPaths {
			if !exists(s) {
				continue
			}
			if player == "pw-play" {
				return []string{bin, "-P", `{ application.name = "` + ShutterStream + `" node.name = "asm-clip-shutter" }`, s}
			}
			return []string{bin, "--client-name=" + ShutterStream, s}
		}
	}
	if c := Which("canberra-gtk-play"); c != "" {
		return []string{c, "-i", ShutterSoundID}
	}
	return nil
}

// NotifyCommand is the notification to post, nil when the desktop cannot.
func NotifyCommand(summary, body string) []string {
	n := Which("notify-send")
	if n == "" {
		return nil
	}
	cmd := []string{n, "--app-name", FeedbackApp, "--icon", FeedbackIcon,
		"--hint", "string:x-canonical-private-synchronous:asm-clip", summary}
	if body != "" {
		cmd = append(cmd, body)
	}
	return cmd
}

// ClipSaved announces that path was written (clip_feedback.clip_saved).
func ClipSaved(path string, sound, notify bool) {
	if sound {
		spawnQuiet(SoundCommand())
	}
	if notify {
		spawnQuiet(NotifyCommand("Clip saved", filepath.Base(path)+" — open Clips to trim and share it."))
	}
}

func spawnQuiet(cmd []string) {
	if len(cmd) == 0 {
		return
	}
	if err := Spawn(true, cmd...); err != nil {
		slog.Debug("could not run", "cmd", cmd[0], "err", err)
	}
}
