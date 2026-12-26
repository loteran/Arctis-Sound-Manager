package streamguard

import (
	"bytes"
	"strconv"
)

// clientNoise recognises pw-mon output that is only about PipeWire client
// objects. Every pw-dump / pw-link / pactl run (the guard's own included)
// connects as a client, so while a share was active the guard re-armed
// itself: pw-dump → client added/changed/removed → dirty → pw-dump, about ten
// times a second. Clients carry no nodes, ports or links, so they can never
// change what the guard acts on.
//
// pw-mon's stdout is a pipe, so it arrives block-buffered and split at
// arbitrary bytes: Feed keeps the incomplete line and the event in progress
// across chunks.
type clientNoise struct {
	ids     map[int64]bool // live client object ids
	partial []byte         // incomplete trailing line
	started bool           // a header has been seen
	// event in progress
	header  string // "added:", "changed:", "removed:" or ""
	id      int64
	hasID   bool
	decided bool
}

func newClientNoise() *clientNoise { return &clientNoise{ids: map[int64]bool{}} }

const clientType = "\ttype: PipeWire:Interface:Client"

// Feed consumes a pw-mon chunk and reports whether it carried any event
// other than client objects coming, changing or going.
func (c *clientNoise) Feed(chunk []byte) (real bool) {
	data := append(c.partial, chunk...)
	last := bytes.LastIndexByte(data, '\n')
	if last < 0 {
		c.partial = data
		return false
	}
	c.partial = append([]byte(nil), data[last+1:]...)
	for _, line := range bytes.Split(data[:last], []byte("\n")) {
		switch string(line) {
		case "added:", "changed:", "removed:":
			if c.started && !c.decided {
				real = true // ended before it could be classified
			}
			c.started = true
			c.header, c.hasID, c.decided = string(line), false, false
			continue
		}
		if !c.started {
			real = true // the tail of an event from before we attached
			continue
		}
		if c.decided {
			continue
		}
		if v, ok := bytes.CutPrefix(line, []byte("\tid: ")); ok && !c.hasID {
			if n, err := strconv.ParseInt(string(bytes.TrimSpace(v)), 10, 64); err == nil {
				c.id, c.hasID = n, true
			}
			if c.header == "removed:" {
				c.decided = true
				if c.hasID && c.ids[c.id] {
					delete(c.ids, c.id)
				} else {
					real = true
				}
			}
			continue
		}
		if bytes.HasPrefix(line, []byte("\ttype: ")) {
			c.decided = true
			if bytes.HasPrefix(line, []byte(clientType)) && c.hasID {
				c.ids[c.id] = true
			} else {
				real = true
			}
		}
	}
	return real
}
