package factory

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"regexp"
	"strings"
	"unicode"
)

const setupProposalsPath = "/api/v1/factory/setup-proposals"

var setupID = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
var setupHash = regexp.MustCompile(`^[0-9a-f]{64}$`)

type SetupProposal struct {
	ID, Repository             string
	ActorID, SessionID, TeamID int64
}

type SetupProposalPreview struct {
	Hash, Text string
	Ready      bool
}

func (c *Client) setupCall(ctx context.Context, method, path string, body []byte) (json.RawMessage, int, error) {
	return c.send(ctx, call{method: method, path: path, body: body, sessionOnly: true})
}

func (c *Client) SetupProposals(ctx context.Context) ([]SetupProposal, error) {
	raw, _, err := c.setupCall(ctx, http.MethodGet, setupProposalsPath, nil)
	if err != nil {
		return nil, err
	}
	var rows []struct {
		ID        string `json:"proposal_id"`
		Status    string `json:"status"`
		ActorID   int64  `json:"actor_id"`
		SessionID int64  `json:"session_id"`
		TeamID    int64  `json:"source_team_id"`
		Request   struct {
			Owner string `json:"repo_owner"`
			Name  string `json:"repo_name"`
		} `json:"request"`
	}
	if json.Unmarshal(raw, &rows) != nil || rows == nil {
		return nil, schema("setup proposals")
	}
	var proposals []SetupProposal
	for _, r := range rows {
		if !setupID.MatchString(r.ID) || r.Status != "open" || r.ActorID <= 0 || r.SessionID <= 0 || r.TeamID <= 0 || r.Request.Owner == "" || r.Request.Name == "" {
			return nil, schema("setup proposal")
		}
		proposals = append(proposals, SetupProposal{r.ID, Plain(r.Request.Owner + "/" + r.Request.Name), r.ActorID, r.SessionID, r.TeamID})
	}
	return proposals, nil
}

// A question mark allows null. Every listed key must be present.
func setupFields(o map[string]any, names string) {
	for _, name := range strings.Fields(names) {
		name, nullable := strings.CutSuffix(name, "?")
		if value, ok := o[name]; !ok || value == nil && !nullable {
			reject()
		}
	}
}

func checkProposalPlan(p map[string]any, row SetupProposal) {
	setupFields(p, "format_version owner_user_id repo_owner repo_name repository_id checkout base_branch base_commit dispatch_label design_label supervisor reused_records computer_changes team_name harness roster autonomy_enabled scope")
	positiveID(p["owner_user_id"])
	positiveID(p["repository_id"])
	for _, key := range strings.Fields("repo_owner repo_name base_branch base_commit team_name harness") {
		if requiredString(p[key]) == "" {
			reject()
		}
	}
	if count(p["format_version"]) != 1 || p["autonomy_enabled"] != false {
		reject()
	}
	checkout := asObject(p["checkout"])
	setupFields(checkout, "path clone existing?")
	if requiredString(checkout["path"]) == "" {
		reject()
	}
	if checkout["clone"] == false {
		identity := asObject(checkout["existing"])
		setupFields(identity, "fetch_origin push_origin folder git_folder")
		for _, field := range []string{"folder", "git_folder"} {
			setupFields(asObject(identity[field]), "device inode")
		}
	} else if checkout["clone"] != true || checkout["existing"] != nil {
		reject()
	}
	for _, label := range []string{"dispatch_label", "design_label"} {
		setupFields(asObject(p[label]), "name create")
	}
	binding := asObject(p["supervisor"])
	setupFields(binding, "purpose actor_id session_id source_team_id expected_binding_version expected_team_context_key")
	count(binding["expected_binding_version"])
	if requiredString(binding["expected_team_context_key"]) == "" {
		reject()
	}
	if binding["purpose"] != "bind_supervisor" || positiveID(binding["actor_id"]) != row.ActorID || positiveID(binding["session_id"]) != row.SessionID || positiveID(binding["source_team_id"]) != row.TeamID {
		reject()
	}
	scope := asObject(p["scope"])
	setupFields(scope, "merge_policy enabled github_auth_mode max_approval_rounds max_concurrent_dispatched max_verification_retries max_auto_merges_per_day max_build_parallelism builds_out_of_tree dispatch_label design_label")
	if scope["enabled"] != false || scope["merge_policy"] != "human" || scope["builds_out_of_tree"] != false || scope["github_auth_mode"] != "ambient" || count(scope["max_auto_merges_per_day"]) != 0 {
		reject()
	}
	roster := asList(p["roster"])
	if len(roster) < 3 {
		reject()
	}
	for _, slot := range roster {
		setupFields(asObject(slot), "display_name role")
	}
	for _, change := range asList(p["computer_changes"]) {
		setupFields(asObject(change), "kind path")
	}
	for _, record := range asList(p["reused_records"]) {
		setupFields(asObject(record), "setup_id step plan_hash owner_user_id repository_id team_name checkout_path team_id? team_context_key? leader_slot_id? scope_id? scope_context_key? actor_id?")
	}
}

// Format the complete response, including every check, deferred check and plan field.
// JSON escapes input line breaks and controls. Escape remaining non-printable runes too.
func setupText(value any) string {
	raw, _ := json.MarshalIndent(value, "", "  ")
	var b strings.Builder
	for _, r := range string(raw) {
		if r == '\n' || unicode.IsPrint(r) {
			b.WriteRune(r)
		} else {
			fmt.Fprintf(&b, "\\u%04x", r)
		}
	}
	return b.String()
}

func (c *Client) PreviewSetupProposal(ctx context.Context, row SetupProposal) (v SetupProposalPreview, err error) {
	if !setupID.MatchString(row.ID) {
		return v, schema("proposal ID")
	}
	raw, _, err := c.setupCall(ctx, http.MethodPost, setupProposalsPath+"/"+row.ID+"/preview", nil)
	if err != nil {
		return v, err
	}
	err = guard("setup preview", func() {
		response, ok := decodeObject(raw)
		if !ok || !json.Valid(raw) {
			reject()
		}
		setupFields(response, "status checks deferred plan? plan_hash?")
		checks := asObject(response["checks"])
		asList(response["deferred"])
		switch response["status"] {
		case "ready", "repairable":
			checkProposalPlan(asObject(response["plan"]), row)
			for _, value := range checks {
				check := asObject(value)
				setupFields(check, "status code remedy")
				if check["status"] != "ready" && check["status"] != "repairable" {
					reject()
				}
			}
			v.Hash = requiredString(response["plan_hash"])
			if !setupHash.MatchString(v.Hash) {
				reject()
			}
			v.Ready = true
		case "blocked", "unknown":
		default:
			reject()
		}
		v.Text = setupText(response)
	})
	if err != nil {
		return SetupProposalPreview{}, err
	}
	return v, nil
}

func (c *Client) ApproveSetupProposal(ctx context.Context, id, hash string) (string, error) {
	if !setupID.MatchString(id) || !setupHash.MatchString(hash) {
		return "", schema("setup approval")
	}
	body, _ := json.Marshal(map[string]string{"plan_hash": hash})
	raw, status, err := c.setupCall(ctx, http.MethodPost, setupProposalsPath+"/"+id+"/approve", body)
	if err != nil {
		return "", err
	}
	var result struct {
		ID     string `json:"setup_id"`
		Status string `json:"status"`
	}
	if status != http.StatusAccepted || json.Unmarshal(raw, &result) != nil || result.Status != "running" || !setupID.MatchString(result.ID) {
		return "", schema("setup acceptance")
	}
	return result.ID, nil
}

type proposalState struct {
	ID      string `json:"proposal_id"`
	Status  string `json:"status"`
	SetupID string `json:"setup_id"`
}

func (c *Client) AcceptedSetup(ctx context.Context, id string) (string, error) {
	if !setupID.MatchString(id) {
		return "", schema("proposal ID")
	}
	raw, _, err := c.setupCall(ctx, http.MethodGet, setupProposalsPath+"/"+id, nil)
	if err != nil {
		return "", err
	}
	var result proposalState
	if json.Unmarshal(raw, &result) != nil || result.ID != id {
		return "", schema("proposal state")
	}
	if result.Status == "open" && result.SetupID == "" {
		return "", nil
	}
	if result.Status != "accepted" || !setupID.MatchString(result.SetupID) {
		return "", schema("proposal state")
	}
	return result.SetupID, nil
}

func (c *Client) DeclineSetupProposal(ctx context.Context, id string) error {
	if !setupID.MatchString(id) {
		return schema("proposal ID")
	}
	raw, _, err := c.setupCall(ctx, http.MethodPost, setupProposalsPath+"/"+id+"/decline", nil)
	if err != nil {
		return err
	}
	var result proposalState
	if json.Unmarshal(raw, &result) != nil || result.ID != id || result.Status != "declined" {
		return schema("declined proposal")
	}
	return nil
}

func (c *Client) SetupProgress(ctx context.Context, id string) (string, error) {
	if !setupID.MatchString(id) {
		return "", schema("setup ID")
	}
	raw, _, err := c.setupCall(ctx, http.MethodGet, "/api/v1/factory/setups/"+id, nil)
	if err != nil {
		return "", err
	}
	state, ok := decodeObject(raw)
	if !ok || !json.Valid(raw) || state["setup_id"] != id {
		return "", schema("setup state")
	}
	switch state["status"] {
	case "running", "completed", "failed", "interrupted":
	default:
		return "", schema("setup state")
	}
	return setupText(state), nil
}
