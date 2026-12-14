package tui

import (
	"errors"
	"strings"
	"testing"
	"time"

	"synth.local/client/internal/factory"
)

func TestTeamsViewGolden(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	now := time.Date(2026, 12, 14, 12, 0, 0, 0, time.UTC)
	yes, no, two, done, scope, closed := true, false, 2, 4, 9, 1
	team := factory.TeamPreset{ID: 3, Name: "Clients", Description: "Terminal and Android clients", Autonomy: &yes, Paused: &no, Members: &two}
	detail := &teamDetail{
		members: []factory.TeamMember{
			{Name: "CB1", Role: "builder", Harness: "Claude Code", Model: "sonnet", Effort: "high"},
			{}, // Nothing reported: every fact is unknown, never a default.
		},
		summary: factory.TeamSummary{
			Campaign:   &factory.TeamCampaign{Done: &done, InScope: &scope, Closed: &closed, BacklogStale: true},
			Supervisor: &factory.TeamSupervisor{Status: "late", ActorID: 1, ActorName: "Sue", CheckedAt: now.Add(-3 * time.Hour), NextCheckAt: now.Add(-30 * time.Minute), Overdue: true},
		},
	}
	for _, tc := range []struct {
		name  string
		panel *teamsPanel
	}{
		{"teams_empty", &teamsPanel{}},
		{"teams_one_team", &teamsPanel{roster: []factory.TeamPreset{team}, details: map[int64]*teamDetail{3: detail}}},
		{"teams_error", &teamsPanel{err: errors.New("Factory HTTP 503")}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			assertGolden(t, tc.name, render(screen{Width: 90, Height: 34, Now: now, teams: tc.panel}))
		})
	}
}

func TestTeamsViewFiltersBoardAndCancelsSupersededRead(t *testing.T) {
	m, api := testModel(t, 0)
	m.width, m.height = 90, 30
	api.roster = []factory.TeamPreset{{ID: 42, Name: "Alpha"}, {ID: 99, Name: "Beta"}}
	sendPage(m, epoch, row(7, "active"))
	firstRead := m.receiveTeamsRoster(m.key("T", epoch)().(teamsResult))
	if firstRead == nil {
		t.Fatal("the highlighted team was not read")
	}
	stale := firstRead().(teamDetailResult)
	secondRead := m.key("j", epoch)
	m.receiveTeamDetail(stale)
	if m.teams.details[42] != nil {
		t.Fatal("a read superseded by a row change was cached")
	}
	m.receiveTeamDetail(secondRead().(teamDetailResult))
	if m.teams.details[99] == nil || !strings.Contains(m.View(), "Beta") {
		t.Fatalf("the current team was not shown:\n%s", m.View())
	}
	api.page = page()
	m.apply(m.key("enter", epoch)().(result), epoch)
	if q := api.queries[len(api.queries)-1]; q.Team != 99 || m.teams != nil {
		t.Fatalf("Enter did not filter the board to the team and close the view: %+v", q)
	}
}
