package tui

import (
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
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
	return screen{Width: w, Height: h, Host: "main factory", Now: now,
		campaigns: &campaignPanel{rows: []factory.CampaignProgress{row}, lastGood: now.Add(-4 * time.Second)}}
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
