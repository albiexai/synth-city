package tui

import (
	"errors"
	"strings"
	"testing"
	"time"

	"synth.local/client/internal/factory"
)

// teamsOneTeamScreen is the input of the teams_one_team golden: one team with
// a late Supervisor, a stalled owner and a stale backlog.
func teamsOneTeamScreen() screen {
	now := time.Date(2026, 12, 14, 12, 0, 0, 0, time.UTC)
	yes, no, two, done, scope, closed := true, false, 2, 4, 9, 1
	team := factory.TeamPreset{ID: 3, Name: "Clients", Description: "Terminal and Android clients", Autonomy: &yes, Paused: &no, Members: &two}
	detail := &teamDetail{
		members: []factory.TeamMember{
			{Name: "CB1", Role: "builder", Harness: "Claude Code", Model: "sonnet", Effort: "high"},
			{}, // Nothing reported: every fact is unknown, never a default.
		},
		readAt: now.Add(-3 * time.Minute),
		summary: factory.TeamSummary{
			Attention: factory.AttentionPreview{
				Reasons:     []factory.AttentionReason{{Label: "PR review requested · #3", WorkItemID: 54}, {Label: "Team on hold"}},
				ValidUntil:  now.Add(time.Minute),
				ContextNote: "Work owner stalled",
			},
			Campaign:   &factory.TeamCampaign{Done: &done, InScope: &scope, Closed: &closed, BacklogStale: true},
			Supervisor: &factory.TeamSupervisor{Status: "late", ActorID: 1, ActorName: "Sue", CheckedAt: now.Add(-3 * time.Hour), NextCheckAt: now.Add(-30 * time.Minute), Overdue: true},
		},
	}
	return screen{Width: 90, Height: 40, Now: now, teams: &teamsPanel{readAt: now.Add(-time.Minute), roster: []factory.TeamPreset{team}, details: map[int64]*teamDetail{3: detail}}}
}

func TestTeamsViewGolden(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	one := teamsOneTeamScreen()
	now := one.Now
	for _, tc := range []struct {
		name  string
		panel *teamsPanel
	}{
		{"teams_empty", &teamsPanel{readAt: now.Add(-time.Minute)}},
		{"teams_one_team", one.teams},
		{"teams_error", &teamsPanel{err: errors.New("Factory HTTP 503")}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			assertGolden(t, tc.name, render(screen{Width: 90, Height: 40, Now: now, teams: tc.panel}))
		})
	}
}

func TestTeamsViewFiltersBoardAndCancelsSupersededRead(t *testing.T) {
	m, api := testModel(t, 0)
	m.width, m.height = 90, 30
	api.roster = []factory.TeamPreset{{ID: 42, Name: "Alpha"}, {ID: 99, Name: "Beta"}}
	sendPage(m, epoch, row(7, "active"))
	firstRead := m.receiveTeamsRoster(m.key("T", epoch)().(teamsResult), epoch)
	if firstRead == nil {
		t.Fatal("the highlighted team was not read")
	}
	stale := firstRead().(teamDetailResult)
	secondRead := m.key("j", epoch)
	m.receiveTeamDetail(stale, epoch)
	if m.teams.details[42] != nil {
		t.Fatal("a read superseded by a row change was cached")
	}
	m.receiveTeamDetail(secondRead().(teamDetailResult), epoch)
	if m.teams.details[99] == nil || !strings.Contains(m.view(), "Beta") {
		t.Fatalf("the current team was not shown:\n%s", m.view())
	}
	api.page = page()
	m.apply(m.key("enter", epoch)().(result), epoch)
	if q := api.queries[len(api.queries)-1]; q.Team != 99 || m.teams != nil {
		t.Fatalf("Enter did not filter the board to the team and close the view: %+v", q)
	}
}

func TestTeamsViewShowsAgeOfCachedReads(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	m, api := testModel(t, 0)
	m.width, m.height = 90, 30
	api.roster = []factory.TeamPreset{{ID: 42, Name: "Alpha"}}
	read := m.receiveTeamsRoster(m.key("T", epoch)().(teamsResult), epoch)
	if v := render(m.screen(epoch)); !strings.Contains(v, "observed just now") || !strings.Contains(v, "Reading team details") {
		t.Fatalf("a fresh roster read, and a detail still reading, were not shown:\n%s", v)
	}
	m.receiveTeamDetail(read().(teamDetailResult), epoch)
	later := epoch.Add(3 * time.Minute)
	if v := render(m.screen(later)); strings.Count(v, "observed 3 min ago") != 2 {
		t.Fatalf("the roster and the cached detail should each show their age:\n%s", v)
	}
	// A detail whose reads both failed has no read time: unknown, never "just now".
	failed := &teamDetail{team: 42, cancel: func() {}, membersErr: errors.New("down"), summaryErr: errors.New("down")}
	m.teams.reading = failed
	m.receiveTeamDetail(teamDetailResult{m.teams, failed}, epoch)
	if v := render(m.screen(later)); !strings.Contains(v, "observed unknown") || strings.Count(v, "observed 3 min ago") != 1 {
		t.Fatalf("a detail without a read time must show unknown:\n%s", v)
	}
}

func TestAttentionTextSaysWhatIsKnownAndUnknown(t *testing.T) {
	now := time.Date(2026, 12, 14, 12, 0, 0, 0, time.UTC)
	fresh, expired := now.Add(time.Minute), now.Add(-time.Second)
	reasons := []factory.AttentionReason{{Label: "Team on hold"}}
	for _, tc := range []struct {
		name string
		in   factory.AttentionPreview
		want []string
	}{
		{"known empty", factory.AttentionPreview{Complete: true, ValidUntil: fresh}, []string{"No Director action reported."}},
		{"known empty with a note", factory.AttentionPreview{Complete: true, ValidUntil: fresh, ContextNote: "Work owner stalled"}, []string{"Work owner stalled"}},
		{"stale hides every reason", factory.AttentionPreview{Complete: true, ValidUntil: expired, Reasons: reasons}, []string{"Reasons unknown · observation is stale."}},
		{"no validity window is incomplete, never clear", factory.AttentionPreview{Complete: true, Reasons: reasons}, []string{"Reasons unknown · observation is incomplete."}},
		{"incomplete and empty", factory.AttentionPreview{ValidUntil: fresh}, []string{"Reasons unknown · observation is incomplete."}},
		{"incomplete with reasons", factory.AttentionPreview{ValidUntil: fresh, Reasons: reasons}, []string{"Other reasons unknown · observation is incomplete.", "· Team on hold"}},
	} {
		if got := attentionText(tc.in, now); strings.Join(got, "\n") != strings.Join(tc.want, "\n") {
			t.Errorf("%s: %q, want %q", tc.name, got, tc.want)
		}
	}
}
