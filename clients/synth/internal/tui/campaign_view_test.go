package tui

import (
	"errors"
	"strings"
	"testing"
	"time"

	"charm.land/lipgloss/v2"

	"synth.local/client/internal/factory"
)

func TestProgressChartAndElapsedHours(t *testing.T) {
	start := time.Date(2026, 11, 30, 10, 55, 0, 0, time.UTC)
	row := factory.CampaignProgress{Done: 2, UnderWay: 1, ToDo: 4, Attention: 1, BacklogKnown: true,
		StartedAt: start, AsOf: start.Add(49*time.Hour + 30*time.Minute)}
	chart := campaignBar(row, false, 25) // 15 cells after the label and gap
	if !strings.HasSuffix(chart, "25% done") || !(strings.Count(chart, "█") == 4 && strings.Count(chart, "▓") == 2 && strings.Count(chart, "░") == 7 && strings.Count(chart, "!") == 2) {
		t.Fatal(chart)
	}
	if got := campaignTiming(row); got != "Started 2026-11-30 10:55 UTC · 49.5 h elapsed" {
		t.Fatal(got)
	}
	row.BacklogKnown = false
	if bar := campaignBar(row, false, 40); strings.Contains(bar, "%") || !strings.Contains(bar, "known only") {
		t.Fatalf("unknown denominator presented as complete: %q", bar)
	}
	row.AsOf = start.Add(-time.Hour)
	if !strings.Contains(campaignTiming(row), "elapsed unavailable") {
		t.Fatal("displayed negative elapsed time")
	}
	if bar := campaignBar(factory.CampaignProgress{BacklogKnown: true}, false, 40); bar != "" {
		t.Fatalf("zero items: %s", bar)
	}
}

func TestCampaignFinishEstimateUsesAllUnfinishedWork(t *testing.T) {
	start := time.Date(2026, 12, 1, 23, 30, 0, 0, time.UTC)
	row := factory.CampaignProgress{StartedAt: start, AsOf: start.Add(3 * time.Hour), Done: 6, UnderWay: 1, ToDo: 2, Attention: 1, BacklogKnown: true}
	localFinish := time.Date(2026, 12, 2, 4, 30, 0, 0, time.UTC).Local().Format("2006-01-02 15:04 MST")
	if got := campaignETA(row); got != "Est. finish: "+localFinish+" · ~2.0 h left at average pace" {
		t.Fatal(got)
	}
	for _, tc := range []struct {
		change func(*factory.CampaignProgress)
		want   string
	}{
		{func(r *factory.CampaignProgress) { r.BacklogKnown = false }, "backlog unknown"},
		{func(r *factory.CampaignProgress) { r.BacklogStale = true }, "waiting for a fresh backlog"},
		{func(r *factory.CampaignProgress) { r.Done = 0 }, "waiting for a first completion"},
		{func(r *factory.CampaignProgress) { r.StartedAt = time.Time{} }, "campaign timing unavailable"},
		{func(r *factory.CampaignProgress) { r.StartedAt = r.AsOf }, "campaign timing unavailable"},
		{func(r *factory.CampaignProgress) { r.UnderWay, r.ToDo, r.Attention = 0, 0, 0 }, "no work remaining"},
		{func(r *factory.CampaignProgress) { r.Done, r.UnderWay, r.ToDo, r.Attention = 0, 0, 0, 0 }, "no scoped items"},
	} {
		r := row
		tc.change(&r)
		if got := campaignETA(r); got != "Est. finish: "+tc.want {
			t.Errorf("got %q, want reason %q", got, tc.want)
		}
	}
}

func TestCampaignLedgerAttributesCountsAndQualifiesRemainingWork(t *testing.T) {
	s := screen{Width: 96, Height: 20, campaigns: &campaignPanel{rows: []factory.CampaignProgress{
		{Team: factory.Team{ID: 1, Name: "Release"}, Name: "Cutover", Status: "active", Done: 19, UnderWay: 2, ToDo: 6, BacklogKnown: true},
		{Team: factory.Team{ID: 2, Name: "Docs"}, Status: "finishing", Done: 13, UnderWay: 1, ToDo: 4, BacklogKnown: true, BacklogStale: true},
		{Team: factory.Team{ID: 3, Name: "Build"}, Status: "observed", Done: 11, UnderWay: 0, ToDo: 0, Attention: 2},
		{Team: factory.Team{ID: 4, Name: "Infra"}, Err: errors.New("summary timed out")},
	}}}
	v := renderCampaignRows(s, false)
	for _, want := range []string{
		"All teams", "active", "Cutover", "Release (#1)", "19 done", "2 under way", "6 to do", "backlog known",
		"finishing", "Docs (#2)", "13 done", "1 under way", "4 to do", "backlog stale",
		"observed", "Build (#3)", "11 done", "0 under way", "0+ to do", "2 need attention", "backlog unknown", "queued only",
		"Unavailable", "Infra (#4)", "summary timed out",
	} {
		if !strings.Contains(v, want) {
			t.Errorf("missing %q in:\n%s", want, v)
		}
	}
	if strings.Contains(v, "0 done") || strings.Contains(v, "No active campaigns") {
		t.Fatalf("unavailable summary shown as empty:\n%s", v)
	}
}

func TestCampaignLedgerSeparatesLoadingEmptyAndFailedReads(t *testing.T) {
	at := time.Date(2026, 8, 24, 8, 43, 0, 0, time.UTC)
	err := errors.New("team roster offline")
	for _, tc := range []struct {
		panel campaignPanel
		want  []string
		avoid string
	}{
		{campaignPanel{cancel: func() {}}, []string{"Reading campaigns…"}, "No active"},
		{campaignPanel{lastGood: at}, []string{"No active campaigns.", "2026-08-24 08:43"}, "failed"},
		{campaignPanel{err: err}, []string{"Refresh failed: team roster offline"}, "No active"},
		{campaignPanel{lastGood: at, err: err, rows: []factory.CampaignProgress{{Status: "active", Done: 42, BacklogKnown: true}, {Status: "active"}}}, []string{"42 done", "Refresh failed: team roster offline", "2026-08-24 08:43"}, "No active"},
	} {
		tc.panel.team = 91
		v := renderCampaignRows(screen{Width: 80, Height: 10, campaigns: &tc.panel}, false)
		for _, text := range append(tc.want, "Team #91") {
			if !strings.Contains(v, text) {
				t.Errorf("missing %q in:\n%s", text, v)
			}
		}
		if strings.Contains(v, tc.avoid) {
			t.Errorf("unexpected %q in:\n%s", tc.avoid, v)
		}
	}
}

func TestCampaignEndShowsFinalTeamAndWrapsCountsInsteadOfDroppingThem(t *testing.T) {
	s := screen{Width: 19, Height: 7, campaigns: &campaignPanel{offset: 8, rows: []factory.CampaignProgress{
		{Team: factory.Team{ID: 1, Name: "Previous"}, Status: "active"},
		{Team: factory.Team{ID: 2, Name: "Final"}, Status: "observed", Done: 12345, UnderWay: 678, ToDo: 994, Attention: 55},
	}}}
	v := renderCampaignRows(s, false)
	for _, want := range []string{"Final", "12345 done", "678 under way", "994+ to do", "55 need attention", "backlog unknown", "queued only"} {
		if !strings.Contains(v, want) {
			t.Errorf("last campaign missing %q in clipped view:\n%s", want, v)
		}
	}
	if strings.Contains(v, "Previous") {
		t.Fatalf("End did not reach the last team:\n%s", v)
	}

	s.campaigns.rows[1].Name = "\x1b[2J\n\u202e" + strings.Repeat("界", 100)
	for _, size := range [][2]int{{0, 4}, {8, 0}, {1, 1}, {3, 2}, {12, 3}, {21, 6}, {80, 14}} {
		s.Width, s.Height = size[0], size[1]
		v := renderCampaignRows(s, false)
		if s.Width == 0 || s.Height == 0 {
			if v != "" {
				t.Fatalf("nonempty frame at %v: %q", size, v)
			}
			continue
		}
		if strings.ContainsAny(v, "\x1b\u202e") || strings.Count(v, "\n") >= s.Height {
			t.Fatalf("invalid frame at %v: %q", size, v)
		}
		for _, line := range strings.Split(v, "\n") {
			if lipgloss.Width(line) > s.Width {
				t.Fatalf("line overflow at %v: %q", size, line)
			}
		}
	}
}
