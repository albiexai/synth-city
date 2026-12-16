package tui

import (
	"errors"
	"flag"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"
	"unicode"
	"unicode/utf8"

	"charm.land/lipgloss/v2"

	"synth.local/client/internal/factory"
)

func TestBoardKeepsSelectedIDVisibleAndShowsDetailOnlyOnDemand(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	var work []factory.Work
	for id := range 60 {
		work = append(work, factory.Work{ID: int64(id + 1), Title: "Task " + strconv.Itoa(id+1), Category: "active"})
	}
	work[53].Waiting = "Director decision needed"
	s := screen{Width: 120, Height: 18, Items: work, Selected: 54, Counts: map[string]int{"attention": 2}, Total: 60,
		HasNext: true, Events: []string{"#18 active → attention", "#4 queued → active"}, Status: "Disconnected · last read 6s ago"}
	assertBoard := func() {
		t.Helper()
		v := render(s)
		for _, part := range []string{"> #54", "2 attention", "60 total", "] next", "Disconnected · last read 6s ago"} {
			if !strings.Contains(v, part) {
				t.Fatalf("missing %q:\n%s", part, v)
			}
		}
		if a, b := strings.Index(v, s.Events[0]), strings.Index(v, s.Events[1]); a < 0 || b <= a {
			t.Fatalf("newest observation must come first:\n%s", v)
		}
		if strings.Contains(v, "Director decision needed") || strings.Contains(v, "Details") {
			t.Fatalf("unrequested detail pane:\n%s", v)
		}
	}
	assertBoard()
	s.Items[0], s.Items[53] = s.Items[53], s.Items[0]
	assertBoard()
	s.Panes = paneSet{focus: focusList}
	s.Panes.open[paneDetails] = true
	s.Height = 30
	v := render(s)
	if !strings.Contains(v, "Details · work #54") || !strings.Contains(v, "Director decision needed") || !strings.Contains(v, "> #54") {
		t.Fatalf("expected the Details pane under the list:\n%s", v)
	}
}

func TestGitHubIssueNumberIsDistinctFromWorkID(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	work := factory.Work{ID: 91, GitHubOwner: "team", GitHubRepo: "project", IssueNumber: 720, Title: "Build index"}
	s := screen{Width: 90, Height: 20, Selected: 91, Items: []factory.Work{work, {ID: 92, Title: "Unlinked"}}}
	board := render(s)
	if !strings.Contains(board, "GITHUB") || !strings.Contains(board, "#91   #720") || !strings.Contains(board, "#92   —") {
		t.Fatal(board)
	}
	s.Width = 22
	if v := render(s); !strings.Contains(v, "GH#720") {
		t.Fatal(v)
	}
	s.Width, s.Inspect = 90, true
	if v := render(s); !strings.Contains(v, "team/project#720") {
		t.Fatal(v)
	}
}

func TestCompactInspectionAndFollow(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	focused := factory.Work{ID: 8, Title: "Build index", Category: "attention", Waiting: "Choose a release", Owner: "Sam"}
	s := screen{Width: 80, Height: 24, Items: []factory.Work{{ID: 2, Title: "Other work"}, focused}, Selected: 8, Detail: &focused, Status: "Live · last read 3s ago"}
	v := render(s)
	if !strings.Contains(v, "Other work") || strings.Contains(v, focused.Waiting) {
		t.Fatalf("list and detail should be distinct at 80 columns:\n%s", v)
	}
	s.Inspect = true
	v = render(s)
	if !strings.Contains(v, "Details #8 · focused") || !strings.Contains(v, focused.Waiting) || strings.Contains(v, "Other work") {
		t.Fatalf("unexpected inspect view:\n%s", v)
	}
	s.Width, s.Height, s.Inspect, s.Follow, s.Items = 29, 14, false, true, nil
	v = render(s)
	for _, part := range []string{"Following #8", focused.Title, focused.Category, focused.Waiting, s.Status} {
		if !strings.Contains(v, part) {
			t.Errorf("missing %q from narrow follow view:\n%s", part, v)
		}
	}
	if strings.Contains(v, "All work") {
		t.Errorf("follow mode should not show a board:\n%s", v)
	}
}

func TestScrollRevealsWrappedDetailAndCannotOvershoot(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	w := factory.Work{ID: 5, Title: "Review package", Waiting: strings.Repeat("確認する ", 30), Session: "session-end"}
	s := screen{Width: 27, Height: 11, Selected: w.ID, Detail: &w, Follow: true}
	top := render(s)
	limit := maxDetailScroll(s)
	if limit <= 0 || strings.Contains(top, w.Session) {
		t.Fatalf("expected scrollable detail:\n%s", top)
	}
	s.DetailScroll = limit + 100
	bottom := render(s)
	if !strings.Contains(bottom, w.Session) || strings.Contains(bottom, w.Title) {
		t.Fatalf("did not show the end of the record:\n%s", bottom)
	}
	s.DetailScroll = 0
	if render(s) != top {
		t.Fatal("scrolling back did not restore the title and waiting reason")
	}
}

func TestViewNeverPrintsUntrustedControlsOrOverflows(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	bad := "開始\n\x1b[31mred\x1b[0m\x1b]2;spoof\a\u202eabc\u2066hidden\u2028next\t\r\u009b" + strings.Repeat("界👩‍💻e\u0301", 30)
	w := factory.Work{ID: 123, Title: bad, Category: bad, Team: bad, Repository: bad, Owner: bad, Waiting: bad, Actor: bad, Status: bad, Session: bad}
	yes := true
	teams := &teamsPanel{
		roster: []factory.TeamPreset{{ID: 1, Name: bad, Description: bad, Autonomy: &yes}},
		details: map[int64]*teamDetail{1: {
			members: []factory.TeamMember{{Name: bad, Role: bad, Harness: bad, Model: bad, Effort: bad}},
			summary: factory.TeamSummary{Supervisor: &factory.TeamSupervisor{Status: "absent", ActorID: 1, ActorName: bad, Note: bad}},
		}},
	}
	one := 1
	campaigns := &campaignListPanel{readAt: time.Unix(0, 0), total: 1, next: &campaignPos{}, items: []factory.Campaign{{
		ID: 1, Selector: "label:" + bad, TeamName: bad, Status: "finished", StartedAt: time.Unix(0, 0),
		Merged: factory.CampaignMeasure{Value: &one, Reason: bad}, InScope: factory.CampaignMeasure{Reasons: []string{bad}},
	}}}
	retro := &campaignListPanel{items: campaigns.items, retro: &campaignRetro{campaign: campaigns.items[0], readAt: time.Unix(0, 0), err: errors.New(bad),
		health: factory.CampaignHealth{Source: "frozen", AsOf: time.Unix(0, 0), Timed: &one, Items: &one, ItemTimeReason: bad, CostCoverage: "partial"},
		pace:   &factory.CampaignPace{AuthorLabel: bad, Findings: []factory.PaceFinding{{Title: bad, Reading: bad, Figures: []factory.PaceFigure{{Label: bad, Value: bad, Unit: bad, Coverage: bad}}}}}}}
	s := screen{Account: accountLabel(factory.Identity{Name: bad, Role: bad}), SignInNeeded: true, Host: plain(bad), Selected: w.ID, Items: []factory.Work{w}, Detail: &w, Status: bad, Note: bad, Category: bad, TeamLabel: bad, Events: []string{bad}, Counts: map[string]int{"attention": 1}}
	for _, size := range [][2]int{{0, 8}, {40, 0}, {1, 1}, {2, 10}, {12, 5}, {32, 16}, {80, 24}, {100, 12}, {183, 55}} {
		s.Width, s.Height = size[0], size[1]
		for _, mode := range []string{"board", "inspection", "follow", "help", "picker", "teams", "campaigns", "retrospective", "signin_code", "signin_failed"} {
			s.picker, s.teams, s.campaignList, s.signIn = nil, nil, nil, nil
			if mode == "signin_code" {
				s.signIn = &signInPanel{phase: "code", challenge: factory.Challenge{Code: bad}, expiresAt: time.Unix(1<<30, 0)}
			}
			if mode == "signin_failed" {
				s.signIn = &signInPanel{phase: "failed", reason: bad}
			}
			if mode == "campaigns" {
				s.campaignList = campaigns
			}
			if mode == "retrospective" {
				s.campaignList = retro
			}
			if mode == "teams" {
				s.teams = teams
			}
			if mode == "picker" {
				s.picker = &teamPicker{teams: []factory.Team{{ID: 1, Name: bad}}, row: 1}
			}
			s.Inspect, s.Follow, s.Help = mode == "inspection", mode == "follow", mode == "help"
			v := render(s)
			if s.Width == 0 || s.Height == 0 {
				if v != "" {
					t.Fatalf("non-empty zero viewport: %q", v)
				}
				continue
			}
			lines := strings.Split(v, "\n")
			if len(lines) > s.Height || !utf8.ValidString(v) {
				t.Fatalf("invalid frame at %v (%s)", size, mode)
			}
			for _, line := range lines {
				if width := lipgloss.Width(line); width > s.Width {
					t.Fatalf("%v (%s): line occupies %d cells: %q", size, mode, width, line)
				}
				for _, r := range line {
					if unicode.IsControl(r) || unicode.Is(unicode.Bidi_Control, r) || r == '\u2028' {
						t.Fatalf("%v (%s): unsafe %U", size, mode, r)
					}
				}
			}
		}
	}
}

func TestFailedFirstReadIsNotAnEmptyQueue(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	s := screen{Width: 80, Height: 12, Status: "Disconnected · no successful read"}
	v := render(s)
	if !strings.Contains(v, "No work snapshot yet") || strings.Contains(v, "0 total") || strings.Contains(v, "No work matches") {
		t.Fatalf("failed read misrepresented:\n%s", v)
	}
	s.Counts = map[string]int{"active": 0}
	s.Status = "Live · last read now"
	v = render(s)
	if !strings.Contains(v, "0 total") || !strings.Contains(v, "No work matches") {
		t.Fatalf("empty snapshot not identified:\n%s", v)
	}
}

func TestCompactTitleReservesRoomForHostAndLiveStatus(t *testing.T) {
	t.Setenv("NO_COLOR", "")
	for _, width := range []int{120, 80, 40} {
		w := factory.Work{ID: 1, Title: "Ship release"}
		s := screen{Width: width, Height: 28, Host: "controller-7", Items: []factory.Work{w}, Selected: w.ID, Status: "Live · last read now"}
		view := render(s)
		lines := strings.Split(view, "\n")
		if !strings.HasPrefix(lines[0], "SYNTH CITY · controller-7") || strings.Contains(view, "█") {
			t.Fatalf("expected a compact title with the connected host:\n%s", view)
		}
		if !strings.Contains(view, s.Status) || !strings.Contains(view, w.Title) || strings.Contains(view, "\x1b") {
			t.Fatalf("lost readable status or work in monochrome:\n%s", view)
		}
	}
}

func TestHiddenFeedReclaimsRowsAndRetainsChanges(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	m, _ := testModel(t, 0)
	m.width, m.height = 120, 22
	work := make([]factory.Work, 32)
	for i := range work {
		work[i] = factory.Work{ID: int64(i + 1), Title: "Visible task", Category: "queued"}
	}
	sendPage(m, epoch, work...)
	before := m.view()
	m.key("v", epoch)
	hidden := m.view()
	if !strings.Contains(before, "Observed changes") || strings.Contains(hidden, "Observed changes") ||
		strings.Count(hidden, "Visible task") <= strings.Count(before, "Visible task") {
		t.Fatal("hiding the feed did not give its rows back to the workboard")
	}
	updated := append([]factory.Work(nil), work...)
	updated[0].Category = "active"
	sendPage(m, epoch, updated...)
	m.key("enter", epoch)
	if strings.Contains(m.view(), "Observed changes") {
		t.Fatal("opening details reset the hidden preference")
	}
	m.key("v", epoch)
	m.height = 40 // the panes keep the strip away below 30 rows
	if v := m.view(); !strings.Contains(v, "Observed changes") || !strings.Contains(v, "queued → active") {
		t.Fatalf("showing the feed lost the transition observed while hidden:\n%s", v)
	}
}

func TestIssueShortcutDiscoverableInBoardInspectAndFollow(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	for _, s := range []screen{{}, {Inspect: true}, {Follow: true}} {
		s.Width, s.Height = 40, 20
		if strip := keyStrip(s, false); !strings.Contains(strip, "i issue") {
			t.Fatalf("issue shortcut not visible: %s", strip)
		}
		s.Help = true
		if v := render(s); !strings.Contains(v, "Read GitHub issue") {
			t.Fatalf("missing issue shortcut in help:\n%s", v)
		}
	}
}

var update = flag.Bool("update", false, "rewrite the golden files in testdata")

// detailsOpen is a pane set with only Details open and the list focused.
func detailsOpen() paneSet {
	s := paneSet{focus: focusList}
	s.open[paneDetails] = true
	return s
}

// workDetailWithPRScreen is the input of the work_detail_with_pr golden.
func workDetailWithPRScreen() screen {
	now := time.Date(2026, 12, 14, 12, 0, 0, 0, time.UTC)
	work := factory.Work{ID: 91, GitHubOwner: "team", GitHubRepo: "project", IssueNumber: 720, Title: "Build index", Category: "active", Status: "running", Team: "Core", Repository: "team/project", Session: "bound", PR: 731}
	return screen{Width: 130, Height: 20, Now: now, Selected: work.ID, Items: []factory.Work{work}, Detail: &work, DetailAt: now.Add(-3 * time.Minute), Panes: detailsOpen()}
}

func TestWorkDetailGolden(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	now := time.Date(2026, 12, 14, 12, 0, 0, 0, time.UTC)
	base := factory.Work{ID: 91, GitHubOwner: "team", GitHubRepo: "project", IssueNumber: 720, Title: "Build index", Category: "active", Status: "running", Team: "Core", Repository: "team/project", Session: "bound"}
	withPR := base
	withPR.PR = 731
	pathHold := withPR
	pathHold.Category = "review"
	pathHold.Actor = "controller"
	pathHold.Waiting = "The PR base SHA could not be read. The controller will recheck on its next poll."
	for _, tc := range []struct {
		name string
		work factory.Work
		at   time.Time
	}{
		{"work_detail_with_pr", withPR, now.Add(-3 * time.Minute)},
		{"work_detail_without_pr", base, time.Time{}},
		{"work_detail_initial_path_hold", pathHold, now.Add(-3 * time.Minute)},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s := screen{Width: 130, Height: 20, Now: now, Selected: tc.work.ID, Items: []factory.Work{tc.work}, Detail: &tc.work, DetailAt: tc.at, Panes: detailsOpen()}
			assertGolden(t, tc.name, render(s))
		})
	}
}

// assertGolden compares a render with testdata/<name>.golden. The -update flag rewrites the file.
func assertGolden(t *testing.T, name, got string) {
	t.Helper()
	path := filepath.Join("testdata", name+".golden")
	if *update {
		if err := os.MkdirAll("testdata", 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, []byte(got), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	want, err := os.ReadFile(path)
	if err != nil || string(want) != got {
		t.Fatalf("%s differs from the render (run go test -update):\n%s", path, got)
	}
}

func TestObservedLabelAge(t *testing.T) {
	now := time.Date(2026, 12, 14, 12, 0, 0, 0, time.UTC)
	for _, tc := range []struct {
		ago  time.Duration
		want string
	}{
		{-time.Minute, "observed just now"},
		{30 * time.Second, "observed just now"},
		{3*time.Minute + 59*time.Second, "observed 3 min ago"},
		{5 * time.Hour, "observed 5 h ago"},
		{49 * time.Hour, "observed 2 d ago"},
	} {
		if got := observedLabel(now.Add(-tc.ago), now); got != tc.want {
			t.Errorf("age %v: %q, want %q", tc.ago, got, tc.want)
		}
	}
	if got := observedLabel(time.Time{}, now); got != "observed unknown" {
		t.Errorf("missing observation: %q", got)
	}
}
