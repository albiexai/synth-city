package factory

import (
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"path/filepath"
	"strings"
	"testing"
)

const proposalFixtureID = "11111111-2222-4333-8444-555555555555"
const setupFixtureID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
const proposalFixtureHash = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
const proposalFixture = `{"status":"ready","checks":{"repository":{"status":"ready","code":"repository_ready","remedy":"No action required."}},"deferred":[],"plan_hash":"` + proposalFixtureHash + `","plan":{"format_version":1,"owner_user_id":3,"repo_owner":"Example","repo_name":"Project","repository_id":10,"checkout":{"path":"/home/fixture/\u001b[2J\u202eproject","clone":true,"existing":null},"base_branch":"main","base_commit":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","dispatch_label":{"name":"ready","create":true},"design_label":{"name":"design","create":false},"supervisor":{"purpose":"bind_supervisor","actor_id":7,"session_id":8,"source_team_id":9,"expected_binding_version":0,"expected_team_context_key":"team-key"},"reused_records":[],"computer_changes":[],"team_name":"New team","harness":"codex-cli","roster":[{"display_name":"Leader","role":"Leader"},{"display_name":"Builder 1","role":"Worker"},{"display_name":"Reviewer","role":"verifier"}],"autonomy_enabled":false,"scope":{"merge_policy":"human","enabled":false,"github_auth_mode":"ambient","max_approval_rounds":3,"max_concurrent_dispatched":1,"max_verification_retries":1,"max_auto_merges_per_day":0,"max_build_parallelism":1,"builds_out_of_tree":false,"dispatch_label":"ready","design_label":"design"}}}`

func TestSetupProposalSessionOnlyAndExactContract(t *testing.T) {
	calls := 0
	c := serve(t, func(w http.ResponseWriter, r *http.Request) {
		calls++
		if r.Header.Get(sessionHeader) != "fake-session" || r.Header.Get(operatorHeader) != "" {
			t.Error("proposal request did not use only the stored user session")
		}
		switch r.Method + " " + r.URL.Path {
		case "GET " + setupProposalsPath:
			io.WriteString(w, `[{"proposal_id":"`+proposalFixtureID+`","status":"open","setup_id":null,"actor_id":7,"session_id":8,"source_team_id":9,"request":{"repo_owner":"Example","repo_name":"Project"},"expires_in_seconds":1700}]`)
		case "POST " + setupProposalsPath + "/" + proposalFixtureID + "/preview":
			io.WriteString(w, proposalFixture)
		case "POST " + setupProposalsPath + "/" + proposalFixtureID + "/approve":
			var body map[string]string
			if json.NewDecoder(r.Body).Decode(&body) != nil || len(body) != 1 || body["plan_hash"] != proposalFixtureHash {
				t.Error("approval did not send the full shown hash")
			}
			w.WriteHeader(http.StatusAccepted)
			io.WriteString(w, `{"setup_id":"`+setupFixtureID+`","status":"running"}`)
		case "GET " + setupProposalsPath + "/" + proposalFixtureID:
			io.WriteString(w, `{"proposal_id":"`+proposalFixtureID+`","status":"accepted","setup_id":"`+setupFixtureID+`"}`)
		case "GET /api/v1/factory/setups/" + setupFixtureID:
			io.WriteString(w, `{"setup_id":"`+setupFixtureID+`","status":"completed","completed_steps":["supervisor"]}`)
		case "POST " + setupProposalsPath + "/" + proposalFixtureID + "/decline":
			io.WriteString(w, `{"proposal_id":"`+proposalFixtureID+`","status":"declined"}`)
		default:
			t.Errorf("unexpected request %s %s", r.Method, r.URL.Path)
			http.NotFound(w, r)
		}
	})
	c.sessions = FileSessionStore(filepath.Join(t.TempDir(), "sessions.json"))
	c.credential = fixedCredential(operatorHeader, "fake-operator")
	if _, err := c.SetupProposals(t.Context()); !errors.Is(err, ErrSignInNeeded) || calls != 0 {
		t.Fatalf("no-session proposal request: %v, %d calls", err, calls)
	}
	signedIn(t, c)
	c.credential = fixedCredential(operatorHeader, "fake-operator")
	rows, err := c.SetupProposals(t.Context())
	if err != nil || len(rows) != 1 || rows[0].ID != proposalFixtureID || rows[0].Repository != "Example/Project" {
		t.Fatalf("list: %+v %v", rows, err)
	}
	preview, err := c.PreviewSetupProposal(t.Context(), rows[0])
	if err != nil || !preview.Ready || preview.Hash != proposalFixtureHash || strings.ContainsAny(preview.Text, "\x1b\u202e") || !strings.Contains(preview.Text, "team-key") {
		t.Fatalf("preview: %+v %v", preview, err)
	}
	id, err := c.ApproveSetupProposal(t.Context(), rows[0].ID, preview.Hash)
	if err != nil || id != setupFixtureID {
		t.Fatalf("approval: %s %v", id, err)
	}
	id, err = c.AcceptedSetup(t.Context(), rows[0].ID)
	if err != nil || id != setupFixtureID {
		t.Fatalf("accepted ID: %s %v", id, err)
	}
	progress, err := c.SetupProgress(t.Context(), id)
	if err != nil || !strings.Contains(progress, "completed") {
		t.Fatalf("progress: %s %v", progress, err)
	}
	if err := c.DeclineSetupProposal(t.Context(), rows[0].ID); err != nil {
		t.Fatal(err)
	}
}

func TestSetupProposalPreviewRefusesIncompleteOrMismatchedPlan(t *testing.T) {
	row := SetupProposal{ID: proposalFixtureID, ActorID: 7, SessionID: 8, TeamID: 9}
	for _, bad := range []string{
		strings.Replace(proposalFixture, `"format_version":1,`, "", 1),
		strings.Replace(proposalFixture, `"max_build_parallelism":1,`, "", 1),
		strings.Replace(proposalFixture, `"session_id":8`, `"session_id":6`, 1),
		strings.Replace(proposalFixture, proposalFixtureHash, "short", 1),
		strings.Replace(proposalFixture, `"roster":[`, `"roster_missing":[`, 1),
	} {
		c := serve(t, func(w http.ResponseWriter, r *http.Request) { io.WriteString(w, bad) })
		signedIn(t, c)
		if preview, err := c.PreviewSetupProposal(t.Context(), row); !errors.Is(err, ErrSchema) || preview.Ready {
			t.Fatalf("incomplete plan allowed: %+v %v", preview, err)
		}
	}
}
