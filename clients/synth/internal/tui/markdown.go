package tui

import (
	"os"
	"regexp"
	"strings"

	"github.com/charmbracelet/glamour"
	glamansi "github.com/charmbracelet/glamour/ansi"
	"github.com/charmbracelet/glamour/styles"
	"github.com/charmbracelet/lipgloss"
	"github.com/charmbracelet/x/ansi"
	"github.com/muesli/termenv"

	"synth.local/client/internal/termtext"
)

func markdownProfile() termenv.Profile {
	if _, off := os.LookupEnv("NO_COLOR"); off {
		return termenv.Ascii
	}
	return lipgloss.ColorProfile()
}

// Glamour parses GitHub-flavored Markdown. The reader supplies the outer margin
// and title; the description uses its own headings, lists, tables and code blocks.
func renderMarkdown(body string, width int, profile termenv.Profile) (string, error) {
	style := styles.DarkStyleConfig
	if profile != termenv.Ascii && !lipgloss.HasDarkBackground() {
		style = styles.LightStyleConfig
	}
	style.Document = glamansi.StyleBlock{}
	for _, h := range []*glamansi.StyleBlock{&style.H1, &style.H2, &style.H3, &style.H4, &style.H5, &style.H6} {
		h.Prefix, h.Suffix = "", ""
	}
	// Use one code color rather than language-specific lexers on the UI loop.
	style.CodeBlock.Chroma, style.CodeBlock.Theme = nil, ""
	style.CodeBlock.Color = style.Code.Color
	r, err := glamour.NewTermRenderer(glamour.WithStyles(style), glamour.WithColorProfile(profile), glamour.WithWordWrap(width))
	if err != nil {
		return "", err
	}
	text, err := r.Render(body)
	if err != nil {
		return "", err
	}
	text = safeMarkdownOutput(text, profile != termenv.Ascii)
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
