package loopback

import (
	"strconv"
	"strings"
)

// ResolvePipeWireSocket is _resolve_pipewire_socket:
// ${XDG_RUNTIME_DIR:-/run/user/$uid}/${PIPEWIRE_REMOTE:-pipewire-0}, else the
// host default /run/user/$uid/pipewire-0 (Distrobox), else "" / false.
// Empty variables count as unset.
func ResolvePipeWireSocket(env Env) (string, bool) {
	uid := strconv.Itoa(env.Getuid())
	runtime, _ := env.LookupEnv("XDG_RUNTIME_DIR")
	if runtime == "" {
		runtime = "/run/user/" + uid
	}
	remote, _ := env.LookupEnv("PIPEWIRE_REMOTE")
	if remote == "" {
		remote = "pipewire-0"
	}
	candidate := runtime + "/" + remote
	if env.Exists(candidate) {
		return candidate, true
	}
	host := "/run/user/" + uid + "/pipewire-0"
	if candidate != host && env.Exists(host) {
		return host, true
	}
	return "", false
}

// CurrentSocketSignature is current_pipewire_socket_signature: the socket
// path, or "" when unknown.
func CurrentSocketSignature(env Env) string {
	s, _ := ResolvePipeWireSocket(env)
	return s
}

// LoopbackEnv is _pw_loopback_env: a copy of the environment (os.environ
// order) with XDG_RUNTIME_DIR / PIPEWIRE_REMOTE pinned to the resolved socket
// (overridden in place, appended when absent). nil = no socket, inherit.
func LoopbackEnv(env Env) []string {
	sock, ok := ResolvePipeWireSocket(env)
	if !ok {
		return nil
	}
	var keys []string
	vals := map[string]string{}
	for _, kv := range env.Environ() {
		k, v, _ := strings.Cut(kv, "=")
		if _, dup := vals[k]; !dup {
			keys = append(keys, k)
		}
		vals[k] = v
	}
	set := func(k, v string) {
		if _, in := vals[k]; !in {
			keys = append(keys, k)
		}
		vals[k] = v
	}
	set("XDG_RUNTIME_DIR", pyDirname(sock))
	set("PIPEWIRE_REMOTE", pyBasename(sock))
	out := make([]string, len(keys))
	for i, k := range keys {
		out[i] = k + "=" + vals[k]
	}
	return out
}
