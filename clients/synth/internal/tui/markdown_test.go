package tui

import (
	"strings"
	"testing"

	"github.com/charmbracelet/x/ansi"
)

func TestIssueMarkdownStylesAndPlainText(t *testing.T) {
	const source = "## Release plan\n\n**Ship** with `--verify` and [release notes](https://example.org/notes).\n\n- [x] Reviewed\n- [ ] Publish\n\n| Stage | Owner |\n| --- | --- |\n| Deploy | Ana |\n\n```text\n**literal**\n```"
	for _, colour := range []bool{false, true} {
		got, err := renderMarkdown(source, 64, colour, true)
		if err != nil {
			t.Fatal(err)
		}
		if strings.ContainsRune(got, '\x1b') != colour {
			t.Fatalf("unexpected styling with colour %v: %q", colour, got)
		}
		text := ansi.Strip(got)
		for _, want := range []string{"Release plan", "Ship", "--verify", "release notes", "https://example.org/notes", "[✓] Reviewed", "[ ] Publish", "Deploy", "Ana", "**literal**"} {
			if !strings.Contains(text, want) {
				t.Errorf("missing %q in %s", want, text)
			}
		}
		for _, raw := range []string{"## Release plan", "**Ship**", "`--verify`", "[release notes](", "| --- |", "```"} {
			if strings.Contains(text, raw) {
				t.Errorf("raw Markdown %q in %s", raw, text)
			}
		}
	}
}

func TestRenderedMarkdownAllowsOnlyTextAndStyling(t *testing.T) {
	const raw = "first\x1b[2J\x1b[1mBold\x1b[0m\x1b]2;not a terminal title\a\nlast\u202e"
	const plain = "firstBold\nlast "
	for _, color := range []bool{false, true} {
		got := safeMarkdownOutput(raw, color)
		want := plain
		if color {
			want = "first\x1b[1mBold\x1b[0m\nlast "
		}
		if got != want {
			t.Fatalf("got %q, want %q", got, want)
		}
	}
}

func TestMarkdownColourSwitch(t *testing.T) {
	off, err := renderMarkdown("**x**", 40, false, true)
	if err != nil || strings.ContainsRune(off, '\x1b') {
		t.Fatalf("colour off: %q %v", off, err)
	}
	dark, err := renderMarkdown("**x**", 40, true, true)
	if err != nil || !strings.ContainsRune(dark, '\x1b') {
		t.Fatalf("colour on: %q %v", dark, err)
	}
	// The light palette differs from the dark one.
	light, err := renderMarkdown("# x\n\n`code` and **bold**", 40, true, false)
	other, err2 := renderMarkdown("# x\n\n`code` and **bold**", 40, true, true)
	if err != nil || err2 != nil || light == other {
		t.Fatalf("the light palette equals the dark one: %q", light)
	}
}
