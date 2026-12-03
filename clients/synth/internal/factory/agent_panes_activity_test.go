package factory

import (
	"fmt"
	"net/http"
	"testing"
	"time"
)

func TestPaneActivityUsesOnlyConsistentFreshFacts(t *testing.T) {
	now := time.Date(2026, 1, 1, 0, 0, 0, 0, time.UTC)
	const stamps = `"checked_at":"2026-01-01T00:00:00Z","valid_until":"2026-01-01T00:00:15Z"`
	const wait = `,"waiting_input":{"reason":"trust","label":"Waiting for input","observed_at":"2026-01-01T00:00:00Z"}`
	for _, tc := range []struct{ status, label, reason string }{
		{`null`, "Unknown", "No confirmed observation"},
		{`{"activity_state":"idle"}`, "Unknown", "No confirmed observation"},
		{`{"activity_state":"idle","activity_reason":"native_turn_completed",` + stamps + `}`, "Idle", "Turn completed"},
		{`{"activity_state":"working","activity_reason":"native_progress",` + stamps + `}`, "Working", "Native progress"},
		{`{"activity_state":"stopped","activity_reason":"process_stopped",` + stamps + `}`, "Stopped", "Process stopped"},
		{`{"activity_state":"idle","activity_reason":"native_input_wait",` + stamps + wait + `}`, "Waiting for input", "Trust confirmation"},
		{`{"activity_state":"working","activity_reason":"native_input_wait",` + stamps + wait + `}`, "Unknown", "No confirmed observation"},
		{`{"activity_state":"working","activity_reason":"native_turn_completed",` + stamps + `}`, "Unknown", "No confirmed observation"},
		{`{"activity_state":"idle","activity_reason":"private controller text",` + stamps + `}`, "Unknown", "No confirmed observation"},
		{`{"activity_state":"working","activity_reason":"native_progress","checked_at":"bad timestamp"}`, "Unknown", "No confirmed observation"},
	} {
		c := serve(t, func(w http.ResponseWriter, r *http.Request) {
			fmt.Fprintf(w, `{"sessions":[{"status":"active","pane_id":"%%1","agent_status":%s}]}`, tc.status)
		})
		panes, err := c.AgentPanes(t.Context(), 0)
		if err != nil || len(panes) != 1 {
			t.Fatalf("%s: %v %v", tc.status, panes, err)
		}
		a := panes[0].Activity
		if label, reason := a.Display(now); label != tc.label || reason != tc.reason {
			t.Errorf("%s => %q %q", tc.status, label, reason)
		}
		for _, at := range []time.Time{now.Add(-time.Second), now.Add(15 * time.Second)} {
			if state, _ := a.Display(at); state != "Unknown" {
				t.Errorf("%q outside validity: %v", state, tc.status)
			}
		}
	}
}
