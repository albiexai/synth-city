package tui

import (
	"os"
	"regexp"
	"strings"

	"charm.land/glamour/v2"
	glamansi "charm.land/glamour/v2/ansi"
	"charm.land/glamour/v2/styles"
	"github.com/charmbracelet/x/ansi"

	"synth.local/client/internal/termtext"
)

// noColor is whether the user asked for no colour. NO_COLOR counts when it is set, even empty.
func noColor() bool {
	_, off := os.LookupEnv("NO_COLOR")
	return off
}

// Glamour parses GitHub-flavored Markdown. The reader supplies the outer margin
// and title; the description uses its own headings, lists, tables and code blocks.
// With colour false the output carries no SGR at all; dark picks the light or dark palette.
func renderMarkdown(body string, width int, colour, dark bool) (string, error) {
	style := styles.DarkStyleConfig
	if colour && !dark {
		style = styles.LightStyleConfig
	}
	style.Document = glamansi.StyleBlock{}
	for _, h := range []*glamansi.StyleBlock{&style.H1, &style.H2, &style.H3, &style.H4, &style.H5, &style.H6} {
		h.Prefix, h.Suffix = "", ""
	}
	// Use one code color rather than language-specific lexers on the UI loop.
	style.CodeBlock.Chroma, style.CodeBlock.Theme = nil, ""
	style.CodeBlock.Color = style.Code.Color
	r, err := glamour.NewTermRenderer(glamour.WithStyles(style), glamour.WithWordWrap(width))
	if err != nil {
		return "", err
	}
	text, err := r.Render(body)
	if err != nil {
		return "", err
	}
	text = safeMarkdownOutput(text, colour)
	return strings.Trim(text, "\n"), nil
}

var sgr = regexp.MustCompile(`\x1b\[[0-9;:]*m`)

// Markdown entities and embedded HTML are decoded after the GitHub transport
// sanitizes the source. Keep only printable output, line breaks and SGR styles;
// never let rendered links, HTML or issue text send commands to the terminal.
func safeMarkdownOutput(s string, color bool) string {
	if !color {
		return termtext.Markdown(ansi.Strip(s))
	}
	var b strings.Builder
	b.Grow(len(s))
	for {
		loc := sgr.FindStringIndex(s)
		if loc == nil {
			b.WriteString(termtext.Markdown(s))
			break
		}
		b.WriteString(termtext.Markdown(s[:loc[0]]))
		b.WriteString(s[loc[0]:loc[1]])
		s = s[loc[1]:]
	}
	return b.String()
}
