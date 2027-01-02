package factory

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"regexp"
	"sort"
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
	Hash, Summary, Text string
	Ready               bool
}

type SetupProgress struct {
	Hash, Status, Text string
	Steps              int
}

func (c *Client) setupCall(ctx context.Context, method, path string, body []byte) (json.RawMessage, int, error) {
	return c.send(ctx, call{method: method, path: path, body: body, sessionOnly: true})
}

func (c *Client) proposalCall(ctx context.Context, method, id, suffix string, body []byte) (json.RawMessage, int, error) {
	if !setupID.MatchString(id) {
		return nil, 0, schema("proposal ID")
	}
	return c.setupCall(ctx, method, setupProposalsPath+"/"+id+suffix, body)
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
	if requiredString(binding["expected_team_context_key"]) == "" || binding["purpose"] != "bind_supervisor" || positiveID(binding["actor_id"]) != row.ActorID || positiveID(binding["session_id"]) != row.SessionID || positiveID(binding["source_team_id"]) != row.TeamID {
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

// Render the summary from the same decoded plan as the complete review text.
func setupSummary(response map[string]any) string {
	var b strings.Builder
	line := func(format string, values ...any) { fmt.Fprintf(&b, format+"\n", values...) }
	value := func(v any) string { return Plain(requiredString(v)) }
	if response["status"] == "ready" || response["status"] == "repairable" {
		plan := asObject(response["plan"])
		line("Setup summary:")
		line("Repository: %s/%s", value(plan["repo_owner"]), value(plan["repo_name"]))
		line("Branch: %s (%s)", value(plan["base_branch"]), value(plan["base_commit"]))
		checkout := asObject(plan["checkout"])
		action := "Use existing checkout"
		if checkout["clone"] == true {
			action = "New clone"
		}
		line("%s: %s", action, value(checkout["path"]))
		for _, key := range []string{"dispatch_label", "design_label"} {
			label := asObject(plan[key])
			action := "Keep label"
			if *optionalBool(label["create"]) {
				action = "Create label"
			}
			line("%s: %s", action, value(label["name"]))
		}
		harness := value(plan["harness"])
		name := map[string]string{"claude-code": "Claude Code", "codex-cli": "Codex"}[harness]
		if name == "" {
			name = harness
		}
		line("Team: %s", value(plan["team_name"]))
		line("Harness: %s (%s)", name, harness)
		var members []string
		for _, entry := range asList(plan["roster"]) {
			slot := asObject(entry)
			members = append(members, fmt.Sprintf("%s (%s)", value(slot["display_name"]), value(slot["role"])))
		}
		line("Members: %s", strings.Join(members, ", "))
		supervisor := asObject(plan["supervisor"])
		line("Bind existing Supervisor %d from team %d (session %d)", positiveID(supervisor["actor_id"]), positiveID(supervisor["source_team_id"]), positiveID(supervisor["session_id"]))
		line("Permission mode: current session")
		for _, entry := range asList(plan["reused_records"]) {
			line("Reuse recorded step: %s", value(asObject(entry)["step"]))
		}
		line("Changes on this computer:")
		changes := asList(plan["computer_changes"])
		if len(changes) == 0 {
			line("  No additional changes.")
		}
		for _, entry := range changes {
			change := asObject(entry)
			kind := []rune(strings.ReplaceAll(value(change["kind"]), "_", " "))
			if len(kind) == 0 {
				reject()
			}
			kind[0] = unicode.ToUpper(kind[0])
			line("  %s: %s", string(kind), value(change["path"]))
		}
		line("Automatic work: team off, repository scope off.")
		line("Merge policy: a person merges.")
	} else {
		line("Setup cannot start. Review these checks.")
	}
	checks := asObject(response["checks"])
	checkNames := map[string]string{
		"harness.binary":             "Harness installation",
		"harness.login":              "Harness sign-in",
		"harness.agent_mail":         "Harness Agent Mail",
		"harness.codex_login_expiry": "Codex access token expiry",
	}
	keys := make([]string, 0, len(checks))
	for key := range checks {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	for _, key := range keys {
		check := asObject(checks[key])
		setupFields(check, "status code remedy")
		status, remedy := requiredString(check["status"]), value(check["remedy"])
		switch status {
		case "ready":
			continue
		case "repairable", "blocked", "unknown":
		default:
			reject()
		}
		name := checkNames[key]
		if name == "" {
			name = Plain(strings.ReplaceAll(key, "_", " "))
		}
		line("%s: %s. %s", name, status, remedy)
	}
	for _, check := range asList(response["deferred"]) {
		line("Check after cloning: %s", strings.ReplaceAll(value(check), "_", " "))
	}
	return strings.TrimSuffix(b.String(), "\n")
}

func (c *Client) PreviewSetupProposal(ctx context.Context, row SetupProposal) (v SetupProposalPreview, err error) {
	raw, _, err := c.proposalCall(ctx, http.MethodPost, row.ID, "/preview", nil)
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
		v.Summary = setupSummary(response)
		v.Text = setupText(response)
	})
	if err != nil {
		return SetupProposalPreview{}, err
	}
	return v, nil
}

func (c *Client) ApproveSetupProposal(ctx context.Context, id, hash string) (string, error) {
	if !setupHash.MatchString(hash) {
		return "", schema("setup approval")
	}
	body, _ := json.Marshal(map[string]string{"plan_hash": hash})
	raw, status, err := c.proposalCall(ctx, http.MethodPost, id, "/approve", body)
	if err != nil {
		return "", err
	}
	var result proposalState
	if status != http.StatusAccepted || json.Unmarshal(raw, &result) != nil || result.Status != "running" || !setupID.MatchString(result.SetupID) {
		return "", schema("setup acceptance")
	}
	return result.SetupID, nil
}

type proposalState struct {
	ID      string `json:"proposal_id"`
	Status  string `json:"status"`
	SetupID string `json:"setup_id"`
}

func (c *Client) AcceptedSetup(ctx context.Context, id string) (string, error) {
	raw, _, err := c.proposalCall(ctx, http.MethodGet, id, "", nil)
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
	raw, _, err := c.proposalCall(ctx, http.MethodPost, id, "/decline", nil)
	if err != nil {
		return err
	}
	var result proposalState
	if json.Unmarshal(raw, &result) != nil || result.ID != id || result.Status != "declined" {
		return schema("declined proposal")
	}
	return nil
}

var setupSteps = []string{"accepted", "prepare", "team", "leader", "scope", "supervisor"}
var setupStepLabels = []string{"Approval recorded", "Repository prepared", "Team created", "Leader set", "Repository scope saved", "Supervisor ready"}

func (c *Client) SetupProgress(ctx context.Context, id string) (v SetupProgress, err error) {
	if !setupID.MatchString(id) {
		return v, schema("setup ID")
	}
	raw, _, err := c.setupCall(ctx, http.MethodGet, "/api/v1/factory/setups/"+id, nil)
	if err != nil {
		return v, err
	}
	err = guard("setup state", func() {
		state, ok := decodeObject(raw)
		if !ok || !json.Valid(raw) || state["setup_id"] != id {
			reject()
		}
		setupFields(state, "plan_hash status completed_steps last_step error_code? team_id? leader_slot_id? scope_id? actor_id?")
		v.Hash, v.Status = requiredString(state["plan_hash"]), requiredString(state["status"])
		if !setupHash.MatchString(v.Hash) {
			reject()
		}
		steps := asList(state["completed_steps"])
		v.Steps = len(steps)
		if v.Steps == 0 || v.Steps > len(setupSteps) || requiredString(state["last_step"]) != setupSteps[v.Steps-1] {
			reject()
		}
		for i, step := range steps {
			if requiredString(step) != setupSteps[i] {
				reject()
			}
		}
		code, hasError := optionalString(state["error_code"])
		switch v.Status {
		case "running", "failed", "interrupted":
			if v.Steps == len(setupSteps) {
				reject()
			}
		case "completed":
			if v.Steps != len(setupSteps) || hasError {
				reject()
			}
			for _, field := range []string{"team_id", "leader_slot_id", "scope_id", "actor_id"} {
				positiveID(state[field])
			}
		default:
			reject()
		}
		lines := append([]string{"Setup " + v.Status + "."}, setupStepLabels[:v.Steps]...)
		switch v.Status {
		case "completed":
			lines = append(lines, "Automatic work is off.", "Start members on Teams.", "To turn automatic work on, open Teams → Autonomy. Review and enable the team and its repository scope.")
		case "failed", "interrupted":
			remedy := messages[code]
			switch code {
			case "setup_supervisor_trust_pending":
				remedy = "Open the Supervisor terminal and answer the trust question. Preview setup again."
			case "setup_supervisor_trust_failed":
				remedy = "Folder trust could not be prepared. Check the factory account's native configuration and preview again."
			case "setup_supervisor_unready":
				remedy = "Open the Supervisor terminal. Check its screen and preview setup again."
			}
			if remedy == "" {
				remedy = "Review its state before another preview."
			}
			lines = append(lines, remedy)
		}
		v.Text = strings.Join(lines, "\n")
	})
	if err != nil {
		return SetupProgress{}, err
	}
	return v, nil
}
