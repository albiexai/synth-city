package tui

import (
	"errors"
	"strings"
	"testing"

	"synth.local/client/internal/factory"
)

func liveBoard(id int64, status string) factory.CampaignPage {
	return factory.CampaignPage{Total: 8, Finished: 7, Items: []factory.Campaign{
		{TeamID: 42, ID: id, Status: status, Selector: "milestone:April"},
	}}
}

func TestBoardCampaignScope(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	m, api := testModel(t, 0)
	m.width, m.height, m.teamName = 80, 12, "Clients"
	m.query.Sort = "priority"
	live := liveBoard(12, "active")
	api.listPages = []factory.CampaignPage{live, live, live}
	active := row(8, "active")
	active.Title = "Update the release notes"
	api.page = page(active)
	api.page.CampaignSelector = "milestone:April"
	api.page.NextCursor = "next"
	api.page.Total, api.page.Counts["total"], api.page.Counts["active"] = 2, 2, 2
	first := m.begin()
	assertGolden(t, "board_scope_loading", render(m.screen(epoch)))
	m.apply(first().(result), epoch)
	want := factory.Query{Team: 42, Campaign: 12, Category: "all", Sort: "priority"}
	if api.listQueries[0] != (factory.CampaignQuery{Team: 42}) || api.queries[0] != want || m.page.Total != 2 {
		t.Fatal(api.listQueries, api.queries, m.reads[board].err)
	}
	assertGolden(t, "board_campaign", render(m.screen(epoch)))

	m.key("/", epoch)
	m.key("1", epoch)
	m.key("enter", epoch)()
	if api.searchQuery != want || !strings.Contains(m.view(), "April") {
		t.Fatalf("issue search left the campaign: %+v", api.searchQuery)
	}
	m.key("esc", epoch)
	late := m.key("]", epoch)().(result)
	if api.queries[1].Cursor != "next" || api.queries[1].Campaign != 12 {
		t.Fatal(api.queries[1])
	}
	m.events.Add("first campaign")
	api.page = page(row(9, "finished"), active)
	api.page.NextCursor = "older"
	api.page.Total, api.page.Counts["total"], api.page.Counts["finished"] = 101, 101, 100
	m.apply(m.key("w", epoch)().(result), epoch)
	m.apply(late, epoch)
	want.Campaign = 0
	if api.queries[2] != want || m.page.Total != 101 || m.page.Counts["finished"] != 100 ||
		m.selected.work.ID != 9 || len(m.pages) != 0 || len(m.events.Entries()) != 0 || len(api.listQueries) != 2 {
		t.Fatal("all-time scope reused the campaign read or its history")
	}
	assertGolden(t, "board_all_time", render(m.screen(epoch)))
	api.page = page(active)
	api.page.CampaignSelector = "milestone:April"
	m.apply(m.key("w", epoch)().(result), epoch)
	want.Campaign = 12
	if api.queries[3] != want || m.page.Total != 1 || m.selected.work.ID != 8 {
		t.Fatal("could not restore the current campaign")
	}
	api.listPages = []factory.CampaignPage{live}
	api.page = page(row(15, "attention"))
	api.page.CampaignSelector = "milestone:April"
	m.apply(m.key("c", epoch)().(result), epoch)
	want.Category = "attention"
	if api.queries[4] != want {
		t.Fatal("category change lost campaign scope")
	}
}

func TestBoardWithoutCampaignTracksChanges(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	m, api := testModel(t, 0)
	m.width, m.height = 80, 12
	api.listPages = []factory.CampaignPage{{Total: 3, Finished: 3}, liveBoard(7, "finishing"), liveBoard(8, "active")}
	api.page = page(row(1, "finished"))
	api.page.NextCursor = "past"
	api.page.Total, api.page.Counts["total"], api.page.Counts["finished"] = 3, 3, 3
	m.apply(m.begin()().(result), epoch)
	if api.queries[0].Campaign != 0 || m.page.Total != 3 || !strings.Contains(m.view(), "No active campaign") {
		t.Fatal(m.view())
	}
	assertGolden(t, "board_no_campaign", render(m.screen(epoch)))
	for i, id := range []int64{7, 8} {
		api.page = page(row(id, "active"))
		api.page.CampaignSelector, api.page.NextCursor = "milestone:April", "old"
		m.apply(m.key("]", epoch)().(result), epoch)
		q := api.queries[i+1]
		if q.Campaign != id || q.Cursor != "" || len(m.pages) != 0 || m.selected.work.ID != id {
			t.Fatalf("new campaign inherited an old cursor or selection: %+v", q)
		}
	}
	api.listErr = errors.New("offline")
	m.apply(m.key("r", epoch)().(result), epoch)
	if len(api.queries) != 3 || !strings.Contains(m.view(), "Disconnected") || !strings.Contains(m.view(), "April") {
		t.Fatal("the last confirmed page must stay labelled during an outage")
	}
}

func TestFreezeDuringCampaignDiscovery(t *testing.T) {
	m, api := testModel(t, 0)
	pending := m.begin()
	m.key(" ", epoch)
	m.key("/", epoch)
	m.apply(pending().(result), epoch)
	if m.search != nil || len(api.queries) != 0 || len(api.listQueries) != 0 {
		t.Fatal("cancellation must not allow an unscoped search or work read")
	}
	api.page = page()
	m.apply(m.key(" ", epoch)().(result), epoch)
	if len(api.listQueries) != 1 || len(api.queries) != 1 {
		t.Fatal("resume did not check the team campaign before reading work")
	}
}

func TestBoardUnconfirmedCampaign(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	m, api := testModel(t, 0)
	m.width, m.height = 80, 12
	other := liveBoard(1, "active")
	other.Items[0].TeamID = 99
	api.listPages = []factory.CampaignPage{
		other, liveBoard(1, "unknown"), {Total: 2, Items: []factory.Campaign{listed(1, "active"), listed(2, "active")}},
		{Total: 1, NextCursor: "missing"}, liveBoard(7, "active"),
	}
	for range 4 {
		m.apply(m.key("r", epoch)().(result), epoch)
		if len(api.queries) != 0 || m.page.Counts != nil || m.reads[board].err == nil {
			t.Fatal("ambiguous discovery must not request all-time rows")
		}
	}
	api.page = page(row(1, "active"))
	api.page.CampaignSelector = "label:different"
	m.apply(m.key("r", epoch)().(result), epoch)
	if m.page.Counts != nil || m.reads[board].err == nil {
		t.Fatal("mismatched selector accepted")
	}
	assertGolden(t, "board_scope_error", render(m.screen(epoch)))
	api.page = page(row(3, "queued"))
	m.apply(m.key("w", epoch)().(result), epoch)
	if len(api.queries) != 2 || api.queries[1].Campaign != 0 || m.selected.work.ID != 3 {
		t.Fatal("explicit all-time selection is unavailable")
	}
}
