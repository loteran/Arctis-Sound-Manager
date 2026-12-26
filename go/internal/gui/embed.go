// Package gui holds the embedded front end of asm-gui.
package gui

import "embed"

// Web is the front end (web/): index.html, app.js, style.css, pages/*.js.
//
//go:embed web
var Web embed.FS
