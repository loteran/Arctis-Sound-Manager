package streamguard

import "testing"

const clientAdded = "added:\n\tid: 595\n\tpermissions: rwxm-\n\ttype: PipeWire:Interface:Client (version 3)\n \tproperties:\n \t\tapplication.name = \"pw-dump\"\n"
const clientChanged = "changed:\n\tid: 595\n\tpermissions: rwxm-\n\ttype: PipeWire:Interface:Client (version 3)\n"
const clientRemoved = "removed:\n\tid: 595\n"
const linkAdded = "added:\n\tid: 700\n\tpermissions: rwxm-\n\ttype: PipeWire:Interface:Link (version 3)\n"

func feedAll(n *clientNoise, s string, step int) bool {
	real := false
	for i := 0; i < len(s); i += step {
		j := min(i+step, len(s))
		if n.Feed([]byte(s[i:j])) {
			real = true
		}
	}
	return real
}

func TestClientNoise(t *testing.T) {
	noise := clientAdded + clientChanged + clientRemoved + clientAdded + clientRemoved
	for _, step := range []int{1, 3, 7, 40, 4096} {
		n := newClientNoise()
		if feedAll(n, noise, step) {
			t.Fatalf("step %d: client churn reported as real", step)
		}
		if !feedAll(n, linkAdded, step) {
			t.Fatalf("step %d: link missed", step)
		}
		if !feedAll(n, "removed:\n\tid: 700\n", step) {
			t.Fatalf("step %d: link removal missed", step)
		}
		if !feedAll(n, clientRemoved, step) {
			t.Fatalf("step %d: unknown client removal should be real", step)
		}
	}
	if !newClientNoise().Feed([]byte("\tid: 1\n" + clientAdded)) {
		t.Fatal("leading fragment is real")
	}
}
