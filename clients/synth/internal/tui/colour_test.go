package tui

import (
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
	"time"

	"charm.land/lipgloss/v2"
	"github.com/charmbracelet/x/ansi"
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
	// In the narrow fallback no line is wider than the width, at any width.
	withColour(t, true)
	for width := 1; width < 30; width++ {
		for _, line := range fieldIn(ink(true), wideLabelWidth, "Started", "2026-12-01 09:30 UTC", quiet, width) {
			if got := lipgloss.Width(line); got > width {
				t.Fatalf("width %d: a %d-cell line %q", width, got, line)
			}
		}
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

// The five screens and the picker that the colour goldens cover. Each fixture
// returns exactly the input of its plain golden.
type colourScreen struct {
	name   string
	screen screen
}

func colourScreens(t *testing.T) []colourScreen {
	t.Helper()
	return []colourScreen{
		{"teams_one_team", teamsOneTeamScreen()},
		{"supervisor_own_running", supervisorOwnRunningScreen(t)},
		{"overview_current", overviewCurrentScreen(t)},
		{"campaigns_running", campaignsRunningScreen()},
		{"work_detail_with_pr", workDetailWithPRScreen()},
		{"quit_modal", screen{Width: 80, Height: 12, QuitAsk: true}},
	}
}

func TestFixturesMatchTheirPlainGoldens(t *testing.T) {
	for _, c := range colourScreens(t) {
		assertGolden(t, c.name, render(c.screen))
	}
	assertGolden(t, "factories_view", factoriesViewPicker().view())
}

func TestColourGoldens(t *testing.T) {
	screens := colourScreens(t)
	for _, dark := range []bool{true, false} {
		suffix := map[bool]string{true: "dark", false: "light"}[dark]
		t.Run(suffix, func(t *testing.T) {
			withColour(t, dark)
			for _, c := range screens {
				assertColourGolden(t, c.name+"_"+suffix, render(c.screen))
			}
			assertColourGolden(t, "factories_view_"+suffix, factoriesViewPicker().view())
		})
	}
}

func TestTeamsWarningsUseActionTone(t *testing.T) {
	one := teamsOneTeamScreen()
	withColour(t, true)
	out := render(one)
	for _, warn := range []string{"Late", "Supervisor check-in overdue", "Work owner stalled", "Backlog observation is stale"} {
		if !strings.Contains(runFor(t, out, warn).sgr, fgOf(stateStyle(meaningAction))) {
			t.Fatalf("%q is not in the action tone", warn)
		}
	}
	// A healthy, quiet line is not in the action tone.
	if strings.Contains(runFor(t, out, "Terminal and Android clients").sgr, fgOf(stateStyle(meaningAction))) {
		t.Fatal("a plain description is in the action tone")
	}
}

func TestSupervisorNotBoundIsAction(t *testing.T) {
	m, _ := consoleModel(t) // a team with no bound Supervisor
	s := m.screen(epoch)
	withColour(t, true)
	got := runFor(t, render(s), "not bound")
	if !strings.Contains(got.sgr, fgOf(stateStyle(meaningAction))) || strings.Contains(got.sgr, fgOf(sectionStyle)) {
		t.Fatalf("not bound: %q", got.sgr)
	}
}

func TestFactoriesFooterUsesKeyStyle(t *testing.T) {
	p := factoriesViewPicker()
	withColour(t, true)
	out := p.view()
	for _, h := range []struct{ key, desc string }{{"a", "add"}, {"Enter", "open"}, {"q", "quit (asks)"}} {
		if !strings.Contains(runFor(t, out, h.key).sgr, fgOf(keyStyle)) {
			t.Fatalf("key %q is not in the key style", h.key)
		}
		if !strings.Contains(runFor(t, out, h.desc).sgr, fgOf(descStyle)) {
			t.Fatalf("description %q is not quiet", h.desc)
		}
	}
}

// fillOf is the style of the first run made only of bar fill.
func fillOf(t *testing.T, out string) string {
	t.Helper()
	for _, r := range runs(out) {
		if text := strings.TrimSpace(r.text); text != "" && strings.Trim(text, "█") == "" {
			return r.sgr
		}
	}
	t.Fatalf("no progress bar fill in %q", out)
	return ""
}

func TestOneProgressBarStyle(t *testing.T) {
	overview, campaigns := overviewCurrentScreen(t), campaignsRunningScreen()
	withColour(t, true)
	for name, s := range map[string]screen{"overview": overview, "campaigns": campaigns} {
		if got := fillOf(t, render(s)); !strings.Contains(got, fgOf(ready)) {
			t.Errorf("the %s bar fill is not in the ready tone: %q", name, got)
		}
	}
}

func TestHeadingLevelsDiffer(t *testing.T) {
	withColour(t, true)
	title, section, item := titleStyle.Render("x"), sectionStyle.Render("x"), itemStyle.Render("x")
	if title == section || section == item || title == item {
		t.Fatalf("two heading levels render the same: %q %q %q", title, section, item)
	}
}

// Bubble Tea cuts a line at the screen edge, but the render keeps its own limit.
// Every line of the emphasis screens is within the width, at widths 1 to 60.
func TestEmphasisLinesStayWithinTheScreen(t *testing.T) {
	screens := colourScreens(t)
	for _, dark := range []bool{true, false} {
		withColour(t, dark)
		for _, c := range screens {
			for width := 1; width <= 60; width++ {
				s := c.screen
				s.Width = width
				for _, line := range strings.Split(render(s), "\n") {
					if got := lipgloss.Width(line); got > width {
						t.Errorf("%s at %d columns (dark %v): a %d-cell line %q", c.name, width, dark, got, line)
					}
				}
			}
		}
	}
}

func TestStaleAttentionIsAction(t *testing.T) {
	const stale = "Reasons unknown · observation is stale."
	one := teamsOneTeamScreen()
	one.teams.details[3].summary.Attention.ValidUntil = one.Now.Add(-time.Minute) // the observation has expired
	withColour(t, true)
	out := render(one)
	if !strings.Contains(ansi.Strip(out), stale) {
		t.Fatalf("the stale line is missing or its words changed:\n%s", ansi.Strip(out))
	}
	if !strings.Contains(runFor(t, out, stale).sgr, fgOf(stateStyle(meaningAction))) {
		t.Fatal("the stale line is not in the action tone")
	}
}
