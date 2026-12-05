package factory

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
)

func TestDiscoverLiveAgentPanes(t *testing.T) {
	const body = `{"sessions":[
		{"pane_id":"%7","status":"active","tmux_target":"unsafe:1.2\u202e"},
		{"pane_id":"%7","status":"active","team_slot_id":6,"team_preset_id":2,"team_slot_name":"\u001b[31mOwner\u001b[0m","team_preset_name":"Test\nteam","tmux_target":"native:1.2","provider_display_name":"Codex"},
		{"pane_id":"%7","status":"active","team_slot_name":"Duplicate","team_slot_id":6,"team_preset_id":2},
		{"pane_id":"%1","status":"idle","team_preset_id":3,"team_slot_role":"Reviewer","provider":"codex-cli"},
		{"pane_id":"%2","status":"active","session_name":"Owner"},
		{"pane_id":"%3","status":"active","provider":"omp-cli"},
		{"pane_id":"%4","status":"stopped"},{"pane_id":"%5"},
		{"pane_id":"%6;x","status":"active"},{"status":"active","tmux_target":"%8"}
	]}`
	c := serve(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet || r.URL.RequestURI() != "/api/v1/agent-bridge/sessions" {
			t.Errorf("unexpected request: %s %s", r.Method, r.URL.RequestURI())
		}
		io.WriteString(w, body)
	})
	want := []AgentPane{
		{Pane: "%7", Name: "Owner", Team: "Test team", Target: "native:1.2", Provider: "Codex", TeamID: 2, SlotID: 6},
		{Pane: "%1", Name: "Reviewer", Team: "Team 3", TeamID: 3, Provider: "codex-cli"},
		{Pane: "%2", Name: "Owner"}, {Pane: "%3", Name: "%3", Provider: "oh-my-pi"},
	}
	for _, tc := range []struct {
		team int64
		want []AgentPane
	}{{0, want}, {2, want[:1]}, {4, nil}} {
		got, err := c.AgentPanes(t.Context(), tc.team)
		if err != nil || !slices.Equal(got, tc.want) {
			t.Errorf("team %d: got %+v, %v; want %+v", tc.team, got, err, tc.want)
		}
	}
}

func TestAgentPanesDistinguishesEmptyFromMalformed(t *testing.T) {
	for _, body := range []string{`{"sessions":[]}`, `{}`, `{"sessions":null}`, `{"sessions":{}}`, `{"sessions":[{"pane_id":7}]}`, `invalid`} {
		c := serve(t, func(w http.ResponseWriter, r *http.Request) { io.WriteString(w, body) })
		got, err := c.AgentPanes(t.Context(), 0)
		if body == `{"sessions":[]}` {
			if err != nil || len(got) != 0 {
				t.Errorf("empty discovery: %+v, %v", got, err)
			}
		} else if !errors.Is(err, ErrSchema) {
			t.Errorf("body %s: got %v; want schema error", body, err)
		}
	}
}

func TestAgentPanesLaunchMetadata(t *testing.T) {
	c := serve(t, func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/v1/agent-bridge/sessions" {
			t.Errorf("unexpected slot lookup: %s", r.URL.Path)
		}
		io.WriteString(w, `{"sessions":[
			{"pane_id":"%1","status":"active","provider":"pi-cli","launch_metadata":{"model":"\u001b[31mrecorded\u001b[0m","reasoning_effort":" high ","platform":"openrouter","profile":"private","subscription":"unverified"}},
			{"pane_id":"%2","status":"active","provider":"codex-cli","team_slot_id":9,"team_preset_id":1,"launch_metadata":{"model":"launch-model","platform":"anthropic"}},
			{"pane_id":"%3","status":"idle","launch_metadata":{"model":{"unexpected":true}}},
			{"pane_id":"%4","status":"active","launch_metadata":{"command":"secret","environment":{"token":"secret"}}}
		]}`)
	})
	got, err := c.AgentPanes(t.Context(), 0)
	want := []AgentPane{
		{Pane: "%1", Name: "%1", Provider: "pi-cli", Model: "recorded", Effort: "high", Platform: "openrouter", MetadataSource: "At launch"},
		{Pane: "%2", Name: "%2", TeamID: 1, Team: "Team 1", SlotID: 9, Provider: "codex-cli", Model: "launch-model", MetadataSource: "At launch"},
		{Pane: "%3", Name: "%3"}, {Pane: "%4", Name: "%4"},
	}
	if err != nil || !slices.Equal(got, want) {
		t.Errorf("got %+v, %v; want %+v", got, err, want)
	}
}

func TestAgentPanesJoinSlotConfig(t *testing.T) {
	// All rows deliberately share the same display names. Only exact team,
	// slot and provider IDs can distinguish the correct configuration.
	rows := []struct {
		team, slot                      int
		provider                        string
		launch                          string
		model, effort, platform, source string
	}{
		{1, 8, "codex-cli", `null`, "gateway-model", "high", "bedrock", "Slot config"},
		{2, 8, "pi-cli", `null`, "router-model", "", "openrouter", "Slot config"},
		{1, 8, "codex-cli", `{"model":"actual"}`, "actual", "", "", "At launch"},
		{1, 8, "Codex", `null`, "", "", "", ""},                          // display label, not provider ID
		{0, 8, "codex-cli", `null`, "", "", "", ""},                      // no team
		{1, 0, "codex-cli", `null`, "", "", "", ""},                      // no slot
		{3, 8, "codex-cli", `null`, "", "", "", ""},                      // wrong enclosing team
		{1, 9, "codex-cli", `null`, "", "", "", ""},                      // missing slot.preset_id
		{1, 10, "codex-cli", `null`, "", "", "", ""},                     // wrong slot.preset_id
		{1, 11, "codex-cli", `null`, "", "", "", ""},                     // duplicate slot
		{4, 8, "codex-cli", `null`, "", "", "", ""},                      // duplicate preset
		{1, 8, "", `null`, "", "", "", ""},                               // absent provider ID
		{1, 12, "muse-cli", `null`, "", "", "", ""},                      // unsupported generic platform
		{1, 13, "claude-code", `null`, "", "", "bedrock", "Slot config"}, // account-bearing model ID
	}
	var requests atomic.Int32
	c := serve(t, func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.RequestURI() {
		case "/api/v1/agent-bridge/sessions":
			var sessions []string
			for i, row := range rows {
				sessions = append(sessions, fmt.Sprintf(`{"pane_id":"%%%d","status":"active","provider":%q,"provider_display_name":"Codex","team_preset_name":"Team","team_slot_name":"Member","team_preset_id":%d,"team_slot_id":%d,"launch_metadata":%s}`, i, row.provider, row.team, row.slot, row.launch))
			}
			fmt.Fprintf(w, `{"sessions":[%s]}`, strings.Join(sessions, ","))
		case "/api/v1/agent-teams/presets":
			requests.Add(1)
			io.WriteString(w, `{"presets":[
				{"id":1,"slots":[
					{"id":8,"preset_id":1,"provider":"codex-cli","launch_options":{"model":"normal","platform":"bedrock","bedrock_model":"\u001b[32mgateway-model\u001b[0m","reasoning_effort":" high ","aws_profile":"private","subscription":"unverified"}},
					{"id":9,"provider":"codex-cli","launch_options":{"model":"wrong"}},
					{"id":10,"preset_id":2,"provider":"codex-cli","launch_options":{"model":"wrong"}},
					{"id":11,"preset_id":1,"provider":"codex-cli","launch_options":{"model":"ambiguous"}},
					{"id":11,"preset_id":1,"provider":"pi-cli","launch_options":{"model":"also-ambiguous"}},
					{"id":12,"preset_id":1,"provider":"muse-cli","launch_options":{"platform":"anthropic","bedrock_model":"irrelevant","profile":"private"}},
					{"id":13,"preset_id":1,"provider":"claude-code","launch_options":{"platform":"bedrock","bedrock_model":"arn:aws:bedrock:region:account:inference-profile/private"}}
				]},
				{"id":2,"slots":[{"id":8,"preset_id":2,"provider":"pi-cli","launch_options":{"model":"router-model","bedrock_model":"irrelevant","platform":"openrouter"}}]},
				{"id":4,"slots":[{"id":8,"preset_id":4,"provider":"codex-cli","launch_options":{"model":"ambiguous"}}]},
				{"id":4,"slots":[]}
			]}`)
		default:
			t.Errorf("unexpected request: %s", r.URL)
			http.NotFound(w, r)
		}
	})
	got, err := c.AgentPanes(t.Context(), 0)
	if err != nil || len(got) != len(rows) || requests.Load() != 1 {
		t.Fatalf("got %d panes, %v; roster requests: %d", len(got), err, requests.Load())
	}
	for i, row := range rows {
		p := got[i]
		if p.Pane != fmt.Sprintf("%%%d", i) || p.Model != row.model || p.Effort != row.effort || p.Platform != row.platform || p.MetadataSource != row.source || p.Subscription != "" {
			t.Errorf("pane %d: %+v; want %q / %q / %q from %q", i, p, row.model, row.effort, row.platform, row.source)
		}
	}
}

func TestAgentPanesOptionalRosterFailure(t *testing.T) {
	for _, status := range []int{http.StatusOK, http.StatusForbidden} {
		c := serve(t, func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Path == "/api/v1/agent-bridge/sessions" {
				io.WriteString(w, `{"sessions":[{"pane_id":"%7","status":"active","provider":"codex-cli","team_preset_id":1,"team_slot_id":1,"tmux_target":"native:1.2"}]}`)
			} else {
				w.WriteHeader(status)
				io.WriteString(w, `malformed roster`)
			}
		})
		got, err := c.AgentPanes(t.Context(), 1)
		want := AgentPane{Pane: "%7", Name: "%7", TeamID: 1, SlotID: 1, Team: "Team 1", Provider: "codex-cli", Target: "native:1.2"}
		if err != nil || len(got) != 1 || got[0] != want {
			t.Errorf("roster HTTP %d: got %+v, %v", status, got, err)
		}
	}
}

func TestAgentPanesRosterCancellation(t *testing.T) {
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	c := serve(t, func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/api/v1/agent-bridge/sessions" {
			io.WriteString(w, `{"sessions":[{"pane_id":"%7","status":"active","provider":"codex-cli","team_preset_id":1,"team_slot_id":1}]}`)
			return
		}
		cancel()
		<-r.Context().Done()
	})
	if _, err := c.AgentPanes(ctx, 1); !errors.Is(err, context.Canceled) {
		t.Errorf("got %v; want context.Canceled", err)
	}
}
