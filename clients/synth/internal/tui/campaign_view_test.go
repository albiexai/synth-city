package tui

import (
	"errors"
	"strings"
	"testing"
	"time"

	"charm.land/lipgloss/v2"

	"synth.local/client/internal/factory"
)

func TestCampaignStatesSeparateLoadingEmptyAndFailedReads(t *testing.T) {
	at := time.Date(2026, 8, 24, 8, 43, 0, 0, time.UTC)
	err := errors.New("team roster offline")
	unread := []factory.CampaignProgress{{Team: factory.Team{ID: 91, Name: "Team #91"}, Err: errors.New("summary timed out")}}
	for _, tc := range []struct {
		panel campaignPanel
		want  []string
		avoid string
	}{
		{campaignPanel{cancel: func() {}}, []string{"Reading campaigns…"}, "No active"},
		{campaignPanel{lastGood: at}, []string{"No active campaigns.", "2026-08-24 08:43"}, "failed"},
		{campaignPanel{lastGood: at, cancel: func() {}}, []string{"Refreshing…", "No active campaigns."}, "Reading"},
		{campaignPanel{err: err}, []string{"Refresh failed: team roster offline"}, "No active"},
		{campaignPanel{lastGood: at, err: err, rows: unread}, []string{"Unavailable · Team #91", "summary timed out", "Refresh failed: team roster offline", "2026-08-24 08:43"}, "No active"},
	} {
		tc.panel.team = 91
		v := renderCampaigns(screen{Width: 80, Height: 10, campaigns: &tc.panel}, false)
		for _, text := range append(tc.want, "Team #91", "Esc/p back  r reload") {
			if !strings.Contains(v, text) {
				t.Errorf("missing %q in:\n%s", text, v)
			}
		}
		if strings.Contains(v, tc.avoid) {
			t.Errorf("unexpected %q in:\n%s", tc.avoid, v)
		}
	}
}

func TestCampaignUnreadTeamStaysPlainInAnyTerminal(t *testing.T) {
	s := screen{campaigns: &campaignPanel{err: errors.New("roster \x1b[2J\u202e offline"), rows: []factory.CampaignProgress{{
		Team: factory.Team{ID: 2, Name: "\x1b[2J\n\u202e" + strings.Repeat("界", 100)},
		Err:  errors.New("summary \x1b[2J\n\u202e timed out")}}}}
	for _, size := range [][2]int{{0, 4}, {8, 0}, {1, 1}, {3, 2}, {12, 3}, {21, 6}, {80, 14}} {
		s.Width, s.Height = size[0], size[1]
		v := renderCampaigns(s, false)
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
	if v := renderCampaigns(s, false); !strings.Contains(v, "Unavailable · ") || !strings.Contains(v, "timed out") {
		t.Fatalf("the failure is not shown:\n%s", v)
	}
}
