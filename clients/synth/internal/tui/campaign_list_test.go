package tui

import (
	"errors"
	"testing"
	"time"

	tea "charm.land/bubbletea/v2"

	"synth.local/client/internal/factory"
)

func listed(id int64, status string) factory.Campaign {
	two, one := 2, 1
	return factory.Campaign{ID: id, TeamName: "Clients", Selector: "milestone:v4.6", Status: status,
		StartedAt: time.Date(2026, 12, 1, 9, 30, 0, 0, time.UTC),
		Merged:    factory.CampaignMeasure{Value: &one}, InScope: factory.CampaignMeasure{Value: &two},
		Source: &factory.CampaignSource{Kind: "live", AsOf: time.Date(2026, 12, 14, 11, 0, 0, 0, time.UTC)}}
}

// campaignsRunningScreen is the input of the campaigns_running golden.
func campaignsRunningScreen() screen {
	now := time.Date(2026, 12, 14, 12, 0, 0, 0, time.UTC)
	return screen{Width: 90, Height: 44, Now: now, campaignList: &campaignListPanel{readAt: now.Add(-time.Minute), total: 1, items: []factory.Campaign{listed(7, "active")}}}
}

func TestCampaignListGolden(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	now := time.Date(2026, 12, 14, 12, 0, 0, 0, time.UTC)
	running := listed(7, "active")
	finished := listed(3, "finished")
	finished.FinishedAt = time.Date(2026, 12, 10, 17, 0, 0, 0, time.UTC)
	finished.Source = &factory.CampaignSource{Kind: "frozen", AsOf: finished.FinishedAt}
	// Nothing is known about this one: no team, no snapshot, no counts.
	unknown := factory.Campaign{ID: 2, Selector: "all open issues", Status: "finished", StartedAt: time.Date(2026, 11, 1, 8, 0, 0, 0, time.UTC),
		Merged: factory.CampaignMeasure{Reason: "not_read_yet"}, InScope: factory.CampaignMeasure{Reason: "future_reason"}}
	for _, tc := range []struct {
		name  string
		panel *campaignListPanel
	}{
		{"campaigns_empty", &campaignListPanel{readAt: now.Add(-time.Minute)}},
		{"campaigns_running", campaignsRunningScreen().campaignList},
		{"campaigns_finished", &campaignListPanel{readAt: now.Add(-3 * time.Minute), total: 3, next: &campaignPos{finished: true, cursor: "older"}, items: []factory.Campaign{running, finished, unknown}}},
		{"campaigns_error", &campaignListPanel{failed: "first", err: errors.New("Factory HTTP 503")}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			assertGolden(t, tc.name, render(screen{Width: 90, Height: 44, Now: now, campaignList: tc.panel}))
		})
	}
}

func campaignPageOf(finishedCount int, next string, items ...factory.Campaign) factory.CampaignPage {
	return factory.CampaignPage{Items: items, NextCursor: next, Finished: finishedCount, Total: 4}
}

func openCampaigns(t *testing.T, api *script) *model {
	t.Helper()
	m, _ := testModel(t, 0)
	m.width, m.height = 90, 30
	m.client = api
	return m
}

func drive(m *model, cmd tea.Cmd) {
	m.receiveCampaignList(cmd().(campaignListResult), epoch)
}

func ids(m *model) []int64 {
	var out []int64
	for _, c := range m.campaignList.items {
		out = append(out, c.ID)
	}
	return out
}

func TestCampaignListPagesLiveBeforeFinishedAndNeverRepeats(t *testing.T) {
	api := &script{listPages: []factory.CampaignPage{
		campaignPageOf(2, "live-2", listed(7, "active")),
		campaignPageOf(2, "", listed(9, "finishing")),
		campaignPageOf(0, "older", listed(8, "finished")),
		campaignPageOf(0, "", listed(6, "finished")),
	}}
	m := openCampaigns(t, api)
	drive(m, m.openCampaignList())
	if got := ids(m); len(got) != 1 || got[0] != 7 || m.campaignList.total != 4 {
		t.Fatalf("first page: %v, total %d", got, m.campaignList.total)
	}
	drive(m, m.key("]", epoch))
	drive(m, m.key("]", epoch))
	drive(m, m.key("]", epoch))
	if got := ids(m); len(got) != 4 || got[1] != 9 || got[2] != 8 || got[3] != 6 || m.campaignList.next != nil {
		t.Fatalf("window after every page: %v", got)
	}
	// The test model is scoped to team 42.
	want := []factory.CampaignQuery{{Team: 42}, {Team: 42, Cursor: "live-2"}, {Finished: true, Team: 42}, {Finished: true, Team: 42, Cursor: "older"}}
	for i, q := range api.listQueries {
		if q != want[i] {
			t.Errorf("request %d: %+v, want %+v", i, q, want[i])
		}
	}

	t.Run("with no live campaigns the first finished page opens at once", func(t *testing.T) {
		api := &script{listPages: []factory.CampaignPage{campaignPageOf(1, ""), campaignPageOf(0, "", listed(4, "finished"))}}
		m := openCampaigns(t, api)
		drive(m, m.openCampaignList())
		if got := ids(m); len(got) != 1 || got[0] != 4 || m.campaignList.next != nil {
			t.Fatalf("%v", got)
		}
	})
	t.Run("a campaign that finishes during paging is listed once", func(t *testing.T) {
		api := &script{listPages: []factory.CampaignPage{
			campaignPageOf(1, "", listed(7, "active")),
			campaignPageOf(0, "", listed(7, "finished"), listed(2, "finished")),
		}}
		m := openCampaigns(t, api)
		drive(m, m.openCampaignList())
		drive(m, m.key("]", epoch))
		if got := ids(m); len(got) != 2 || got[0] != 7 || got[1] != 2 {
			t.Fatalf("%v", got)
		}
	})
	t.Run("the board's team filter scopes the list", func(t *testing.T) {
		api := &script{listPages: []factory.CampaignPage{campaignPageOf(0, "")}}
		m := openCampaigns(t, api)
		m.query.Team = 7
		drive(m, m.key("C", epoch))
		if len(api.listQueries) != 1 || api.listQueries[0].Team != 7 {
			t.Fatalf("%+v", api.listQueries)
		}
	})
}

func TestCampaignListKeepsItsWindowOnFailureAndClearsOnSignIn(t *testing.T) {
	api := &script{listPages: []factory.CampaignPage{campaignPageOf(0, "next", listed(7, "active"))}}
	m := openCampaigns(t, api)
	drive(m, m.openCampaignList())
	api.listErr = errors.New("down")
	drive(m, m.key("]", epoch))
	if p := m.campaignList; len(p.items) != 1 || p.next == nil || p.next.cursor != "next" || p.failed != "next" {
		t.Fatalf("a failed next page lost the window or its cursor: %+v", p)
	}
	drive(m, m.key("r", epoch))
	if p := m.campaignList; len(p.items) != 1 || p.failed != "first" || p.readAt.IsZero() {
		t.Fatalf("a failed refresh must keep the old rows and its read time: %+v", p)
	}
	api.listErr = &factory.HTTPError{Status: 401}
	drive(m, m.key("r", epoch))
	p := m.campaignList
	if len(p.items) != 0 || p.blocked == "" || m.key("r", epoch) != nil {
		t.Fatalf("a 401 must clear the rows and stop further reads: %+v", p)
	}
}
