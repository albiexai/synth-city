package tui

import (
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"

	"charm.land/lipgloss/v2"
)

// withColour turns colour on for a test, on a dark or a light terminal. TestMain
// sets NO_COLOR for the other tests; this restores it and the dark styles after.
func withColour(t *testing.T, dark bool) {
	t.Helper()
	old, had := os.LookupEnv("NO_COLOR")
	os.Unsetenv("NO_COLOR")
	t.Cleanup(func() {
		if had {
			os.Setenv("NO_COLOR", old)
		}
		setBackground(true)
	})
	setBackground(dark)
}

// A run is some text and the SGR sequences that style it.
type run struct{ sgr, text string }

var sgrSeq = regexp.MustCompile(`\x1b\[[0-9;:]*m`)

// runs splits an ANSI string into its styled runs. A reset ends the styles.
func runs(s string) []run {
	var out []run
	cur := ""
	for {
		loc := sgrSeq.FindStringIndex(s)
		if loc == nil {
			break
		}
		if loc[0] > 0 {
			out = append(out, run{cur, s[:loc[0]]})
		}
		if seq := s[loc[0]:loc[1]]; seq == "\x1b[m" || seq == "\x1b[0m" {
			cur = ""
		} else {
			cur += seq
		}
		s = s[loc[1]:]
	}
	if s != "" {
		out = append(out, run{cur, s})
	}
	return out
}

// runFor is the run whose text is exactly text, after trimming spaces. A
// substring of a longer run never matches, so a test cannot pass by accident.
func runFor(t *testing.T, s, text string) run {
	t.Helper()
	for _, r := range runs(s) {
		if strings.TrimSpace(r.text) == text {
			return r
		}
	}
	t.Fatalf("no run with the text %q in %q", text, s)
	return run{}
}

var fgParam = regexp.MustCompile(`38;[0-9;:]+`)

// fgOf is the foreground SGR parameter of a style, such as 38;2;98;226;214.
func fgOf(st lipgloss.Style) string {
	return fgParam.FindString(st.Render("x"))
}

// assertColourGolden compares a colour render with testdata/<name>.colour.golden.
func assertColourGolden(t *testing.T, name, got string) {
	t.Helper()
	path := filepath.Join("testdata", name+".colour.golden")
	if *update {
		if err := os.WriteFile(path, []byte(got), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	want, err := os.ReadFile(path)
	if err != nil || string(want) != got {
		t.Fatalf("%s differs from the render (run go test -update):\n%q", path, got)
	}
}

func TestFooterKeyUsesAccentAndDescriptionQuiet(t *testing.T) {
	withColour(t, true)
	out := commandBar(ink(true), "d hide  i issue  Esc back", 60)
	for _, h := range []struct{ key, desc string }{{"d", "hide"}, {"i", "issue"}, {"Esc", "back"}} {
		if got := runFor(t, out, h.key); !strings.Contains(got.sgr, fgOf(keyStyle)) {
			t.Fatalf("key %q is not in the key style: %q", h.key, got.sgr)
		}
		if got := runFor(t, out, h.desc); !strings.Contains(got.sgr, fgOf(descStyle)) {
			t.Fatalf("description %q is not quiet: %q", h.desc, got.sgr)
		}
	}
	if fgOf(keyStyle) == fgOf(descStyle) {
		t.Fatal("a key and its description share one colour")
	}
}

func TestStateStyleMapping(t *testing.T) {
	withColour(t, true)
	for _, tc := range []struct {
		meaning meaning
		want    lipgloss.Style
		name    string
	}{
		{meaningAction, alert, "action"}, {meaningFailed, danger, "failed"}, {meaningHealthy, ready, "healthy"},
		{meaningRunning, accent, "running"}, {meaningReview, review, "review"},
	} {
		if got, want := fgOf(stateStyle(tc.meaning)), fgOf(tc.want); got == "" || got != want {
			t.Errorf("%s: %q, want %q", tc.name, got, want)
		}
	}
}

func TestFieldAlignsAndWraps(t *testing.T) {
	short := field(ink(false), "Role", "builder", quiet, 40)
	if len(short) != 1 || short[0] != "Role        builder" {
		t.Fatalf("a short field: %q", short)
	}
	value := strings.Repeat("abcdefghi ", 6)[:59]
	long := field(ink(false), "Role", value, quiet, 40)
	if len(long) < 2 || !strings.HasPrefix(long[0], "Role        ") || !strings.HasPrefix(long[1], strings.Repeat(" ", 12)) {
		t.Fatalf("a long value did not wrap with a hanging indent: %q", long)
	}
	for _, line := range long {
		if len([]rune(line)) > 40 {
			t.Errorf("line over the width: %q", line)
		}
	}
	// A narrow screen keeps label and value on one line.
	narrow := field(ink(false), "Role", "builder", quiet, 20)
	if len(narrow) != 1 || narrow[0] != "Role builder" {
		t.Fatalf("a narrow field: %q", narrow)
	}
	// A field with no value shows nothing.
	if got := field(ink(false), "Role", "", quiet, 40); len(got) != 0 {
		t.Fatalf("an empty field: %q", got)
	}
	// The label is quiet and the value has the tone it was given.
	withColour(t, true)
	out := strings.Join(field(ink(true), "Role", "builder", alert, 40), "")
	if !strings.Contains(runFor(t, out, "Role").sgr, fgOf(labelStyle)) || !strings.Contains(runFor(t, out, "builder").sgr, fgOf(alert)) {
		t.Fatalf("label or value tone: %q", out)
	}
}

func TestBarUsesReadyFillAndQuietRest(t *testing.T) {
	withColour(t, true)
	out := bar(ink(true), 1, 4, 8)
	rs := runs(out)
	if len(rs) != 2 || !strings.Contains(rs[0].sgr, fgOf(ready)) || !strings.Contains(rs[1].sgr, fgOf(quiet)) {
		t.Fatalf("bar runs: %q", rs)
	}
	if plainBar := bar(ink(false), 1, 4, 8); plainBar != "██░░░░░░" {
		t.Fatalf("plain bar: %q", plainBar)
	}
}
