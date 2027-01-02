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
const progressFixture = `{"setup_id":"` + setupFixtureID + `","plan_hash":"` + proposalFixtureHash + `","status":"completed","completed_steps":["accepted","prepare","team","leader","scope","supervisor"],"last_step":"supervisor","error_code":null,"team_id":11,"leader_slot_id":12,"scope_id":13,"actor_id":7}`
const proposalFixture = `{"status":"ready","checks":{"repository":{"status":"ready","code":"repository_ready","remedy":"No action required."}},"deferred":[],"plan_hash":"` + proposalFixtureHash + `","plan":{"format_version":1,"owner_user_id":3,"repo_owner":"Example","repo_name":"Project","repository_id":10,"checkout":{"path":"/home/fixture/\u001b[2J\u202eproject","clone":true,"existing":null},"base_branch":"main","base_commit":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","dispatch_label":{"name":"ready","create":true},"design_label":{"name":"design","create":false},"supervisor":{"purpose":"bind_supervisor","actor_id":7,"session_id":8,"source_team_id":9,"expected_binding_version":0,"expected_team_context_key":"team-key"},"reused_records":[],"computer_changes":[],"team_name":"New team","harness":"codex-cli","roster":[{"display_name":"Leader","role":"Leader"},{"display_name":"Builder 1","role":"Worker"},{"display_name":"Reviewer","role":"verifier"}],"autonomy_enabled":false,"scope":{"merge_policy":"human","enabled":false,"github_auth_mode":"ambient","max_approval_rounds":3,"max_concurrent_dispatched":1,"max_verification_retries":1,"max_auto_merges_per_day":0,"max_build_parallelism":1,"builds_out_of_tree":false,"dispatch_label":"ready","design_label":"design"}}}`

func TestSetupProposalSessionOnlyAndExactContract(t *testing.T) {
	c := serve(t, func(w http.ResponseWriter, r *http.Request) {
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
			io.WriteString(w, progressFixture)
		case "POST " + setupProposalsPath + "/" + proposalFixtureID + "/decline":
			io.WriteString(w, `{"proposal_id":"`+proposalFixtureID+`","status":"declined"}`)
		default:
			t.Errorf("unexpected request %s %s", r.Method, r.URL.Path)
			http.NotFound(w, r)
		}
	})
	c.sessions = FileSessionStore(filepath.Join(t.TempDir(), "sessions.json"))
	c.credential = fixedCredential(operatorHeader, "fake-operator")
	if _, err := c.SetupProposals(t.Context()); !errors.Is(err, ErrSignInNeeded) {
		t.Fatalf("no-session proposal request: %v", err)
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
	for _, want := range []string{"Example/Project", "Branch: main", "New clone:", "Create label: ready", "Keep label: design", "New team", "Codex (codex-cli)", "Leader (Leader)", "Builder 1 (Worker)", "Reviewer (verifier)", "Bind existing Supervisor 7 from team 9 (session 8)", "No additional changes", "team off, repository scope off", "a person merges"} {
		if !strings.Contains(preview.Summary, want) {
			t.Errorf("summary missing %q", want)
		}
	}
	if strings.ContainsAny(preview.Summary, "\x1b\u202e") || strings.Contains(preview.Summary, "No action required.") {
		t.Fatal("terminal controls or ready-check advice in summary")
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
	if err != nil || progress.Status != "completed" || progress.Hash != proposalFixtureHash || !strings.Contains(progress.Text, "Setup completed") {
		t.Fatalf("progress: %+v %v", progress, err)
	}
	if err := c.DeclineSetupProposal(t.Context(), rows[0].ID); err != nil {
		t.Fatal(err)
	}
}

func TestSetupProposalSummaryUsesChangedPlanAndPreservesUnknownFacts(t *testing.T) {
	fixture := strings.NewReplacer(
		proposalFixtureHash, strings.Repeat("b", 64),
		`"repo_owner":"Example","repo_name":"Project"`, `"repo_owner":"Other","repo_name":"Repository"`,
		`"base_branch":"main"`, `"base_branch":"release"`,
		`"base_commit":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"`, `"base_commit":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"`,
		`"path":"/home/fixture/\u001b[2J\u202eproject","clone":true,"existing":null`, `"path":"/home/fixture/existing","clone":false,"existing":{"fetch_origin":"origin","push_origin":"origin","folder":{"device":1,"inode":9007199254740993},"git_folder":{"device":2,"inode":9007199254740995}}`,
		`"name":"ready","create":true`, `"name":"ready-new","create":false`,
		`"name":"design","create":false`, `"name":"design-new","create":true`,
		`"team_name":"New team"`, `"team_name":"Changed team"`,
		`"harness":"codex-cli"`, `"harness":"claude-code"`,
		`"display_name":"Builder 1"`, `"display_name":"Builder 2"`,
		`"actor_id":7,"session_id":8,"source_team_id":9`, `"actor_id":17,"session_id":18,"source_team_id":19`,
		`"reused_records":[]`, `"reused_records":[{"setup_id":"aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee","step":"prepare","plan_hash":"cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc","owner_user_id":3,"repository_id":10,"team_name":"Changed team","checkout_path":"/home/fixture/existing","team_id":null,"team_context_key":null,"leader_slot_id":null,"scope_id":null,"scope_context_key":null,"actor_id":null}]`,
		`"dispatch_label":"ready","design_label":"design"`, `"dispatch_label":"ready-new","design_label":"design-new"`,
		`"computer_changes":[]`, `"computer_changes":[{"kind":"folder_trust","path":"/home/fixture/existing"}]`,
		`"deferred":[]`, `"deferred":["checkout_identity"]`,
		`"status":"ready","code":"repository_ready","remedy":"No action required."`, `"status":"repairable","code":"repository_repairable","remedy":"Create missing labels."`,
		`"owner_user_id":3`, `"owner_user_id":3,"future_field":{"large":9007199254740997}`,
	).Replace(proposalFixture)
	c := serve(t, func(w http.ResponseWriter, _ *http.Request) { io.WriteString(w, fixture) })
	signedIn(t, c)
	preview, err := c.PreviewSetupProposal(t.Context(), SetupProposal{ID: proposalFixtureID, Repository: "Old/Listing", ActorID: 17, SessionID: 18, TeamID: 19})
	if err != nil || !preview.Ready || preview.Hash != strings.Repeat("b", 64) {
		t.Fatalf("preview: %+v %v", preview, err)
	}
	for _, want := range []string{"Other/Repository", "Branch: release (bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb)", "Use existing checkout: /home/fixture/existing", "Keep label: ready-new", "Create label: design-new", "Changed team", "Claude Code (claude-code)", "Builder 2 (Worker)", "Bind existing Supervisor 17 from team 19 (session 18)", "Reuse recorded step: prepare", "Folder trust: /home/fixture/existing", "repairable", "Create missing labels.", "checkout identity"} {
		if !strings.Contains(preview.Summary, want) {
			t.Errorf("changed summary missing %q", want)
		}
	}
	for _, want := range []string{"future_field", "9007199254740993", "9007199254740995", "9007199254740997"} {
		if !strings.Contains(preview.Text, want) {
			t.Errorf("complete plan missing %q", want)
		}
	}
}

func TestSetupProgressValidatesTerminalEvidence(t *testing.T) {
	partial := strings.NewReplacer(`"completed"`, `"running"`, `,"team","leader","scope","supervisor"`, "", `"last_step":"supervisor"`, `"last_step":"prepare"`, `"team_id":11`, `"team_id":null`).Replace(progressFixture)
	for _, status := range []string{"running", "failed", "interrupted", "completed"} {
		t.Run(status, func(t *testing.T) {
			state := strings.Replace(partial, `"status":"running"`, `"status":"`+status+`"`, 1)
			if status == "completed" {
				state = progressFixture
			} else if status == "failed" {
				state = strings.Replace(state, `"error_code":null`, `"error_code":"setup_supervisor_trust_pending"`, 1)
			} else if status == "interrupted" {
				state = strings.Replace(state, `"error_code":null`, `"error_code":"untrusted-value"`, 1)
			}
			c := serve(t, func(w http.ResponseWriter, _ *http.Request) { io.WriteString(w, state) })
			signedIn(t, c)
			progress, err := c.SetupProgress(t.Context(), setupFixtureID)
			if err != nil || progress.Status != status || progress.Hash != proposalFixtureHash || !strings.Contains(progress.Text, "Approval recorded") || !strings.Contains(progress.Text, "Repository prepared") {
				t.Fatalf("progress: %+v %v", progress, err)
			}
			if strings.Contains(progress.Text, "Teams → Autonomy") != (status == "completed") || strings.Contains(progress.Text, "Supervisor ready") != (status == "completed") {
				t.Fatal(progress.Text)
			}
			if status == "failed" && !strings.Contains(progress.Text, "answer the trust question") || strings.Contains(progress.Text, "untrusted-value") {
				t.Fatal("progress omitted safe advice or exposed an unknown error")
			}
		})
	}
	for _, bad := range []string{
		strings.Replace(partial, `"status":"running"`, `"status":"completed"`, 1),
		strings.Replace(partial, `"prepare"`, `"leader"`, 1),
		strings.Replace(partial, `"last_step":"prepare"`, `"last_step":"accepted"`, 1),
		strings.Replace(progressFixture, `"actor_id":7`, `"actor_id":null`, 1),
		strings.Replace(partial, proposalFixtureHash, "short", 1),
	} {
		c := serve(t, func(w http.ResponseWriter, _ *http.Request) { io.WriteString(w, bad) })
		signedIn(t, c)
		if _, err := c.SetupProgress(t.Context(), setupFixtureID); !errors.Is(err, ErrSchema) {
			t.Fatalf("unclear progress accepted: %v", err)
		}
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
