package cli

import (
	"strings"
	"unicode"
)

// textwrap.TextWrapper with argparse's settings (break_long_words,
// break_on_hyphens and drop_whitespace on; no tabs, no max_lines). Lengths
// are counted in code points, as Python's len() does.

func twIsWS(r rune) bool {
	switch r {
	case '\t', '\n', '\v', '\f', '\r', ' ':
		return true
	}
	return false
}

// twIsW is the str regex \w.
func twIsW(r rune) bool { return r == '_' || unicode.IsLetter(r) || unicode.IsNumber(r) }

// twIsLetter is [^\d\W].
func twIsLetter(r rune) bool { return twIsW(r) && !unicode.Is(unicode.Nd, r) }

// twIsWP is word_punct: [\w!"'&.,?].
func twIsWP(r rune) bool { return twIsW(r) || strings.ContainsRune(`!"'&.,?`, r) }

// dashRunThenW reports whether rs[k:] is -{2,} followed by \w.
func dashRunThenW(rs []rune, k int) bool {
	q := k
	for q < len(rs) && rs[q] == '-' {
		q++
	}
	return q-k >= 2 && q < len(rs) && twIsW(rs[q])
}

// twChunks is TextWrapper._split (wordsep_re).
func twChunks(text string) [][]rune {
	rs := []rune(text)
	n := len(rs)
	var out [][]rune
	p := 0
	for p < n {
		if twIsWS(rs[p]) {
			q := p
			for q < n && twIsWS(rs[q]) {
				q++
			}
			out = append(out, rs[p:q])
			p = q
			continue
		}
		if p > 0 && twIsWP(rs[p-1]) && dashRunThenW(rs, p) {
			q := p
			for q < n && rs[q] == '-' {
				q++
			}
			out = append(out, rs[p:q])
			p = q
			continue
		}
		end := -1
		for k := p + 1; k <= n; k++ {
			if twIsWS(rs[k-1]) {
				break
			}
			if k < n && rs[k] == '-' {
				lb := (k >= 2 && twIsLetter(rs[k-2]) && twIsLetter(rs[k-1])) ||
					(k >= 3 && twIsLetter(rs[k-3]) && rs[k-2] == '-' && twIsLetter(rs[k-1]))
				la := k+1 < n && twIsLetter(rs[k+1]) &&
					((k+2 < n && twIsLetter(rs[k+2])) || (k+3 < n && rs[k+2] == '-' && twIsLetter(rs[k+3])))
				if lb && la {
					end = k + 1
					break
				}
			}
			if k == n || twIsWS(rs[k]) {
				end = k
				break
			}
			if twIsWP(rs[k-1]) && rs[k] == '-' && dashRunThenW(rs, k) {
				end = k
				break
			}
		}
		if end < 0 { // cannot happen: end of word always matches
			end = n
		}
		out = append(out, rs[p:end])
		p = end
	}
	return out
}

func runesBlank(c []rune) bool {
	for _, r := range c {
		if !unicode.IsSpace(r) {
			return false
		}
	}
	return true
}

// twWrap is textwrap.wrap(text, width, initial_indent=, subsequent_indent=).
func twWrap(text string, width int, initial, subsequent string) []string {
	// replace_whitespace: every whitespace char becomes a space.
	text = strings.Map(func(r rune) rune {
		if twIsWS(r) {
			return ' '
		}
		return r
	}, text)
	var chunks [][]rune
	for _, c := range twChunks(text) {
		if len(c) > 0 {
			chunks = append(chunks, c)
		}
	}
	// reverse
	for i, j := 0, len(chunks)-1; i < j; i, j = i+1, j-1 {
		chunks[i], chunks[j] = chunks[j], chunks[i]
	}
	var lines []string
	for len(chunks) > 0 {
		var cur [][]rune
		curLen := 0
		indent := initial
		if len(lines) > 0 {
			indent = subsequent
		}
		w := width - len([]rune(indent))
		if runesBlank(chunks[len(chunks)-1]) && len(lines) > 0 {
			chunks = chunks[:len(chunks)-1]
		}
		for len(chunks) > 0 {
			l := len(chunks[len(chunks)-1])
			if curLen+l <= w {
				cur = append(cur, chunks[len(chunks)-1])
				chunks = chunks[:len(chunks)-1]
				curLen += l
			} else {
				break
			}
		}
		if len(chunks) > 0 && len(chunks[len(chunks)-1]) > w {
			// _handle_long_word
			spaceLeft := 1
			if w >= 1 {
				spaceLeft = w - curLen
			}
			if spaceLeft > 0 {
				chunk := chunks[len(chunks)-1]
				end := spaceLeft
				if len(chunk) > spaceLeft {
					hyphen := -1
					for i := spaceLeft - 1; i >= 0; i-- {
						if chunk[i] == '-' {
							hyphen = i
							break
						}
					}
					if hyphen > 0 {
						for _, c := range chunk[:hyphen] {
							if c != '-' {
								end = hyphen + 1
								break
							}
						}
					}
				}
				cur = append(cur, chunk[:end])
				chunks[len(chunks)-1] = chunk[end:]
			} else if len(cur) == 0 {
				cur = append(cur, chunks[len(chunks)-1])
				chunks = chunks[:len(chunks)-1]
			}
			curLen = 0
			for _, c := range cur {
				curLen += len(c)
			}
		}
		if len(cur) > 0 && runesBlank(cur[len(cur)-1]) {
			cur = cur[:len(cur)-1]
		}
		if len(cur) > 0 {
			var b strings.Builder
			b.WriteString(indent)
			for _, c := range cur {
				b.WriteString(string(c))
			}
			lines = append(lines, b.String())
		}
	}
	return lines
}
