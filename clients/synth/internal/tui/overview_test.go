package tui

import (
	"context"
	"errors"
	"net/http"
	"strings"
	"testing"
	"time"
	"unicode"
	"unicode/utf8"

	tea "charm.land/bubbletea/v2"
	"charm.land/lipgloss/v2"

	"synth.local/client/internal/factory"
)

// The cases follow clients/mobile/lib/overview_dashboard.dart and overview_controller.dart.

// overviewScript is the test client. It answers the Overview reads and counts them.
type overviewScript struct {
	*script
	data     factory.Overview
	dataErr  error
	list     factory.ActiveCampaigns
	listErr  error
	reads    int
	listRead int
	ctx      context.Context
}

func (s *overviewScript) Overview(ctx context.Context) (factory.Overview, error) {
	s.reads++
	s.ctx = ctx
	return s.data, s.dataErr
}

func (s *overviewScript) ActiveCampaigns(ctx context.Context) (factory.ActiveCampaigns, error) {
	s.listRead++
	return s.list, s.listErr
}

func overviewCounts(attention, review, active, queued, waiting, split, finished, unknown int) map[string]int {
	return map[string]int{"attention": attention, "review": review, "active": active, "queued": queued, "waiting": waiting,
		"split": split, "finished": finished, "unknown": unknown,
		"total": attention + review + active + queued + waiting + split + finished + unknown}
}

func ptr(n int) *int { return &n }

func campaignFixture() factory.ActiveCampaigns {
	return factory.ActiveCampaigns{Rows: []factory.ActiveCampaign{
		{ID: 1, TeamID: 7, Team: "Mobile · #7", Selector: "label:mobile", Progress: &factory.Progress{Done: ptr(5), InScope: ptr(20), Closed: ptr(1)}},
		{ID: 2, TeamID: 8, Team: "Terminal · #8", Selector: "label:tui", Progress: &factory.Progress{Done: ptr(2)}},
		{ID: 3, Team: "Team unknown", Selector: "Campaign #3"},
	}}
}

func newOverviewModel(t *testing.T, observed time.Duration) (*model, *overviewScript) {
	t.Helper()
	t.Setenv("NO_COLOR", "1")
	c := &overviewScript{script: &script{}, list: campaignFixture(),
		data: factory.Overview{GeneratedAt: epoch.Add(-observed), Counts: overviewCounts(2, 1, 3, 4, 0, 0, 2, 0)}}
	m := newModel(t.Context(), c, factory.Query{Team: 42}, 0, 5*time.Second)
	m.width, m.height, m.host = 80, 50, "factory.test"
	t.Cleanup(func() { m.key("ctrl+c", epoch) })
	return m, c
}

// deliver runs a read and hands its results to the model in order, as the Tea loop does.
func deliver(t *testing.T, m *model, cmd tea.Cmd, now time.Time) {
	t.Helper()
	if cmd == nil {
		t.Fatal("no read was started")
	}
	msg, ok := cmd().(overviewResult)
	if !ok {
		t.Fatal("the read is not an Overview read")
	}
	if next := m.receiveOverview(msg, now); next != nil {
		m.receiveOverviewCampaigns(next().(overviewCampaignsResult), now)
	}
}

func openOverview(t *testing.T, m *model, now time.Time) {
	t.Helper()
	cmd := m.key("H", now)
	if m.overview == nil {
		t.Fatal("H did not open the Overview")
	}
	deliver(t, m, cmd, now)
}

func refreshOverview(t *testing.T, m *model, now time.Time) {
	t.Helper()
	deliver(t, m, m.key("r", now), now)
}

func show(m *model, now time.Time) string { return render(m.screen(now)) }

func lineWith(t *testing.T, view, text string) string {
	t.Helper()
	for line := range strings.SplitSeq(view, "\n") {
		if strings.Contains(line, text) {
			return line
		}
	}
	t.Fatalf("no line with %q in:\n%s", text, view)
	return ""
}

func TestOverviewShowsTheControllersCountsAndNeverRecounts(t *testing.T) {
	m, c := newOverviewModel(t, 12*time.Second)
	sendPage(m, epoch, row(1, "active"), row(2, "active")) // the board holds two items; the controller counts more
	openOverview(t, m, epoch)
	view := show(m, epoch)
	for text, n := range map[string]string{"Needs attention": "2", "In review": "1", "Active": "3", "Queued": "4", "Finished": "2", "All work": "12"} {
		if line := lineWith(t, view, text); !strings.HasSuffix(strings.TrimSpace(line), n) {
			t.Errorf("%s: %q, want the count %s", text, line, n)
		}
	}
	if c.reads != 1 || c.listRead != 1 {
		t.Errorf("a refresh makes one Overview read and one list read, got %d and %d", c.reads, c.listRead)
	}
	if m.query.Team != 42 || len(c.queries) != 0 {
		t.Errorf("opening the Overview must not touch the board: %+v, %d reads", m.query, len(c.queries))
	}
}

func TestOverviewSaysWhetherTheObservationIsCurrent(t *testing.T) {
	for _, tc := range []struct {
		observed time.Duration
		want     string
	}{
		{12 * time.Second, "Current · observed 12 s ago"},
		{59 * time.Second, "Current · observed 59 s ago"},
		{time.Minute, "Stale · observed 1 min ago"},
		{2 * time.Hour, "Stale · observed 2 h ago"},
		{-30 * time.Second, "Stale · the observation time is ahead of this clock"},
	} {
		t.Run(tc.want, func(t *testing.T) {
			m, _ := newOverviewModel(t, tc.observed)
			openOverview(t, m, epoch)
			if view := show(m, epoch); !strings.Contains(view, tc.want) {
				t.Errorf("want %q in:\n%s", tc.want, view)
			}
		})
	}
	t.Run("the label ages with the clock", func(t *testing.T) {
		m, _ := newOverviewModel(t, 12*time.Second)
		openOverview(t, m, epoch)
		if view := show(m, epoch.Add(2*time.Minute)); !strings.Contains(view, "Stale · observed 2 min ago") {
			t.Errorf("the observation was not marked stale:\n%s", view)
		}
	})
	t.Run("a failed refresh is never current", func(t *testing.T) {
		m, c := newOverviewModel(t, 12*time.Second)
		openOverview(t, m, epoch)
		c.dataErr = errors.New("offline")
		refreshOverview(t, m, epoch)
		view := show(m, epoch)
		if strings.Contains(view, "Current") || !strings.Contains(view, "Refresh failed. Showing the last overview.") ||
			!strings.Contains(lineWith(t, view, "Needs attention"), "2") {
			t.Errorf("a failed refresh must keep the last counts and say so:\n%s", view)
		}
	})
}

func TestOverviewCountOpensTheBoardWithItsCategory(t *testing.T) {
	for _, tc := range []struct {
		downs int
		want  string
	}{{0, "attention"}, {1, "review"}, {2, "active"}, {3, "queued"}, {4, "waiting"}, {5, "split"}, {6, "finished"}, {7, "unknown"}, {8, "all"}} {
		t.Run(tc.want, func(t *testing.T) {
			m, c := newOverviewModel(t, 0)
			openOverview(t, m, epoch)
			for range tc.downs {
				m.key("down", epoch)
			}
			cmd := m.key("enter", epoch)
			if m.overview != nil || m.query.Category != tc.want || m.query.Team != 0 || cmd == nil {
				t.Fatalf("category %q, team %d, overview open %v", m.query.Category, m.query.Team, m.overview != nil)
			}
			cmd()
			if n := len(c.queries); n != 1 || c.queries[n-1].Category != tc.want {
				t.Errorf("the board did not read category %q: %+v", tc.want, c.queries)
			}
		})
	}
	t.Run("the selection stops at both ends", func(t *testing.T) {
		m, _ := newOverviewModel(t, 0)
		openOverview(t, m, epoch)
		m.key("up", epoch)
		for range 20 {
			m.key("j", epoch)
		}
		if m.overview.selected != len(overviewRows)-1 {
			t.Errorf("selected %d", m.overview.selected)
		}
		for range 20 {
			m.key("k", epoch)
		}
		if m.overview.selected != 0 {
			t.Errorf("selected %d", m.overview.selected)
		}
	})
	t.Run("a count that was never read opens nothing", func(t *testing.T) {
		m, c := newOverviewModel(t, 0)
		c.dataErr = errors.New("offline")
		openOverview(t, m, epoch)
		if cmd := m.key("enter", epoch); cmd != nil || m.overview == nil {
			t.Error("Enter acted on a screen with no counts")
		}
	})
}

func TestOverviewEscapeAndHReturnToTheWorkboard(t *testing.T) {
	for _, key := range []string{"esc", "H"} {
		m, _ := newOverviewModel(t, 0)
		sendPage(m, epoch, row(9, "active"))
		openOverview(t, m, epoch)
		if cmd := m.key(key, epoch); cmd != nil || m.overview != nil {
			t.Fatalf("%s did not close the Overview", key)
		}
		if view := show(m, epoch); !strings.Contains(view, "SYNTH CITY") || m.selected.work.ID != 9 {
			t.Errorf("%s: the board was not restored:\n%s", key, view)
		}
	}
}

func TestOverviewRouteMissingKeepsTheWorkboardWorking(t *testing.T) {
	m, c := newOverviewModel(t, 0)
	c.dataErr = factory.ErrOverviewMissing
	openOverview(t, m, epoch)
	view := show(m, epoch)
	if !strings.Contains(view, "Overview needs 4.5 or later") || strings.Contains(view, "Needs attention") {
		t.Errorf("an older controller:\n%s", view)
	}
	if c.listRead != 0 || m.overview.due != (time.Time{}) {
		t.Errorf("the campaign list was read %d times and a refresh was planned for %v", c.listRead, m.overview.due)
	}
	if m.key("enter", epoch) != nil {
		t.Error("Enter acted on a screen with no counts")
	}
	m.key("esc", epoch)
	if cmd := m.key("c", epoch); cmd == nil || m.query.Category == "all" {
		t.Error("the workboard stopped working after the Overview")
	}
}

func TestOverviewWordsARefusedRead(t *testing.T) {
	for name, tc := range map[string]struct {
		err  error
		want string
	}{
		"sign-in needed": {factory.ErrSignInNeeded, signInNeededText},
		"a 401":          {&factory.HTTPError{Status: http.StatusUnauthorized}, signInNeededText},
		"not allowed":    {&factory.HTTPError{Status: http.StatusForbidden}, "Not allowed"},
		"offline":        {errors.New("offline"), "Overview unavailable: offline"},
	} {
		t.Run(name, func(t *testing.T) {
			m, c := newOverviewModel(t, 0)
			c.dataErr = tc.err
			openOverview(t, m, epoch)
			if view := show(m, epoch); !strings.Contains(view, tc.want) {
				t.Errorf("want %q in:\n%s", tc.want, view)
			}
			if refused := refusal(tc.err) != ""; refused && c.listRead != 0 {
				t.Error("a refused read went on to read campaigns")
			}
		})
	}
}

func TestOverviewCampaignsShowProgressWithoutInventingIt(t *testing.T) {
	m, _ := newOverviewModel(t, 0)
	openOverview(t, m, epoch)
	view := show(m, epoch)
	for _, want := range []string{"Active campaigns", "label:mobile", "Mobile · #7", "5 of 20 done", "1 closed without delivery",
		"label:tui", "2 done", "scope unknown", "Campaign #3", "Team unknown", "Campaign progress unavailable"} {
		if !strings.Contains(view, want) {
			t.Errorf("want %q in:\n%s", want, view)
		}
	}
	if strings.Contains(view, "2 of") || strings.Contains(view, "Some active campaigns") {
		t.Errorf("a missing scope or an unjoined campaign was guessed:\n%s", view)
	}
}

func TestOverviewCampaignsKeepWhatTheyKnewWhenAReadFails(t *testing.T) {
	t.Run("a team summary fails", func(t *testing.T) {
		m, c := newOverviewModel(t, 0)
		openOverview(t, m, epoch)
		c.list = campaignFixture()
		c.list.Rows[0].Progress, c.list.Rows[0].ProgressFailed = nil, true
		refreshOverview(t, m, epoch)
		view := show(m, epoch)
		if !strings.Contains(view, "5 of 20 done") || !strings.Contains(view, "Campaign progress is stale · refresh failed") {
			t.Errorf("the earlier progress must stay, marked stale:\n%s", view)
		}
		// The next good read replaces it.
		c.list = campaignFixture()
		c.list.Rows[0].Progress = &factory.Progress{Done: ptr(6), InScope: ptr(20)}
		refreshOverview(t, m, epoch)
		if view := show(m, epoch); !strings.Contains(view, "6 of 20 done") || strings.Contains(view, "refresh failed") {
			t.Errorf("a good read must clear the stale mark:\n%s", view)
		}
	})
	t.Run("a failed summary with no earlier progress shows none", func(t *testing.T) {
		m, c := newOverviewModel(t, 0)
		c.list = campaignFixture()
		c.list.Rows[0].Progress, c.list.Rows[0].ProgressFailed = nil, true
		openOverview(t, m, epoch)
		if view := show(m, epoch); strings.Contains(view, "5 of 20") {
			t.Errorf("progress came from nowhere:\n%s", view)
		}
	})
	t.Run("the list fails", func(t *testing.T) {
		m, c := newOverviewModel(t, 0)
		openOverview(t, m, epoch)
		c.listErr = errors.New("offline")
		refreshOverview(t, m, epoch)
		view := show(m, epoch)
		if !strings.Contains(view, "Showing the last active campaign list.") || !strings.Contains(view, "label:mobile") ||
			strings.Count(view, "Campaign progress is stale · refresh failed") != 2 {
			t.Errorf("the earlier list must stay, marked stale:\n%s", view)
		}
	})
	t.Run("the list fails with no earlier list", func(t *testing.T) {
		m, c := newOverviewModel(t, 0)
		c.listErr = errors.New("offline")
		openOverview(t, m, epoch)
		view := show(m, epoch)
		if !strings.Contains(view, "Active campaigns could not be read") || !strings.Contains(view, "Needs attention") {
			t.Errorf("the counts must not wait for the campaigns:\n%s", view)
		}
	})
	t.Run("the list is refused", func(t *testing.T) {
		m, c := newOverviewModel(t, 0)
		openOverview(t, m, epoch)
		c.listErr = &factory.HTTPError{Status: http.StatusForbidden}
		refreshOverview(t, m, epoch)
		view := show(m, epoch)
		if !strings.Contains(view, "Not allowed") || strings.Contains(view, "label:mobile") || !strings.Contains(view, "Needs attention") {
			t.Errorf("a refused list shows no old campaigns and keeps the counts:\n%s", view)
		}
	})
	t.Run("the list may be incomplete", func(t *testing.T) {
		m, c := newOverviewModel(t, 0)
		c.list.Incomplete = true
		openOverview(t, m, epoch)
		if view := show(m, epoch); !strings.Contains(view, "Some active campaigns could not be read") {
			t.Errorf("missing the incomplete note:\n%s", view)
		}
	})
}

func TestOverviewWithNoCampaignsHasNoCampaignSection(t *testing.T) {
	m, c := newOverviewModel(t, 0)
	c.list = factory.ActiveCampaigns{}
	c.data.Counts = overviewCounts(0, 0, 0, 0, 0, 0, 0, 0)
	openOverview(t, m, epoch)
	view := show(m, epoch)
	if strings.Contains(view, "Active campaigns") || !strings.Contains(lineWith(t, view, "All work"), "0") {
		t.Errorf("empty factory:\n%s", view)
	}
}

func TestOverviewReadsStayOrderedAndBounded(t *testing.T) {
	m, c := newOverviewModel(t, 0)
	cmd := m.key("H", epoch)
	if m.key("r", epoch) != nil {
		t.Error("a second refresh started while one was running")
	}
	deliver(t, m, cmd, epoch)
	if c.reads != 1 || m.overview.cancel != nil {
		t.Errorf("reads %d, in flight %v", c.reads, m.overview.cancel != nil)
	}
	if want := epoch.Add(30 * time.Second); m.overview.due.Before(want) {
		t.Errorf("the next refresh is planned for %v, too early for the campaign reads", m.overview.due)
	}
	if m.key("r", epoch) == nil {
		t.Error("r did not refresh after the first read ended")
	}
}

func TestOverviewLateAnswersNeverReachAClosedOrNewPanel(t *testing.T) {
	m, c := newOverviewModel(t, 0)
	cmd := m.key("H", epoch)
	late := cmd().(overviewResult)
	m.key("esc", epoch)
	if c.ctx.Err() == nil {
		t.Error("closing the Overview did not cancel its read")
	}
	if m.receiveOverview(late, epoch) != nil || m.overview != nil {
		t.Error("an answer reached a closed Overview")
	}
	m.key("H", epoch)
	if m.receiveOverview(late, epoch) != nil || m.overview.counts != nil {
		t.Error("an old answer reached a reopened Overview")
	}
	m.key("ctrl+c", epoch)
	if m.overview != nil {
		t.Error("q left the Overview open")
	}
}

func TestOverviewKeyNeedsAWorkboardAndAReader(t *testing.T) {
	t.Run("not in follow mode, which has no board", func(t *testing.T) {
		m, _ := newOverviewModel(t, 0)
		m.follow, m.inspect = true, &inspection{id: 9}
		if m.key("H", epoch) != nil || m.overview != nil {
			t.Error("H opened the Overview over a followed item")
		}
	})
	t.Run("with Details open, from the board", func(t *testing.T) {
		m, _ := newOverviewModel(t, 0)
		sendPage(m, epoch, row(9, "active"))
		m.key("enter", epoch)
		if m.key("H", epoch) == nil || m.overview == nil {
			t.Error("H did not open the Overview from a board with Details open")
		}
	})
	t.Run("not from a client without the reads", func(t *testing.T) {
		m, _ := testModel(t, 0)
		if m.key("H", epoch) != nil || m.overview != nil || m.note != "Overview is not available" {
			t.Errorf("note %q", m.note)
		}
	})
}

func TestOverviewScrollsAndKeepsTheSelectionInView(t *testing.T) {
	m, _ := newOverviewModel(t, 0)
	m.height = 10
	openOverview(t, m, epoch)
	first := show(m, epoch)
	if !strings.Contains(first, "Needs attention") || strings.Contains(first, "All work") || !strings.Contains(first, "PgUp/PgDn scroll") {
		t.Fatalf("a short screen starts at the top and offers scrolling:\n%s", first)
	}
	m.key("pgdown", epoch)
	if view := show(m, epoch); !strings.Contains(view, "All work") || strings.Contains(view, "Needs attention") {
		t.Errorf("PgDn did not scroll:\n%s", view)
	}
	m.key("up", epoch) // moving the selection brings it back
	if view := show(m, epoch); !strings.Contains(view, "Needs attention") {
		t.Errorf("the selected count is out of view:\n%s", view)
	}
	for range 3 {
		m.key("pgup", epoch)
	}
	if m.overview.scroll != 0 {
		t.Errorf("scrolled above the top: %d", m.overview.scroll)
	}
}

func TestOverviewNeverPrintsUntrustedControlsOrOverflows(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	bad := "開始\n\x1b[31mred\x1b[0m\x1b]2;spoof\a‮abc⁦hidden next\t\r\u009b" + strings.Repeat("界👩‍💻é", 30)
	panel := &overviewPanel{follow: true, selected: 3,
		counts: &factory.Overview{GeneratedAt: epoch, Counts: overviewCounts(1, 2, 3, 4, 5, 6, 7, 8)},
		campaigns: []overviewCampaign{
			{ActiveCampaign: factory.ActiveCampaign{ID: 1, Team: bad, Selector: bad, Progress: &factory.Progress{Done: ptr(1), InScope: ptr(2), Closed: ptr(1), BacklogStale: true}}, stale: true},
			{ActiveCampaign: factory.ActiveCampaign{ID: 2, Team: bad, Selector: bad}},
		},
		incomplete: true, listStale: true, campRefusal: bad}
	failed := &overviewPanel{err: errors.New(bad)}
	missing := &overviewPanel{err: factory.ErrOverviewMissing}
	for _, size := range [][2]int{{0, 8}, {40, 0}, {1, 1}, {2, 10}, {12, 5}, {32, 16}, {80, 24}, {100, 12}, {183, 55}} {
		for name, p := range map[string]*overviewPanel{"counts": panel, "failed": failed, "missing": missing, "reading": {}} {
			s := screen{Width: size[0], Height: size[1], Host: bad, Now: epoch, overview: p}
			v := render(s)
			if size[0] == 0 || size[1] == 0 {
				if v != "" {
					t.Fatalf("non-empty zero viewport: %q", v)
				}
				continue
			}
			lines := strings.Split(v, "\n")
			if len(lines) > size[1] || !utf8.ValidString(v) {
				t.Fatalf("%v (%s): %d lines", size, name, len(lines))
			}
			for _, line := range lines {
				if width := lipgloss.Width(line); width > size[0] {
					t.Fatalf("%v (%s): line occupies %d cells: %q", size, name, width, line)
				}
				for _, r := range line {
					if unicode.IsControl(r) || unicode.Is(unicode.Bidi_Control, r) || r == ' ' {
						t.Fatalf("%v (%s): unsafe %U", size, name, r)
					}
				}
			}
		}
	}
}

// overviewCurrentScreen is the input of the overview_current golden.
func overviewCurrentScreen(t *testing.T) screen {
	t.Helper()
	m, _ := newOverviewModel(t, 12*time.Second)
	openOverview(t, m, epoch)
	m.width, m.height = 80, 24
	return m.screen(epoch)
}

func TestOverviewGoldens(t *testing.T) {
	frame := func(t *testing.T, m *model, width, height int) string {
		t.Helper()
		m.width, m.height = width, height
		return show(m, epoch)
	}
	t.Run("current", func(t *testing.T) {
		m, _ := newOverviewModel(t, 12*time.Second)
		openOverview(t, m, epoch)
		assertGolden(t, "overview_current", frame(t, m, 80, 24))
	})
	t.Run("stale", func(t *testing.T) {
		m, c := newOverviewModel(t, 5*time.Minute)
		openOverview(t, m, epoch)
		c.dataErr, c.listErr = errors.New("offline"), errors.New("offline")
		refreshOverview(t, m, epoch)
		assertGolden(t, "overview_stale", frame(t, m, 80, 24))
	})
	t.Run("needs 4.5", func(t *testing.T) {
		m, c := newOverviewModel(t, 0)
		c.dataErr = factory.ErrOverviewMissing
		openOverview(t, m, epoch)
		assertGolden(t, "overview_needs_45", frame(t, m, 80, 24))
	})
	t.Run("empty", func(t *testing.T) {
		m, c := newOverviewModel(t, 3*time.Second)
		c.list = factory.ActiveCampaigns{}
		c.data.Counts = overviewCounts(0, 0, 0, 0, 0, 0, 0, 0)
		openOverview(t, m, epoch)
		assertGolden(t, "overview_empty", frame(t, m, 80, 24))
	})
	t.Run("narrow", func(t *testing.T) {
		m, _ := newOverviewModel(t, 12*time.Second)
		openOverview(t, m, epoch)
		assertGolden(t, "overview_narrow", frame(t, m, 40, 16))
	})
}

// twoTeams is a factory with two teams. Its List filters as the controller does: by team, by campaign and by
// category. The Overview counts are those of the whole factory.
type twoTeams struct {
	*overviewScript
	items    []factory.Work
	campaign map[int64]bool // the items of team 42's live campaign
	seen     []factory.Query
}

const campaignSelector = "label:a"

func newTwoTeams(t *testing.T, team int64) (*model, *twoTeams) {
	t.Helper()
	t.Setenv("NO_COLOR", "1")
	c := &twoTeams{overviewScript: &overviewScript{script: &script{}, list: campaignFixture()}, campaign: map[int64]bool{}}
	counts := map[string]int{}
	id := int64(0)
	add := func(category string, team int64, inCampaign bool) {
		id++
		c.items = append(c.items, factory.Work{ID: id, TeamID: team, Category: category, Title: "work"})
		c.campaign[id] = inCampaign
		counts[category]++
		counts["total"]++
	}
	for i, category := range factory.BoardCategories() {
		add(category, 42, true)  // in team 42's live campaign
		add(category, 42, false) // team 42, an earlier campaign
		for range i + 1 {
			add(category, 43, false)
		}
	}
	c.data = factory.Overview{GeneratedAt: epoch, Counts: counts}
	m := newModel(t.Context(), c, factory.Query{Team: team, Category: "all"}, 0, 5*time.Second)
	m.width, m.height, m.host = 80, 50, "factory.test"
	if team != 0 {
		m.teamName = "Team 42"
	}
	t.Cleanup(func() { m.key("ctrl+c", epoch) })
	return m, c
}

func (c *twoTeams) List(ctx context.Context, q factory.Query) (factory.Page, error) {
	c.seen = append(c.seen, q)
	page := factory.Page{}
	for _, w := range c.items {
		switch {
		case q.Team != 0 && w.TeamID != q.Team,
			q.Campaign != 0 && !c.campaign[w.ID],
			q.Category != "" && q.Category != "all" && w.Category != q.Category:
			continue
		}
		page.Items = append(page.Items, w)
	}
	page.Total = len(page.Items)
	page.Counts = map[string]int{"total": page.Total}
	if q.Campaign != 0 {
		page.CampaignSelector = campaignSelector
	}
	return page, nil
}

func (c *twoTeams) CampaignList(ctx context.Context, q factory.CampaignQuery) (factory.CampaignPage, error) {
	if q.Team != 42 {
		return factory.CampaignPage{}, nil
	}
	live := factory.Campaign{ID: 7, TeamID: 42, Selector: campaignSelector, Status: "active"}
	return factory.CampaignPage{Items: []factory.Campaign{live}, Total: 1}, nil
}

// openCount opens the Overview, selects the nth count and presses Enter. It returns the board the count opened.
func openCount(t *testing.T, m *model, row int) {
	t.Helper()
	openOverview(t, m, epoch)
	for range row {
		m.key("down", epoch)
	}
	cmd := m.key("enter", epoch)
	if cmd == nil || m.overview != nil {
		t.Fatalf("Enter did not open the board for row %d", row)
	}
	m.apply(cmd().(result), epoch)
}

func TestOverviewCountOpensABoardWithAsManyItemsAsTheCount(t *testing.T) {
	for row, name := range overviewRows {
		t.Run(name, func(t *testing.T) {
			m, c := newTwoTeams(t, 42) // the board is scoped to one team and its live campaign
			sendPage(m, epoch, row0(1))
			openCount(t, m, row)
			category := name
			if name == "total" {
				category = "all"
			}
			want := c.data.Counts[name]
			last := c.seen[len(c.seen)-1]
			if last.Team != 0 || last.Campaign != 0 || last.Category != category {
				t.Errorf("the board read %+v, want no team, no campaign and category %q", last, category)
			}
			if m.page.Total != want || len(m.page.Items) != want {
				t.Errorf("the board holds %d items for a count of %d", m.page.Total, want)
			}
			if m.teamName != "" || m.allTime {
				t.Errorf("team name %q and all-time %v were not cleared", m.teamName, m.allTime)
			}
		})
	}
}

func row0(id int64) factory.Work { return factory.Work{ID: id, Category: "active", Title: "work"} }

func TestOverviewCountSaysThatTheTeamFilterWentOnlyWhenThereWasOne(t *testing.T) {
	m, _ := newTwoTeams(t, 42)
	openCount(t, m, 0)
	if m.note != "Showing all teams" {
		t.Errorf("note %q", m.note)
	}
	m, _ = newTwoTeams(t, 0)
	openCount(t, m, 0)
	if m.note != "" {
		t.Errorf("note %q on a board that had no team filter", m.note)
	}
}

func TestEscapeOnTheBoardReturnsToTheOverviewOnTheSameCount(t *testing.T) {
	m, _ := newTwoTeams(t, 42)
	openCount(t, m, 3)
	cmd := m.key("esc", epoch)
	if m.overview == nil || m.overview.selected != 3 || m.overview.counts == nil || m.overviewBack != nil {
		t.Fatalf("Esc did not bring back the Overview on the same row: %+v", m.overview)
	}
	if cmd == nil {
		t.Fatal("the returned Overview did not start a refresh")
	}
	deliver(t, m, cmd, epoch)
	if !strings.Contains(show(m, epoch), "Needs attention") || m.overview.err != nil {
		t.Errorf("the refreshed Overview is wrong:\n%s", show(m, epoch))
	}
	m.key("esc", epoch) // the Overview closes to the board
	if m.overview != nil || m.key("esc", epoch) != nil || m.overview != nil {
		t.Error("a second Esc on the plain board must do nothing")
	}
}

func TestEscapeInADetailViewStillReturnsToTheBoardFirst(t *testing.T) {
	m, _ := newTwoTeams(t, 42)
	openCount(t, m, 2)
	m.key("enter", epoch) // inspect the selected item
	if !m.panes.open[paneDetails] {
		t.Fatal("no detail view")
	}
	m.key("esc", epoch)
	if m.panes.open[paneDetails] || m.overview != nil {
		t.Fatal("Esc in the detail view must return to the board, not to the Overview")
	}
	if m.key("esc", epoch); m.overview == nil {
		t.Error("the next Esc must return to the Overview")
	}
}

func TestOpeningTheOverviewAgainForgetsTheEarlierOne(t *testing.T) {
	m, _ := newTwoTeams(t, 42)
	openCount(t, m, 1)
	m.key("H", epoch)
	if m.overview == nil || m.overview.counts != nil || m.overviewBack != nil {
		t.Fatal("H must open a new Overview and clear the kept one")
	}
	m.key("esc", epoch)
	if m.key("esc", epoch) != nil || m.overview != nil {
		t.Error("Esc on the board went back to an Overview the user had left")
	}
}

func TestALateAnswerCannotReachAReturnedOverview(t *testing.T) {
	m, _ := newTwoTeams(t, 42)
	cmd := m.key("H", epoch)
	first := cmd().(overviewResult)
	m.receiveOverview(first, epoch)
	next := m.key("enter", epoch)
	m.apply(next().(result), epoch)
	m.key("esc", epoch)
	if m.receiveOverview(overviewResult{panel: first.panel, err: context.Canceled}, epoch) != nil || m.overview.err != nil {
		t.Error("an answer for the closed panel reached the returned one")
	}
}
