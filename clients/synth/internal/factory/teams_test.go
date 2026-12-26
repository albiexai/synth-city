package factory

import (
	"errors"
	"net/http"
	"reflect"
	"strconv"
	"testing"
	"time"
)

// teamClient serves fixed bodies by path; any other path is a 404.
func teamClient(t *testing.T, bodies map[string]string) *Client {
	t.Helper()
	return serve(t, func(w http.ResponseWriter, r *http.Request) {
		body, ok := bodies[r.URL.Path]
		if !ok {
			http.NotFound(w, r)
			return
		}
		w.Write([]byte(body))
	})
}

func TestTeamRosterKeepsOrderAndNeverDefaultsMissingFacts(t *testing.T) {
	c := teamClient(t, map[string]string{teamsPath: `{"presets":[
		{"id":9,"name":"Zeta","description":"  Builds‮ things ","autonomy_enabled":true,"dispatch_paused":false,"slots":[{},{}]},
		{"id":2,"name":"Alpha","description":"  ","autonomy_enabled":null,"slots":null}]}`})
	roster, err := c.TeamRoster(t.Context())
	if err != nil || len(roster) != 2 || roster[0].ID != 9 || roster[1].ID != 2 {
		t.Fatalf("roster order or read: %+v, %v", roster, err)
	}
	yes, no, two := true, false, 2
	if want := (TeamPreset{ID: 9, Name: "Zeta", Description: Plain("Builds‮ things"), Autonomy: &yes, Paused: &no, Members: &two}); !reflect.DeepEqual(roster[0], want) {
		t.Errorf("full row: %+v, want %+v", roster[0], want)
	}
	if r := roster[1]; r.Description != "" || r.Autonomy != nil || r.Paused != nil || r.Members != nil {
		t.Errorf("a missing value was defaulted: %+v", r)
	}
	for name, body := range map[string]string{
		"duplicate ID": `{"presets":[{"id":1,"name":"A"},{"id":1,"name":"B"}]}`,
		"blank name":   `{"presets":[{"id":1,"name":" "}]}`,
		"no list":      `{}`,
		"string ID":    `{"presets":[{"id":"1","name":"A"}]}`,
	} {
		if _, err := teamClient(t, map[string]string{teamsPath: body}).TeamRoster(t.Context()); !errors.Is(err, ErrSchema) {
			t.Errorf("%s: err %v, want a schema error", name, err)
		}
	}
}

func TestTeamMembersReportOnlyWhatTheSlotStates(t *testing.T) {
	slot := func(fields string) string { return `{"id":7,"name":"Team","slots":[` + fields + `]}` }
	tests := []struct {
		name, slot string
		want       TeamMember
	}{
		{"every fact", `{"display_name":"CB1","role":"builder","provider":"claude-code","launch_options":{"model":"opus","reasoning_effort":"high"}}`,
			TeamMember{"CB1", "builder", "Claude Code", "opus", "high"}},
		{"nothing reported", `{"display_name":" ","role":null,"provider":"future-cli","launch_options":null}`, TeamMember{}},
		{"model beats Bedrock", `{"provider":"codex-cli","launch_options":{"model":"gpt","bedrock_model":"us.anthropic.claude-x"}}`, TeamMember{Harness: "Codex CLI", Model: "gpt"}},
		{"Bedrock region and vendor", `{"launch_options":{"bedrock_model":"us.anthropic.claude-sonnet-4-5-v1:0"}}`, TeamMember{Model: "claude-sonnet-4-5-v1:0"}},
		{"Bedrock without region", `{"launch_options":{"bedrock_model":"anthropic.claude-3.5-sonnet"}}`, TeamMember{Model: "claude-3.5-sonnet"}},
		{"Bedrock bare model", `{"launch_options":{"bedrock_model":"claude-haiku"}}`, TeamMember{Model: "claude-haiku"}},
		{"Bedrock region only", `{"launch_options":{"bedrock_model":"eu.claude"}}`, TeamMember{}},
		{"Bedrock not a model name", `{"launch_options":{"bedrock_model":"a b"}}`, TeamMember{}},
		{"control characters", "{\"display_name\":\"C\\u001b[31mB\",\"role\":\"x\\u202ey\"}", TeamMember{Name: Plain("C\x1b[31mB"), Role: Plain("x‮y")}},
	}
	for _, tc := range tests {
		c := teamClient(t, map[string]string{teamsPath + "/7": slot(tc.slot)})
		got, err := c.TeamMembers(t.Context(), 7)
		if err != nil || len(got) != 1 || got[0] != tc.want {
			t.Errorf("%s: %+v, %v; want %+v", tc.name, got, err, tc.want)
		}
	}
	c := teamClient(t, map[string]string{teamsPath + "/7": slot(``), teamsPath + "/8": `{"id":9,"slots":[]}`})
	if got, err := c.TeamMembers(t.Context(), 7); err != nil || len(got) != 0 {
		t.Errorf("a team with no slots: %+v, %v", got, err)
	}
	if _, err := c.TeamMembers(t.Context(), 8); !errors.Is(err, ErrSchema) {
		t.Errorf("another team's members were accepted: %v", err)
	}
	if _, err := c.TeamMembers(t.Context(), 99); !errors.Is(err, ErrUnknownTeam) {
		t.Errorf("unknown team: %v", err)
	}
}

func TestTeamSummaryCampaignAndSupervisor(t *testing.T) {
	now := time.Date(2026, 12, 14, 12, 0, 0, 0, time.UTC)
	summary := func(extra string) string { return `{"preset_id":3,` + extra + `}` }
	tests := []struct {
		name, body string
		check      func(TeamSummary) bool
		invalid    bool
	}{
		{"no campaign, no Supervisor", summary(`"campaign":null,"supervisor_observation":null`),
			func(s TeamSummary) bool { return s.Campaign == nil && s.Supervisor == nil }, false},
		{"finishing campaign", summary(`"campaign":{"campaign_status":"finishing","done_count":4,"in_scope_count":9,"closed_without_delivery_count":1,"backlog_stale":true}`),
			func(s TeamSummary) bool {
				c := s.Campaign
				return c != nil && *c.Done == 4 && *c.InScope == 9 && *c.Closed == 1 && c.BacklogStale
			}, false},
		{"ended campaign is not shown", summary(`"campaign":{"campaign_status":"done","done_count":4}`), func(s TeamSummary) bool { return s.Campaign == nil }, false},
		{"unreported counts stay unreported", summary(`"campaign":{"campaign_status":"active"}`),
			func(s TeamSummary) bool {
				return s.Campaign != nil && s.Campaign.Done == nil && s.Campaign.InScope == nil
			}, false},
		{"negative count", summary(`"campaign":{"campaign_status":"active","done_count":-1}`), nil, true},
		{"unbound Supervisor", summary(`"supervisor_observation":{"status":"none"}`),
			func(s TeamSummary) bool { return s.Supervisor.Status == "none" && s.Supervisor.ActorID == 0 }, false},
		{"unbound Supervisor with an actor", summary(`"supervisor_observation":{"status":"none","actor_id":4}`), nil, true},
		{"healthy Supervisor", summary(`"supervisor_observation":{"status":"healthy","actor_id":4,"address":{"actor_id":4,"display_name":"Sue"},"checked_at":"2026-12-14T11:00:00","next_check_at":"2026-12-14T13:00:00Z","note":"ok"}`),
			func(s TeamSummary) bool {
				o := s.Supervisor
				return o.Status == "healthy" && o.ActorName == "Sue" && o.CheckedAt.Hour() == 11 && o.NextCheckAt.Hour() == 13 && o.Note == "ok"
			}, false},
		{"healthy but overdue", summary(`"supervisor_observation":{"status":"healthy","actor_id":4,"checked_at":"2026-12-14T11:00:00","next_check_at":"2026-12-14T13:00:00","attention":"Supervisor check-in overdue"}`), nil, true},
		{"late and overdue", summary(`"supervisor_observation":{"status":"late","actor_id":4,"checked_at":"2026-12-14T11:00:00","next_check_at":"2026-12-14T11:30:00","attention":"Supervisor check-in overdue"}`),
			func(s TeamSummary) bool { return s.Supervisor.Status == "late" && s.Supervisor.Overdue }, false},
		{"absent, never checked in", summary(`"supervisor_observation":{"status":"absent","actor_id":4}`),
			func(s TeamSummary) bool { return s.Supervisor.CheckedAt.IsZero() && s.Supervisor.Status == "absent" }, false},
		{"new status", summary(`"supervisor_observation":{"status":"paused"}`), func(s TeamSummary) bool { return s.Supervisor.Status == "unknown" }, false},
		{"unknown attention text", summary(`"supervisor_observation":{"status":"none","attention":"other"}`), func(s TeamSummary) bool { return s.Supervisor.Status == "unknown" }, false},
		{"address names another actor", summary(`"supervisor_observation":{"status":"absent","actor_id":4,"address":{"actor_id":5}}`), nil, true},
		{"another team's summary", `{"preset_id":4}`, nil, true},
	}
	for _, tc := range tests {
		s, err := teamClient(t, map[string]string{teamsPath + "/3/summary": tc.body}).TeamSummary(t.Context(), 3, func() time.Time { return now })
		if tc.invalid {
			if !errors.Is(err, ErrSchema) {
				t.Errorf("%s: err %v, want a schema error", tc.name, err)
			}
		} else if err != nil || !tc.check(s) {
			t.Errorf("%s: %+v, %v", tc.name, s, err)
		}
	}
	if _, err := teamClient(t, nil).TeamSummary(t.Context(), 3, func() time.Time { return now }); !errors.Is(err, ErrUnknownTeam) {
		t.Errorf("unknown team: %v", err)
	}
}

// DP-K1: the team summary of a v4.7 answer. An unknown total is not zero.
func TestTeamSummaryReadsTheV47Wire(t *testing.T) {
	number := func(n *int) string {
		if n == nil {
			return "unknown"
		}
		return strconv.Itoa(*n)
	}
	for name, want := range map[string]string{ // done, in scope, closed without delivery
		"unread_repository":        "0 unknown unknown",
		"before_first_reading":     "0 unknown unknown",
		"finished_with_uncertain":  "2 2 0",
		"held_item":                "0 2 0",
		"not_started_with_reason":  "0 2 0",
		"dependency_problems":      "0 2 0",
		"deliveries":               "3 4 0",
		"deliveries_without_start": "no campaign",
	} {
		body, team := v47Wire(t, name, "summary")
		c := teamClient(t, map[string]string{teamsPath + "/" + strconv.FormatInt(team, 10) + "/summary": body})
		s, err := c.TeamSummary(t.Context(), team, time.Now)
		got := "no campaign"
		if s.Campaign != nil {
			got = number(s.Campaign.Done) + " " + number(s.Campaign.InScope) + " " + number(s.Campaign.Closed)
		}
		if err != nil || got != want {
			t.Errorf("%s: %q, %v, want %q", name, got, err, want)
		}
	}
}
