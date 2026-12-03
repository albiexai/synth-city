// Package termtext makes untrusted display text safe for a terminal.
package termtext

import (
	"strings"
	"unicode"

	"github.com/charmbracelet/x/ansi"
)

// Translate UTF-8 encoded C1 string/sequence delimiters for the byte-oriented ANSI parser.
var c1 = strings.NewReplacer("\u0090", "\x1bP", "\u0098", "\x1bX", "\u009b", "\x1b[", "\u009c", "\x1b\\", "\u009d", "\x1b]", "\u009e", "\x1b^", "\u009f", "\x1b_")

func stripANSI(s string) string {
	if strings.IndexByte(s, 0xc2) >= 0 {
		s = c1.Replace(s)
	}
	if strings.IndexByte(s, '\x1b') >= 0 {
		s = ansi.Strip(s)
	}
	return s
}

func printable(r rune) rune {
	if r != '\u200c' && r != '\u200d' && !unicode.IsPrint(r) {
		return ' '
	}
	return r
}

// Line returns a single printable line, neutralizing controls including bidi overrides.
func Line(s string) string { return strings.Map(printable, stripANSI(s)) }

var layout = strings.NewReplacer("\r\n", "\n", "\t", "    ")

// Markdown retains line breaks, blank lines, and indentation without letting the
// input move the cursor or change terminal state.
func Markdown(s string) string {
	return strings.Map(func(r rune) rune {
		if r == '\n' {
			return r
		}
		return printable(r)
	}, layout.Replace(stripANSI(s)))
}
