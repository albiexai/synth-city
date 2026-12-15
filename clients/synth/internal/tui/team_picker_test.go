package tui

import (
	"errors"
	"strings"
	"testing"

	"synth.local/client/internal/factory"
)

func TestTeamFilterScopesBoardAndResetsHistory(t *testing.T) {
	m, api := testModel(t, 0)
	api.teams = []factory.Team{{ID: 42, Name: "Alpha"}, {ID: 99, Name: "Beta"}}
	m.width, m.height = 80, 24
	m.query.Category = "active"
	m.allTime = true
	m.query.Cursor = "old-team-cursor"
	m.pages = []bookmark{{}}
	sendPage(m, epoch, row(7, "active"))
	m.attention = m.selected
	m.events.Add("old team's change")
	obsolete := m.start(board)().(result)
	m.receiveTeams(m.key("t", epoch)().(teamResult))
	if !strings.Contains(m.View(), "> Alpha (#42)") {
		t.Fatalf("initial team not selected:\n%s", m.View())
	}
	m.key("j", epoch)
	request := m.key("enter", epoch)
	m.apply(obsolete, epoch)
	if m.selected.work.ID != 0 || len(m.events.Entries()) != 0 || m.attention.work.ID != 0 || len(m.pages) != 0 {
		t.Fatal("previous team's selection or history survived switch")
	}
	api.listPages = []factory.CampaignPage{{Total: 1, Items: []factory.Campaign{
		{TeamID: 99, ID: 11, Selector: "label:mobile", Status: "active"},
	}}}
	api.page = page()
	api.page.CampaignSelector = "label:mobile"
	m.apply(request().(result), epoch)
	if q := api.queries[len(api.queries)-1]; q.Team != 99 || q.Campaign != 11 || q.Cursor != "" || q.Category != "active" {
		t.Fatalf("incorrect scoped request: %+v", q)
	}
	if v := m.View(); !strings.Contains(v, "Team: Beta (#99)") || !strings.Contains(v, "No work matches") {
		t.Fatalf("empty team not identified:\n%s", v)
	}
	m.receiveTeams(m.key("t", epoch)().(teamResult))
	m.key("home", epoch)
	m.apply(m.key("enter", epoch)().(result), epoch)
	if q := api.queries[len(api.queries)-1]; q.Team != 0 || q.Campaign != 0 || q.Category != "active" {
		t.Fatalf("incorrect unfiltered request: %+v", q)
	}
	if len(api.listQueries) != 1 || m.key("w", epoch) != nil || m.screen(epoch).BoardScope != "" {
		t.Fatal("All teams must not inherit campaign scope")
	}
}

func TestTeamPickerCancelAndRosterFailure(t *testing.T) {
	m, _ := testModel(t, 0)
	m.width, m.height = 60, 12
	stale := m.key("t", epoch)().(teamResult)
	m.key("esc", epoch)
	current := m.key("t", epoch)().(teamResult)
	m.receiveTeams(stale)
	if m.picker.cancel == nil {
		t.Fatal("stale roster accepted")
	}
	current.err = errors.New("unavailable")
	m.receiveTeams(current)
	if v := m.View(); !strings.Contains(v, "Could not load teams") || !strings.Contains(v, "All teams") {
		t.Fatalf("no error or unfilter option:\n%s", v)
	}
	m.key("esc", epoch)
	if m.query.Team != 42 || len(m.page.Items) != 0 {
		t.Fatal("cancel changed scope")
	}
}
