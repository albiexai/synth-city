package factory

import (
	"fmt"
	"io"
	"net/http"
	"strings"
	"testing"
)

func TestInboxTeamCoverageAndRouting(t *testing.T) {
	const path = "/api/v1/agent-teams/presets"
	c := serve(t, func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case path:
			io.WriteString(w, `{"presets":[{"id":1,"name":"Ship"},{"id":2,"name":"Research"}]}`)
		case path + "/2/summary":
			http.Error(w, "offline", 503)
		case path + "/1/summary":
			io.WriteString(w, `{"preset_id":1,"coverage_complete":false,"reminder_attention_complete":true,"human_actions":[{"scope_id":3,"work_item_id":45,"issue_number":8,"kind":"review_pr","state":"context_pending","pull_request_number":17},{"scope_id":3,"work_item_id":41,"issue_number":9,"kind":"merge_pr","state":"historical"}],"attention":[{"scope_id":3,"work_item_id":45,"issue_number":8,"code":"human_review"},{"scope_id":4,"work_item_id":22,"issue_number":8,"code":"human_review"}],"waiting_input":[{"reason":"sign_in","slot_id":5}],"reminder_attention":[{"kind":"workspace_release","scope_id":3,"work_item_id":31,"issue_number":11,"reminder_count":2,"reminder_cap":3}],"required_ci_unreadable":[{"scope_id":4,"work_item_id":12,"issue_number":19}],"supervisor_observation":{"attention":"Supervisor overdue","status":"late"}}`)
		default:
			t.Errorf("unexpected read %s", r.URL)
			http.NotFound(w, r)
		}
	})
	inbox, err := c.Inbox(t.Context(), 0)
	if err != nil || len(inbox.Rows) != 6 || len(inbox.Warnings) != 2 {
		t.Fatalf("partial read: %+v %v", inbox, err)
	}
	a, b, s, r := inbox.Rows[0], inbox.Rows[1], inbox.Rows[2], inbox.Rows[3]
	if a.WorkID != 45 || a.IssueNumber != 8 || !strings.Contains(a.Detail, "PR #17") || b.WorkID != 22 || a.Key == b.Key || s.SlotID != 5 || s.TeamID != 1 || s.WorkID != 0 || !strings.Contains(s.Detail, "Sign-in") || r.WorkID != 31 || r.SlotID != 0 {
		t.Fatalf("ambiguous projection: %+v", inbox.Rows)
	}
	for _, row := range inbox.Rows {
		if row.Supervisor != (row.Title == "Supervisor overdue") || (row.Supervisor && row.TeamID != 1) {
			t.Fatalf("wrong Supervisor drill-down: %+v", row)
		}
	}
	if _, err = c.Inbox(t.Context(), 2); err == nil {
		t.Fatal("failed selected team looked empty")
	}
}
func TestInboxEmptyRequiresCompleteObservation(t *testing.T) {
	for _, tc := range []struct {
		name, extra string
		complete    bool
	}{{"complete", `,"waiting_input":[],"reminder_attention":[],"coverage_complete":true,"reminder_attention_complete":true`, true}, {"older controller", "", false}} {
		t.Run(tc.name, func(t *testing.T) {
			c := serve(t, func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != "/api/v1/agent-teams/presets/1/summary" {
					t.Fatalf("unexpected %s", r.URL)
				}
				fmt.Fprintf(w, `{"preset_id":1,"attention":[],"human_actions":[]%s}`, tc.extra)
			})
			got, err := c.Inbox(t.Context(), 1)
			if err != nil || len(got.Rows) != 0 || (len(got.Warnings) == 0) != tc.complete {
				t.Fatalf("empty: %+v %v", got, err)
			}
		})
	}
}
