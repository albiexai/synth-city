package tui

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"
	"time"

	"charm.land/lipgloss/v2"

	"synth.local/client/internal/factory"
)

// campaignPageScreen is one campaign, read four seconds ago. Times are UTC, so goldens hold.
func campaignPageScreen(t *testing.T, w, h int) screen {
	t.Helper()
	local := time.Local
	time.Local = time.UTC
	t.Cleanup(func() { time.Local = local })
	start := time.Date(2026, 12, 23, 23, 49, 0, 0, time.UTC)
	now := start.Add(9*time.Hour + 30*time.Minute)
	row := factory.CampaignProgress{Team: factory.Team{ID: 1, Name: "release-team"}, Status: "active", Selector: "milestone:v4.7",
		Done: 27, UnderWay: 5, Queued: 11, ToDo: 143, InScope: 175, Closed: 17, BacklogKnown: true, StartedAt: start, AsOf: now}
	row.ID = 7
	for i, title := range []string{"[SI-A5b] Browser Mail follows the session", "[SI-A13a] Vite marks a browser on another computer",
		"[CV-R3] Screen classifier for chat", "fix(dispatch): keep the workspace when the tmux launch times out",
		"[DP-D4b2] Read and store pull outcomes", "Show Mail recovery guidance in the compact team row", "Plans: leave out finished plans",
		"[DP-D7c2] Show failed unstarted reservations", "[SI-C0b2] Test the least caller", "[DP-D9] One reader", "[SI-B2] Upgrade notes"} {
		row.Next = append(row.Next, factory.QueuedIssue{Position: int64(i + 1), Number: int64(2634 + 3*i), Title: title})
	}
	item := func(owner, reason string, issue, pr int64, title string) factory.Work {
		return factory.Work{Owner: owner + " builder", Reason: reason, IssueNumber: issue, PR: pr, Title: title, Category: "active"}
	}
	work := []factory.Work{
		item("B1", "changes_requested", 2633, 2858, "[SI-A5a] Terminals follow the session"),
		item("B3", "checks_running", 2632, 2863, "[SI-A4a] The one-time code: issue and redeem"),
		item("B4", "work_assigned", 2680, 0, "[DP-C3a] One partition and one membership rule"),
		item("B2", "checks_running", 2695, 2853, "[DP-D7b] Decide what existing items had started"),
		item("B5", "independent_acceptance_required", 2797, 2861, "CI: use the test selection in the backend workflow, with a fuller name"),
	}
	return screen{Width: w, Height: h, Host: "main factory", Now: now, campaigns: &campaignPanel{rows: []factory.CampaignProgress{row},
		lastGood: now.Add(-4 * time.Second), work: work, workTotal: 5, workOf: 7, workRead: now.Add(-4 * time.Second)}}
}

// workLists is a factory that has one page of work for each category.
type workLists struct {
	*script
	pages map[string]factory.Page
	err   error
}

func (l *workLists) List(_ context.Context, q factory.Query) (factory.Page, error) {
	l.queries = append(l.queries, q)
	return l.pages[q.Category], l.err
}

func TestCampaignPageReadsTheActiveAndReviewListsOfTheCampaign(t *testing.T) {
	m, c := testModel(t, 0)
	work := func(n int64, title string) factory.Page {
		return factory.Page{Total: 1, Items: []factory.Work{{IssueNumber: n, Title: title, Category: "active"}}}
	}
	lists := &workLists{script: c, pages: map[string]factory.Page{"active": work(11, "Built now"), "review": work(12, "In review")}}
	m.client = lists
	row := factory.CampaignProgress{Team: factory.Team{ID: 1}, ID: 7, Status: "active", Done: 27, BacklogKnown: true,
		Next: []factory.QueuedIssue{{Position: 1, Number: 13, Title: "Waits"}}}
	now := epoch
	read := func(key string) string {
		c.progress = []factory.CampaignProgress{row}
		m.receiveCampaigns(m.key(key, now)().(campaignResult), now)
		return renderCampaigns(screen{Width: 120, Height: 30, Now: now.Add(time.Minute), campaigns: m.campaigns}, false)
	}
	has := func(v string, want, avoid []string) {
		t.Helper()
		for _, text := range want {
			if !strings.Contains(v, text) {
				t.Errorf("missing %q:\n%s", text, v)
			}
		}
		for _, text := range avoid {
			if strings.Contains(v, text) {
				t.Errorf("unexpected %q:\n%s", text, v)
			}
		}
	}
	has(read("p"), []string{"Under way · 2", "#11  Built now", "#12  In review", "Next · 1", "#13  Waits"}, []string{"Could not read"})
	if want := []factory.Query{{Campaign: 7, Category: "active"}, {Campaign: 7, Category: "review"}}; !reflect.DeepEqual(c.queries, want) {
		t.Errorf("queries %+v", c.queries)
	}
	// A failed list keeps the summary, the other pane and its own old rows.
	now, lists.err = epoch.Add(time.Minute), errors.New("list timed out")
	has(read("r"), []string{"Could not read the work list · read 2 min ago", "list timed out", "Built now", "#13  Waits", "of 27 issues", "● Live"}, nil)
	// The rows of one campaign are never shown for another.
	row.ID = 8
	has(read("r"), []string{"Could not read the work list", "list timed out"}, []string{"Built now", "Under way ·", "read 2 min ago"})
	// An older answer names neither, so neither pane is there and nothing is read for it.
	row.ID, row.Next, lists.err, c.queries = 0, nil, nil, nil
	has(read("r"), []string{"of 27 issues"}, []string{"Under way ·", "╭ Under way", "Next"})
	if len(c.queries) != 0 {
		t.Errorf("read without a campaign id: %+v", c.queries)
	}
	// Empty lists are known to be empty.
	row.ID, row.Next, lists.pages = 9, []factory.QueuedIssue{}, nil
	has(read("r"), []string{"Under way · 0", "No work is under way.", "Next · 0", "Nothing is queued."}, nil)
}

// The word for an item comes from the controller's reason code. A code with no word keeps the controller's sentence.
func TestCampaignPageWordsOnlyWhatTheControllerStates(t *testing.T) {
	for reason, want := range map[string][2]string{
		"changes_requested":           {"changes", "Changes asked in review"},
		"checks_running":              {"checks", "Checks running"},
		"checks_failing":              {"checks", "A check failed"},
		"required_check_unsuccessful": {"checks", "Checks not passed yet"},
		"work_assigned":               {"building", "Building"},
		"pr_draft":                    {"draft", "The PR is a draft"},
		"verifier_acceptance_missing": {"review", "Waiting for review"},
		"owner_ack_required":          {"active", "Said by the controller"},
	} {
		s := campaignPageScreen(t, 120, 30)
		s.campaigns.work = []factory.Work{{Owner: "B7 builder", IssueNumber: 5, Title: "Item", Category: "active", Reason: reason, Waiting: "Said by the controller"}}
		s.campaigns.workTotal = 1
		if v := render(s); !strings.Contains(v, "B7  #5  Item") || !strings.Contains(v, want[1]+" · no PR yet") {
			t.Errorf("%s wide:\n%s", reason, v)
		}
		s.Width = 80
		if v := render(s); !strings.Contains(v, fmt.Sprintf("B7  %-8s  Item", want[0])) {
			t.Errorf("%s narrow:\n%s", reason, v)
		}
	}
}

// Progress comes first, then Under way, then Next. A cut list counts what it left out.
func TestCampaignPageCutsListsAndKeepsTheOrderOfImportance(t *testing.T) {
	for _, tc := range []struct {
		w, h, total int
		want, avoid []string
	}{
		{80, 24, 5, []string{"Under way · 5", "Next · 11", "+ 6 more"}, nil},
		{80, 24, 60, []string{"Under way · 60", "+ 55 more"}, nil},
		{80, 13, 5, []string{"Under way · 5", "+ 4 more"}, []string{"Next"}},
		{80, 11, 5, []string{"Progress"}, []string{"Under way", "Next"}}, // two rows are too few for a pane
		{120, 16, 5, []string{"#2633", "Changes asked in review", "#2632", "Checks running", "+ 3 more", "+ 7 more"}, []string{"#2680"}},
	} {
		s := campaignPageScreen(t, tc.w, tc.h)
		s.campaigns.workTotal = tc.total
		v := render(s)
		for _, text := range tc.want {
			if !strings.Contains(v, text) {
				t.Errorf("%dx%d: missing %q:\n%s", tc.w, tc.h, text, v)
			}
		}
		for _, text := range tc.avoid {
			if strings.Contains(v, text) {
				t.Errorf("%dx%d: unexpected %q:\n%s", tc.w, tc.h, text, v)
			}
		}
	}
}

func TestCampaignPageShowsTheFrozenStateAndTheTeamNameAndWakesForItsAge(t *testing.T) {
	m, c := testModel(t, 0)
	m.teamName, m.width, m.height = "clients team", 120, 30
	c.progress = []factory.CampaignProgress{{Team: factory.Team{ID: 42, Name: "Team #42"}, Status: "active"}}
	m.receiveCampaigns(m.key("p", epoch)().(campaignResult), epoch)
	if v := m.view(); !strings.Contains(v, "clients team") {
		t.Errorf("no team name:\n%s", v)
	}
	if m.schedule(epoch); m.wakeAt.IsZero() || m.wakeAt.After(epoch.Add(time.Second)) {
		t.Errorf("wakes at %v, not when the age changes", m.wakeAt.Sub(epoch))
	}
	m.frozen = true
	if v := m.view(); !strings.Contains(v, "Frozen · read") || strings.Contains(v, "● Live") {
		t.Errorf("not shown as frozen:\n%s", v)
	}
}

func TestCampaignPageNeverShowsAnotherTeamsPageForATeamItCannotRead(t *testing.T) {
	m, c := testModel(t, 0)
	m.width, m.height = 120, 30
	c.progress = []factory.CampaignProgress{{Team: factory.Team{ID: 1, Name: "first-team"}, Status: "active", Done: 27, BacklogKnown: true}}
	m.receiveCampaigns(m.key("p", epoch)().(campaignResult), epoch)
	c.progress = []factory.CampaignProgress{{Team: factory.Team{ID: 2, Name: "second-team"}, Err: errors.New("summary timed out")}}
	m.receiveCampaigns(m.key("r", epoch)().(campaignResult), epoch)
	if v := m.view(); !strings.Contains(v, "second-team") || !strings.Contains(v, "summary timed out") || strings.Contains(v, "of 27 issues") {
		t.Errorf("the team that cannot be read is not in the list:\n%s", v)
	}
}

func TestCampaignPageGoldens(t *testing.T) {
	for _, size := range [][2]int{{120, 36}, {80, 24}, {48, 24}} {
		name := fmt.Sprintf("campaign_page_%d", size[0])
		s := campaignPageScreen(t, size[0], size[1])
		t.Run(name, func(t *testing.T) { assertGolden(t, name, render(s)) })
		for _, mode := range []string{"dark", "light"} {
			t.Run(name+"_"+mode, func(t *testing.T) {
				withColour(t, mode == "dark")
				assertColourGolden(t, name+"_"+mode, render(s))
			})
		}
	}
}

// The approved picture has no held items, so their line has its own golden.
func TestCampaignPageNamesTheItemsOutsideTheOtherGroups(t *testing.T) {
	s := campaignPageScreen(t, 48, 24)
	s.campaigns.rows[0].InScope += 3
	assertGolden(t, "campaign_page_held_48", render(s))
}

func TestCampaignPageSaysWhyThereIsNoFinishDay(t *testing.T) {
	if v := render(campaignPageScreen(t, 100, 20)); !strings.Contains(v, "At this pace: Sat 26 Dec") {
		t.Fatalf("no finish day:\n%s", v)
	}
	nothingLeft := func(r *factory.CampaignProgress) { r.UnderWay, r.Queued, r.ToDo, r.InScope = 0, 0, 0, r.Done }
	for _, tc := range []struct {
		change func(*factory.CampaignProgress)
		want   string
	}{
		{func(r *factory.CampaignProgress) { r.Done = 4 }, "No date yet: fewer than 5 deliveries"},
		{func(r *factory.CampaignProgress) { r.Done = 0 }, "No date yet: fewer than 5 deliveries"},
		{func(r *factory.CampaignProgress) { nothingLeft(r); r.BacklogKnown = false }, "No date: the backlog is unknown"},
		{func(r *factory.CampaignProgress) { r.BacklogStale = true }, "No date: the backlog reading is old"},
		{func(r *factory.CampaignProgress) { r.StartedAt = time.Time{} }, "No date: the start time is unknown"},
		{func(r *factory.CampaignProgress) { nothingLeft(r); r.Done, r.InScope = 0, 0 }, "No date: no issues in scope"},
		{nothingLeft, "No work remaining"},
		// Items that are in scope and in no group are still unfinished.
		{func(r *factory.CampaignProgress) { nothingLeft(r); r.InScope += 3; r.StartedAt = time.Time{} }, "No date: the start time is unknown"},
	} {
		s := campaignPageScreen(t, 100, 20)
		tc.change(&s.campaigns.rows[0])
		v := render(s)
		if !strings.Contains(v, tc.want) || strings.Contains(v, "At this pace") {
			t.Errorf("want %q and no day:\n%s", tc.want, v)
		}
		if tc.want != "No work remaining" && strings.Contains(v, "No work remaining") {
			t.Errorf("claimed no work remaining:\n%s", v)
		}
	}
}

func TestCampaignPageGroupsAddUpAndMissingFieldsStayHidden(t *testing.T) {
	for _, tc := range []struct {
		name        string
		change      func(*factory.CampaignProgress)
		want, avoid []string
	}{
		{"all groups", func(r *factory.CampaignProgress) { r.Attention, r.InScope = 2, 180 },
			// 27 + 5 + 2 + 11 + 132 + 3 = 180.
			[]string{"of 180 issues", "█ 27 delivered", "▓ 5 under way", "! 2 need you", "▒ 11 queued", "░ 132 not started", "· 3 on hold, split or waiting", "17 closed without delivery, not counted"}, nil},
		{"older answer", func(r *factory.CampaignProgress) { r.Selector, r.InScope, r.Closed = "", 0, 0 },
			[]string{"of 175 issues", "active"}, []string{"closed without", "Milestone", "v4.7", "on hold", "need you"}},
		{"unknown backlog", func(r *factory.CampaignProgress) { r.BacklogKnown, r.ToDo, r.InScope = false, 11, 0 },
			[]string{"27 done", "▒ 11 queued", "backlog unknown"}, []string{"%", "not started", "of 43"}},
		{"old backlog", func(r *factory.CampaignProgress) { r.BacklogStale = true },
			[]string{"15%", "backlog reading is old"}, nil},
	} {
		s := campaignPageScreen(t, 120, 20)
		tc.change(&s.campaigns.rows[0])
		v := render(s)
		for _, text := range tc.want {
			if !strings.Contains(v, text) {
				t.Errorf("%s: missing %q:\n%s", tc.name, text, v)
			}
		}
		for _, text := range tc.avoid {
			if strings.Contains(v, text) {
				t.Errorf("%s: unexpected %q:\n%s", tc.name, text, v)
			}
		}
	}
}

func TestCampaignPageFitsEverySizeAndNeutralizesText(t *testing.T) {
	hostile := "\x1b[2J\n\u202e" + strings.Repeat("界", 60)
	s := campaignPageScreen(t, 0, 0)
	s.Host, s.campaigns.name = hostile, hostile
	s.campaigns.team = 1
	s.campaigns.err = errors.New(hostile)
	s.campaigns.rows[0].Selector = "milestone:" + hostile
	s.campaigns.workErr = errors.New(hostile)
	s.campaigns.work[0].Title, s.campaigns.work[0].Owner, s.campaigns.work[0].Reason, s.campaigns.work[0].Waiting = hostile, hostile, "", hostile
	s.campaigns.rows[0].Next[0].Title = hostile
	for w := 20; w <= 200; w++ {
		for h := 5; h <= 60; h++ {
			s.Width, s.Height = w, h
			v := render(s)
			if strings.ContainsAny(v, "\x1b\u202e") || strings.Count(v, "\n") >= h {
				t.Fatalf("invalid frame at %dx%d: %q", w, h, v)
			}
			for line := range strings.SplitSeq(v, "\n") {
				if lipgloss.Width(line) > w {
					t.Fatalf("line overflow at %dx%d: %q", w, h, line)
				}
			}
		}
	}
}

func TestCampaignPageKeepsTheLastReadingWhenTheSummaryReadFails(t *testing.T) {
	m, c := testModel(t, 0)
	good := factory.CampaignProgress{Team: factory.Team{ID: 1, Name: "release-team"}, Status: "active", Done: 27, BacklogKnown: true}
	c.progress = []factory.CampaignProgress{good}
	m.receiveCampaigns(m.key("p", epoch)().(campaignResult), epoch)
	c.progress = []factory.CampaignProgress{{Team: good.Team, Err: errors.New("summary timed out")}}
	m.receiveCampaigns(m.key("r", epoch)().(campaignResult), epoch.Add(time.Minute))
	v := renderCampaigns(screen{Width: 100, Height: 20, Now: epoch.Add(2 * time.Minute), campaigns: m.campaigns}, false)
	for _, want := range []string{"Cached · read 2 min ago", "Refresh failed: summary timed out", "of 27 issues"} {
		if !strings.Contains(v, want) {
			t.Errorf("missing %q:\n%s", want, v)
		}
	}
}

// A null total says the controller cannot count it. An older answer has no total.
func TestCampaignPageShowsNoTotalThatTheControllerCannotCount(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	for total, known := range map[string]bool{`"in_scope_count":null,`: false, "": true} {
		server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Path != "/api/v1/agent-teams/presets/1/summary" {
				http.NotFound(w, r)
				return
			}
			io.WriteString(w, `{"preset_id":1,"campaign":{"campaign_status":"active",`+total+`"done_count":27,"under_way_count":0,"attention_count":0,"queued_count":0,"not_started_count":0,"backlog_state":"available"}}`)
		}))
		defer server.Close()
		c, err := factory.New(server.URL)
		if err != nil {
			t.Fatal(err)
		}
		rows, err := c.Campaigns(t.Context(), 1)
		if err != nil || len(rows) != 1 || rows[0].Err != nil {
			t.Fatalf("Campaigns: %+v, %v", rows, err)
		}
		v := render(screen{Width: 100, Height: 20, Now: epoch, campaigns: &campaignPanel{rows: rows, lastGood: epoch}})
		for _, claim := range []string{"100%", "No work remaining"} {
			if strings.Contains(v, claim) != known {
				t.Errorf("total %q: %q shown is not %v:\n%s", total, claim, known, v)
			}
		}
	}
}
