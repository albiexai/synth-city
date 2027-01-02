package tui

import (
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"strconv"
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

// DP-K1: an unknown backlog of a v4.7 answer is drawn as unknown, never as no work
// remaining. A finished campaign shows that the text would be seen.
func TestCampaignDrawsAnUnknownBacklogOfTheV47Wire(t *testing.T) {
	row := func(name string) factory.CampaignProgress {
		b, err := os.ReadFile("../../../../backend/tests/fixtures/v47_wire/" + name + ".json")
		var file map[string]json.RawMessage
		var summary struct {
			Team int64 `json:"preset_id"`
		}
		if err := errors.Join(err, json.Unmarshal(b, &file), json.Unmarshal(file["summary"], &summary)); err != nil {
			t.Fatal(err)
		}
		server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Path != "/api/v1/agent-teams/presets/"+strconv.FormatInt(summary.Team, 10)+"/summary" {
				http.NotFound(w, r)
				return
			}
			io.WriteString(w, string(file["summary"]))
		}))
		t.Cleanup(server.Close)
		client, err := factory.New(server.URL)
		if err != nil {
			t.Fatal(err)
		}
		rows, err := client.Campaigns(t.Context(), summary.Team)
		if err != nil || len(rows) != 1 || rows[0].Err != nil {
			t.Fatalf("%s: %+v, %v", name, rows, err)
		}
		return rows[0]
	}
	drawn := func(r factory.CampaignProgress, width int) string {
		return strings.ToLower(renderCampaigns(screen{Width: width, Height: 40,
			campaigns: &campaignPanel{rows: []factory.CampaignProgress{r}}}, false))
	}
	for _, name := range []string{"unread_repository", "before_first_reading"} {
		for _, done := range []int{0, 3} { // with a finished count, no other issue is known to remain
			r := row(name)
			if done > 0 {
				r.Done, r.UnderWay = done, 0
			}
			for _, width := range []int{48, 100} {
				if v := drawn(r, width); !strings.Contains(v, "backlog unknown") || strings.Contains(v, "no work remaining") {
					t.Errorf("%s, %d done, width %d:\n%s", name, done, width, v)
				}
			}
		}
	}
	if v := drawn(row("finished_with_uncertain"), 100); !strings.Contains(v, "no work remaining") {
		t.Errorf("the finished campaign:\n%s", v)
	}
}
