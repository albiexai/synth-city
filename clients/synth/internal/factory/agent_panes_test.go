package factory

import (
	"errors"
	"io"
	"net/http"
	"slices"
	"testing"
)

func TestDiscoverLiveAgentPanes(t *testing.T) {
	const body = `{"sessions":[
		{"pane_id":"%7","status":"active","tmux_target":"unsafe:1.2\u202e"},
		{"pane_id":"%7","status":"active","team_slot_id":6,"team_preset_id":2,"team_slot_name":"\u001b[31mOwner\u001b[0m","team_preset_name":"Test\nteam","tmux_target":"native:1.2","provider_display_name":"Codex"},
		{"pane_id":"%7","status":"active","team_slot_name":"Duplicate","team_slot_id":6,"team_preset_id":2},
		{"pane_id":"%1","status":"idle","team_preset_id":3,"team_slot_role":"Reviewer","provider":"codex-cli"},
		{"pane_id":"%2","status":"active","session_name":"Owner"},
		{"pane_id":"%3","status":"active"},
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
		{Pane: "%2", Name: "Owner"}, {Pane: "%3", Name: "%3"},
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
