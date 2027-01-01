package streamguard

import (
	"context"
	"fmt"
	"io"
	"log/slog"
	"os"
	"strconv"
	"strings"
	"sync"
)

// Logging as log_setup.configure_logging(default=INFO,
// fmt="[%(levelname)s] %(message)s") sets it up for the two user services:
// one line per record on stderr, level from $ARCTIS_LOG_LEVEL. Shared with
// the video router, which uses the same format.

// Level is a Python logging level number.
type Level int

const (
	DEBUG    Level = 10
	INFO     Level = 20
	WARNING  Level = 30
	ERROR    Level = 40
	CRITICAL Level = 50
)

// Name is logging.getLevelName(l).
func (l Level) Name() string {
	switch l {
	case DEBUG:
		return "DEBUG"
	case INFO:
		return "INFO"
	case WARNING:
		return "WARNING"
	case ERROR:
		return "ERROR"
	case CRITICAL:
		return "CRITICAL"
	case 0:
		return "NOTSET"
	}
	return "Level " + strconv.Itoa(int(l))
}

var levelAliases = map[string]Level{
	"critical": CRITICAL, "crit": CRITICAL, "error": ERROR, "warning": WARNING,
	"warn": WARNING, "info": INFO, "debug": DEBUG, "trace": DEBUG,
}

// ResolveLevel is log_setup.resolve_level over the value of ARCTIS_LOG_LEVEL.
func ResolveLevel(env string, def Level) Level {
	raw := strings.ToLower(strings.TrimSpace(env))
	if raw == "" {
		return def
	}
	if l, ok := levelAliases[raw]; ok {
		return l
	}
	if n, err := strconv.Atoi(raw); err == nil && !strings.ContainsAny(raw, "+-") {
		return Level(n)
	}
	return def
}

// Record is one emitted log record.
type Record struct {
	Level Level
	Msg   string
}

// Logger writes "[LEVEL] message" lines. The zero value logs INFO and up to
// stderr.
type Logger struct {
	Min  Level
	Out  io.Writer
	Hook func(Record) // called for every enabled record (tests)
	mu   sync.Mutex
}

// NewLogger is configure_logging(default=def) with the Python services'
// "[%(levelname)s] %(message)s" format.
func NewLogger(def Level) *Logger {
	return &Logger{Min: ResolveLevel(os.Getenv("ARCTIS_LOG_LEVEL"), def), Out: os.Stderr}
}

// Logf emits one record; format and args follow fmt (callers pass
// Python-formatted values, see PyBool / PyStr).
func (l *Logger) Logf(level Level, format string, args ...any) {
	if l == nil || level < l.Min {
		return
	}
	msg := format
	if len(args) > 0 {
		msg = fmt.Sprintf(format, args...)
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.Hook != nil {
		l.Hook(Record{level, msg})
	}
	out := l.Out
	if out == nil {
		out = os.Stderr
	}
	fmt.Fprintf(out, "[%s] %s\n", level.Name(), msg)
}

func (l *Logger) Debugf(f string, a ...any)   { l.Logf(DEBUG, f, a...) }
func (l *Logger) Infof(f string, a ...any)    { l.Logf(INFO, f, a...) }
func (l *Logger) Warningf(f string, a ...any) { l.Logf(WARNING, f, a...) }
func (l *Logger) Errorf(f string, a ...any)   { l.Logf(ERROR, f, a...) }

// PyBool is str(bool).
func PyBool(b bool) string {
	if b {
		return "True"
	}
	return "False"
}

// Slog adapts l for code that logs through log/slog (the pw package):
// "[LEVEL] message key=value ...".
func (l *Logger) Slog() *slog.Logger { return slog.New(slogHandler{l, ""}) }

type slogHandler struct {
	l     *Logger
	attrs string
}

func (h slogHandler) Enabled(_ context.Context, lv slog.Level) bool {
	return h.l != nil && fromSlog(lv) >= h.l.Min
}

func (h slogHandler) Handle(_ context.Context, r slog.Record) error {
	msg := r.Message + h.attrs
	r.Attrs(func(a slog.Attr) bool {
		msg += " " + a.String()
		return true
	})
	h.l.Logf(fromSlog(r.Level), "%s", msg)
	return nil
}

func (h slogHandler) WithAttrs(as []slog.Attr) slog.Handler {
	for _, a := range as {
		h.attrs += " " + a.String()
	}
	return h
}

func (h slogHandler) WithGroup(string) slog.Handler { return h }

func fromSlog(lv slog.Level) Level {
	switch {
	case lv >= slog.LevelError:
		return ERROR
	case lv >= slog.LevelWarn:
		return WARNING
	case lv >= slog.LevelInfo:
		return INFO
	}
	return DEBUG
}
