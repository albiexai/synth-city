package tui

import (
	"errors"
	"fmt"
	"slices"
	"strings"
	"testing"

	"github.com/charmbracelet/x/ansi"

	"synth.local/client/internal/factory"
	"synth.local/client/internal/githubissue"
)

// prBoard is a board of n items that each have a pull request (work #100+i has PR #200+i),
// with the PR pane open and focused, and no read started.
func prBoard(t *testing.T, n int) (*model, *fakeGitHub, *testClock) {
	t.Helper()
	m, gh, clk := plainBoard(t, n)
	m.key("D", epoch)
	m.key("tab", epoch)
	return m, gh, clk
}

// settlePR delivers the settle for the current selection and then the PR read it starts.
func settlePR(m *model) {
	if cmd := m.settled(settleMsg{m.ticket}); cmd != nil {
		m.receivePR(cmd().(pullResult))
	}
}

// pullFiles makes n files, each with a patch of its own.
func pullFiles(n int) githubissue.PullFiles {
	var out githubissue.PullFiles
	for i := range n {
		out.Files = append(out.Files, githubissue.PullFile{
			Path: fmt.Sprintf("src/file%02d.go", i), Status: "modified", Additions: i + 1, Deletions: i,
			HasPatch: true, Patch: fmt.Sprintf("@@ -1 +1 @@\n-old %d\n+new %d\n context %d", i, i, i),
		})
	}
	out.Total = n
	for _, f := range out.Files {
		out.TotalAdditions, out.TotalDeletions = out.TotalAdditions+f.Additions, out.TotalDeletions+f.Deletions
	}
	return out
}

func TestPRPaneWithoutPR(t *testing.T) {
	m, gh, _ := prBoard(t, 2)
	m.selected.work.PR = 0
	m.followIssue()
	settlePR(m)
	if v := m.view(); !strings.Contains(v, "No pull request yet") || len(gh.pulls) != 0 {
		t.Fatalf("an item without a pull request read GitHub (%v):\n%s", gh.pulls, v)
	}
}

func TestPRPaneFilesAndDiff(t *testing.T) {
	m, gh, _ := prBoard(t, 2)
	gh.pullData = pullFiles(3)
	settlePR(m)
	v := m.view()
	for _, want := range []string{"PR #201 · +6 −3 · 3 files", "src/file00.go", "+1 −0", "src/file02.go", "+3 −2", "-old 0", "+new 0", " context 0"} {
		if !strings.Contains(v, want) {
			t.Fatalf("the PR pane lacks %q:\n%s", want, v)
		}
	}
	m.key(".", epoch)
	if v := m.view(); !strings.Contains(v, "+new 1") || strings.Contains(v, "+new 0") || !strings.Contains(v, "> src/file01.go") {
		t.Fatalf(". did not select the next file:\n%s", v)
	}
	m.key(",", epoch)
	if v := m.view(); !strings.Contains(v, "+new 0") || !strings.Contains(v, "> src/file00.go") {
		t.Fatalf(", did not select the previous file:\n%s", v)
	}
}

func TestPRPaneNoPatch(t *testing.T) {
	m, gh, _ := prBoard(t, 2)
	gh.pullData = githubissue.PullFiles{Files: []githubissue.PullFile{{Path: "logo.png", Status: "added"}}, Total: 1}
	settlePR(m)
	if v := m.view(); !strings.Contains(v, "No diff for this file · o open on GitHub") {
		t.Fatalf("a file with no diff is not said to have none:\n%s", v)
	}
}

func TestPRPaneBlankPatch(t *testing.T) {
	m, gh, _ := prBoard(t, 2)
	// The reader sets HasPatch before it cleans the patch. A patch that is blank once cleaned is no diff.
	gh.pullData = githubissue.PullFiles{Files: []githubissue.PullFile{{Path: "a.go", Status: "modified", HasPatch: true, Patch: "\x1b[31m\x1b[0m \n  "}}, Total: 1}
	settlePR(m)
	if v := m.view(); !strings.Contains(v, "No diff for this file · o open on GitHub") {
		t.Fatalf("a blank patch leaves an empty area:\n%s", v)
	}
}

func TestPRPaneTooLarge(t *testing.T) {
	m, gh, _ := prBoard(t, 2)
	gh.pullErr = githubissue.ErrTooLarge
	settlePR(m)
	if v := m.view(); !strings.Contains(v, "Too large to show here · o open on GitHub") {
		t.Fatalf("a too large answer is not said so:\n%s", v)
	}
}

func TestPRPaneMoreThan100(t *testing.T) {
	m, gh, _ := prBoard(t, 2)
	gh.pullData = pullFiles(100)
	gh.pullData.More, gh.pullData.Total, gh.pullData.TotalAdditions, gh.pullData.TotalDeletions = true, 140, 5228, 317
	settlePR(m)
	if v := m.view(); !strings.Contains(v, "Showing 100 of 140 files · o open on GitHub") || !strings.Contains(v, "PR #201 · +5228 −317 · 140 files") {
		t.Fatalf("more files than the page holds are not said so:\n%s", v)
	}
}

func TestPRPaneManyFilesStillShowsDiff(t *testing.T) {
	v := &prPane{files: pullFiles(100)}
	v.files.More = true
	if list, more, diff := v.split(20); diff < 10 || list+more+diff != 20 {
		t.Fatalf("a 20-row pane splits into list %d, more %d, diff %d", list, more, diff)
	}
	for _, h := range []int{3, 4, 5, 8, 12, 20, 40} {
		list, more, diff := v.split(h)
		if list < 1 || list+more+diff != h {
			t.Errorf("a %d-row pane splits into list %d, more %d, diff %d", h, list, more, diff)
		}
	}
}

func TestDiffReadableWithoutColour(t *testing.T) {
	m, gh, _ := prBoard(t, 2)
	gh.pullData = pullFiles(1)
	settlePR(m)
	rows := prPaneBody(m.screen(epoch), ink(false), 60, 12)
	var added, removed bool
	for _, r := range rows {
		added = added || strings.HasPrefix(r, "+new")
		removed = removed || strings.HasPrefix(r, "-old")
	}
	if !added || !removed {
		t.Fatalf("added and removed lines lost their signs without colour: %q", rows)
	}
}

func TestDiffRenderTouchesOnlyVisibleLines(t *testing.T) {
	var patch strings.Builder
	for i := range 200000 {
		fmt.Fprintf(&patch, "+line %d\n", i)
	}
	m, gh, _ := prBoard(t, 2)
	gh.pullData = githubissue.PullFiles{Files: []githubissue.PullFile{{Path: "big.go", Status: "added", Additions: 200000, HasPatch: true, Patch: patch.String()}}, Total: 1}
	settlePR(m)
	calls, saved := 0, styleDiffLine
	styleDiffLine = func(p ink, l diffLine, w int) string { calls++; return saved(p, l, w) }
	defer func() { styleDiffLine = saved }()
	s := m.screen(epoch)
	prPaneBody(s, ink(true), 80, 14)
	if calls == 0 || calls > 14 {
		t.Fatalf("a render of 14 rows styled %d diff lines of 200,000", calls)
	}
}

func TestPRPaneLongPathsShortenFromLeft(t *testing.T) {
	if got := shortenLeft("src/internal/services/pane_hub.py", 22); got != "…/services/pane_hub.py" {
		t.Errorf("shortened to %q", got)
	}
	if got := shortenLeft("short.go", 22); got != "short.go" {
		t.Errorf("a path that fits changed: %q", got)
	}
	if got := shortenLeft("dir/averyveryverylongfilename.go", 10); len([]rune(got)) > 10 || !strings.HasSuffix(got, ".go") {
		t.Errorf("a name too long for the room: %q", got)
	}
	m, gh, _ := prBoard(t, 2)
	m.width = 40
	gh.pullData = githubissue.PullFiles{Files: []githubissue.PullFile{{Path: "src/internal/services/pane_hub.py", Status: "modified", Additions: 1, HasPatch: true, Patch: "+x"}}, Total: 1}
	settlePR(m)
	if v := m.view(); !strings.Contains(v, "…/services/pane_hub.py") && !strings.Contains(v, "…/pane_hub.py") {
		t.Errorf("a long path in a narrow pane is not shortened from the left:\n%s", v)
	}
}

func TestPRPaneHostileText(t *testing.T) {
	m, gh, _ := prBoard(t, 2)
	gh.pullData = githubissue.PullFiles{Files: []githubissue.PullFile{{
		Path: "dir/\x1b]52;c;aGk=\x07evil\x1b[2Jname\u202e.go", Status: "modified", Additions: 1, Deletions: 1, HasPatch: true,
		Patch: "@@ -1 +1 @@\n-old\x1b]0;title\x07\n+new\x1b[31m\u009d0;x\u009c\u202e",
	}}, Total: 1}
	settlePR(m)
	v := m.view()
	for _, bad := range []string{"\x1b", "\x07", "\u202e", "\u009d", "\u009c"} {
		if strings.Contains(v, bad) {
			t.Fatalf("the screen holds %q from untrusted text:\n%q", bad, v)
		}
	}
	if !strings.Contains(v, "-old") || !strings.Contains(v, "+new") {
		t.Fatalf("the diff lines lost their signs:\n%s", v)
	}
}

func TestDiffTonesIn256Colours(t *testing.T) {
	for _, dark := range []bool{true, false} {
		t.Run(map[bool]string{true: "dark", false: "light"}[dark], func(t *testing.T) {
			with256(t, dark)
			tones := map[string]ansi.IndexedColor{"added": as256(ready.GetForeground()), "removed": as256(danger.GetForeground()), "hunk": as256(review.GetForeground()), "attention": as256(alert.GetForeground())}
			for a := range tones {
				for b := range tones {
					if a < b && tones[a] == tones[b] {
						t.Errorf("%s and %s are both 256-colour %d", a, b, tones[a])
					}
				}
				if r, g, b := rgb(tones[a]); max(r, g, b)-min(r, g, b) < 50 {
					t.Errorf("%s is 256-colour %d, which is grey", a, tones[a])
				}
			}
		})
	}
}

// Each kind of diff line has its own tone: added is ready, removed is danger, a hunk header is review.
func TestDiffLinesUseTheirTones(t *testing.T) {
	withColour(t, true)
	for _, tc := range []struct {
		line diffLine
		want string
	}{
		{diffLine{'+', "+a"}, ink(true).apply(ready, "+a")},
		{diffLine{'-', "-a"}, ink(true).apply(danger, "-a")},
		{diffLine{'@', "@@ -1 +1 @@"}, ink(true).apply(review, "@@ -1 +1 @@")},
		{diffLine{' ', " a"}, " a"},
	} {
		if got := styleDiffLine(ink(true), tc.line, 20); got != tc.want {
			t.Errorf("%q is %q, want %q", tc.line.text, got, tc.want)
		}
	}
	if got := parsePatch("@@ -1 +1 @@\n-a\n+b\n c\n\\ No newline at end of file"); len(got) != 5 || got[0].kind != '@' || got[1].kind != '-' || got[2].kind != '+' || got[3].kind != ' ' || got[4].kind != ' ' {
		t.Errorf("parsePatch: %+v", got)
	}
}

func TestIssueErrorUsesFailedTone(t *testing.T) {
	withColour(t, true)
	got := toneRow(ink(true), issueLine{"Access unavailable", errorTone}, 40)
	if want := ink(true).apply(stateStyle(meaningFailed), "Access unavailable"); got != want || got == ink(true).apply(alert, "Access unavailable") {
		t.Errorf("a failed read is %q, want the failed tone %q", got, want)
	}
}

func TestDetailsPRAddressClipped(t *testing.T) {
	work := factory.Work{ID: 91, GitHubOwner: "team", GitHubRepo: "project", IssueNumber: 720, Title: "Build index", Category: "active", PR: 731}
	s := screen{Width: 40, Height: 20, Selected: work.ID, Items: []factory.Work{work}, Detail: &work}
	rows, _ := detailFacts(s, ink(false), 40, 20)
	var at = -1
	for i, r := range rows {
		if strings.HasPrefix(r, "PR ") {
			at = i
		}
	}
	if at < 0 || !strings.HasSuffix(rows[at], "…") || strings.Contains(strings.Join(rows[at+1:], "\n"), "pull/731") {
		t.Fatalf("the PR address wraps instead of being clipped: %q", rows)
	}
	wide, _ := detailFacts(screen{Width: 130, Height: 20, Selected: work.ID, Items: []factory.Work{work}, Detail: &work}, ink(false), 130, 20)
	if !strings.Contains(strings.Join(wide, "\n"), "https://github.com/team/project/pull/731") {
		t.Errorf("a PR address that fits was clipped: %q", wide)
	}
	if pullURL(work) != "https://github.com/team/project/pull/731" {
		t.Error("the full address changed")
	}
}

func TestPRPaneSettlesAndCaches(t *testing.T) {
	m, gh, clk := prBoard(t, 12)
	first := m.ticket
	for range 10 {
		m.key("shift+down", epoch)
	}
	if cmd := m.settled(settleMsg{first}); cmd != nil || len(gh.pulls) != 0 {
		t.Fatal("a settle for an item that the selection left started a read")
	}
	settlePR(m)
	if len(gh.pulls) != 1 || gh.pulls[0] != 211 {
		t.Fatalf("reads after holding ↓: %v, want only PR 211", gh.pulls)
	}
	m.key("shift+up", epoch)
	if v := m.view(); !strings.Contains(v, "Reading PR #210…") {
		t.Fatalf("a new item does not say it is reading:\n%s", v)
	}
	m.key("shift+down", epoch)
	if v := m.view(); !strings.Contains(v, "PR #211 · +2 −1 · 1 files") || len(gh.pulls) != 1 {
		t.Fatalf("a revisit did not show the cache at once (%v):\n%s", gh.pulls, v)
	}
	clk.t = clk.t.Add(ghTTL + 1)
	m.key("shift+up", epoch)
	m.key("shift+down", epoch)
	if v := m.view(); !strings.Contains(v, "refreshing") {
		t.Fatalf("an old cache entry is not shown as refreshing:\n%s", v)
	}
	gh.pullErr = githubissue.ErrRateLimited
	settlePR(m)
	n := len(gh.pulls)
	m.key("shift+up", epoch)
	m.key("shift+down", epoch)
	settlePR(m)
	if len(gh.pulls) != n || !strings.Contains(m.view(), "rate limit") {
		t.Fatalf("a rate-limited pane read again, or hides the message (%v)", gh.pulls)
	}
	gh.pullErr = nil
	cmd, _ := m.prPaneKey("r", epoch)
	m.receivePR(cmd().(pullResult))
	if len(gh.pulls) != n+1 || !strings.Contains(m.view(), "PR #211 ·") {
		t.Fatalf("r did not read again (%v):\n%s", gh.pulls, m.view())
	}
}

func TestPRPaneFooterKeysAllWork(t *testing.T) {
	long := pullFiles(3)
	long.Files[0].Patch = "@@ -1 +1 @@\n" + strings.Repeat("+line\n", 80)
	for _, tc := range []struct {
		name  string
		setup func(m *model, gh *fakeGitHub)
		offer []string    // keys the footer must offer
		deny  []string    // keys the footer must not offer
		press [][2]string // keys to press in order, and what each must do
	}{
		{"files", func(m *model, gh *fakeGitHub) { gh.pullData = long; settlePR(m) },
			[]string{"↑/↓ scroll", ". next file", "r reload", "o open files"}, []string{", previous file"},
			[][2]string{{"down", "scroll"}, {".", "file"}, {"r", "read"}, {"o", "open"}}},
		{"reading", func(m *model, gh *fakeGitHub) { m.settled(settleMsg{m.ticket}) },
			[]string{"o open files"}, []string{"r reload", "↑/↓ scroll", ". next file"}, [][2]string{{"o", "open"}}},
		{"last file", func(m *model, gh *fakeGitHub) { gh.pullData = long; settlePR(m); m.key(".", epoch); m.key(".", epoch) },
			[]string{", previous file", "↑/↓ scroll"}, []string{". next file"}, [][2]string{{",", "file"}}},
		{"failed", func(m *model, gh *fakeGitHub) { gh.pullErr = errors.New("GitHub request failed"); settlePR(m) },
			[]string{"r reload", "o open files"}, []string{"↑/↓ scroll", ". next file"}, [][2]string{{"r", "read"}, {"o", "open"}}},
		{"no pull request", func(m *model, gh *fakeGitHub) { m.selected.work.PR = 0; m.followIssue() },
			nil, []string{"r reload", "o open files", "↑/↓ scroll", ". next file"}, nil},
	} {
		t.Run(tc.name, func(t *testing.T) {
			m, gh, _ := prBoard(t, 2)
			m.width, m.height = 200, 40
			tc.setup(m, gh)
			v := m.view()
			for _, k := range tc.offer {
				if !strings.Contains(v, k) {
					t.Fatalf("the footer does not offer %q:\n%s", k, v)
				}
			}
			for _, k := range tc.deny {
				if strings.Contains(v, k) {
					t.Fatalf("the footer offers %q, which does nothing here:\n%s", k, v)
				}
			}
			for _, kw := range tc.press {
				key, what := kw[0], kw[1]
				before := *m.ppane
				cmd := m.key(key, epoch)
				switch what {
				case "scroll":
					if m.ppane.offset == before.offset {
						t.Errorf("%s did not scroll", key)
					}
				case "file":
					if m.ppane.file == before.file {
						t.Errorf("%s did not change the file", key)
					}
				case "read", "open":
					if cmd == nil {
						t.Errorf("%s started nothing", key)
					}
				}
			}
		})
	}
}

func TestPRPaneGoldens(t *testing.T) {
	for _, tc := range []struct {
		name  string
		setup func(m *model, gh *fakeGitHub)
	}{
		{"pr_pane_files", func(m *model, gh *fakeGitHub) { gh.pullData = pullFiles(5); settlePR(m) }},
		{"pr_pane_no_diff", func(m *model, gh *fakeGitHub) {
			gh.pullData = githubissue.PullFiles{Files: []githubissue.PullFile{{Path: "logo.png", Status: "added"}, pullFiles(1).Files[0]}, Total: 2, TotalAdditions: 1, TotalDeletions: 0}
			settlePR(m)
		}},
		{"pr_pane_too_large", func(m *model, gh *fakeGitHub) { gh.pullErr = githubissue.ErrTooLarge; settlePR(m) }},
		{"pr_pane_more_files", func(m *model, gh *fakeGitHub) {
			gh.pullData = pullFiles(100)
			gh.pullData.More, gh.pullData.Total, gh.pullData.TotalAdditions, gh.pullData.TotalDeletions = true, 140, 5228, 317
			settlePR(m)
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			m, gh, _ := prBoard(t, 3)
			m.width, m.height = 160, 40
			tc.setup(m, gh)
			assertGolden(t, tc.name, render(m.screen(epoch)))
		})
	}
}

func TestPRDiffSaysThereIsMoreText(t *testing.T) {
	m, gh, _ := prBoard(t, 2)
	m.height = 24
	gh.pullData = pullFiles(2)
	gh.pullData.Files[0].Patch = "@@ -1 +1 @@\n" + strings.Repeat("+line\n", 60) + "+tail"
	settlePR(m)
	if v := m.view(); !strings.Contains(v, "▼ more below") || strings.Contains(v, "▲") {
		t.Fatalf("a cut-off diff has no marker below:\n%s", v)
	}
	m.key("down", epoch)
	if v := m.view(); !strings.Contains(v, "▲▼ more above and below") {
		t.Fatalf("a scrolled diff does not say there is more both ways:\n%s", v)
	}
	m.key("end", epoch)
	at := m.ppane.offset
	v := m.view()
	if m.ppane.offset != at || !strings.Contains(v, "▲ more above") || strings.Contains(v, "▼") || !strings.Contains(v, "+tail") {
		t.Fatalf("the end of the diff shows no end marker, or not its last line:\n%s", v)
	}
}

func TestPRPaneIsKeyedByPullRequest(t *testing.T) {
	m, gh, _ := prBoard(t, 2)
	settlePR(m)
	if v := m.view(); !strings.Contains(v, "src/pr201.go") {
		t.Fatalf("the first pull request is not shown:\n%s", v)
	}
	// The item gets a new pull request while the pane is open: the old files must go.
	m.selected.work.PR = 225
	m.followIssue()
	if v := m.view(); strings.Contains(v, "src/pr201.go") || !strings.Contains(v, "Reading PR #225…") {
		t.Fatalf("the pane shows the old pull request's files under the new number:\n%s", v)
	}
	// A late result for the old pull request is dropped, and is not kept under the new one.
	late := m.ppane
	m.selected.work.PR = 201
	m.followIssue()
	m.receivePR(pullResult{late, githubissue.PullFiles{Files: []githubissue.PullFile{{Path: "late.go", Status: "added", HasPatch: true, Patch: "+x"}}, Total: 1}, nil})
	if v := m.view(); strings.Contains(v, "late.go") {
		t.Fatalf("a late result for an old pull request was shown:\n%s", v)
	}
	if _, kept := m.cache.pulls[pullKey{"o", "r", 225}]; kept {
		t.Fatal("a dropped result was cached")
	}
	settlePR(m)
	// The same number in another repository is another pull request.
	m.selected.work.GitHubRepo = "other"
	m.followIssue()
	if v := m.view(); strings.Contains(v, "src/pr201.go") || !strings.Contains(v, "Reading PR #201…") {
		t.Fatalf("pull request 201 of another repository shows these files:\n%s", v)
	}
	if len(gh.pulls) != 1 {
		t.Fatalf("reads: %v", gh.pulls)
	}
}

// Esc closes the pane that has focus, whatever it is. With the list focused, it closes the
// first open pane in this order: Details, Issue, PR. Under full screen it leaves full screen first.
func TestEscSweep(t *testing.T) {
	order := []paneKind{paneDetails, paneIssue, panePR, paneAgent}
	paneStates(t, func(name string, m *model, open []paneKind, focus int, full bool, height int) {
		m.key("esc", epoch)
		switch {
		case full && height >= 20: // leaves full screen, and closes nothing
			if m.panes.full || len(m.panes.visible()) != len(open) || m.panes.focus != focus {
				t.Fatalf("%s: Esc did not only leave full screen (full %v, open %v, focus %d)", name, m.panes.full, m.panes.visible(), m.panes.focus)
			}
		case len(open) == 0:
			if len(m.panes.visible()) != 0 {
				t.Fatalf("%s: panes opened", name)
			}
		default:
			closing := paneKind(0)
			if focus != focusList {
				closing = paneKind(focus)
			} else {
				for _, k := range order {
					if slices.Contains(open, k) {
						closing = k
						break
					}
				}
			}
			if m.panes.open[closing] || len(m.panes.visible()) != len(open)-1 {
				t.Fatalf("%s: Esc did not close %d only (open %v)", name, closing, m.panes.visible())
			}
			if focus == int(closing) && (m.panes.focus != focusList || m.panes.full) {
				t.Fatalf("%s: closing the focused pane left focus %d, full %v", name, m.panes.focus, m.panes.full)
			}
		}
	})
}
