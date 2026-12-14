package factory

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"time"
)

// The Teams view reads the three endpoints the Android Teams screen reads and
// decodes them with the same rules. Anything the controller does not report
// stays absent: no field is defaulted.

var ErrUnknownTeam = errors.New("No team with that ID.")

const teamsPath = "/api/v1/agent-teams/presets"

// TeamPreset is one roster row. Nil Autonomy, Paused or Members mean the
// controller did not report the value.
type TeamPreset struct {
	ID          int64
	Name        string
	Description string
	Autonomy    *bool
	Paused      *bool
	Members     *int // Configured slots, including disabled ones; not live sessions.
}

// TeamMember holds the facts of one slot. An empty string means not reported.
type TeamMember struct {
	Name, Role, Harness, Model, Effort string
}

// TeamCampaign is an active or finishing campaign. A nil count is unreported.
type TeamCampaign struct {
	Done, InScope, Closed *int
	BacklogStale          bool
}

// TeamSupervisor is the Supervisor observation embedded in the team summary.
// Status is "unknown" when the controller reports a state this client does not know.
type TeamSupervisor struct {
	Status, ActorName, Note string
	ActorID                 int64
	CheckedAt, NextCheckAt  time.Time
	Overdue                 bool
}

type TeamSummary struct {
	Campaign   *TeamCampaign   // nil when no campaign is active or finishing
	Supervisor *TeamSupervisor // nil when the controller reported none
	Attention  AttentionPreview
}

// readError marks a response the client rejects; it never escapes this package.
type readError struct{}

func reject() { panic(readError{}) }

func schema(what string) error { return fmt.Errorf("%w: invalid %s", ErrSchema, what) }

func decodeObject(raw json.RawMessage) (map[string]any, bool) {
	var data map[string]any
	d := json.NewDecoder(bytes.NewReader(raw))
	d.UseNumber()
	err := d.Decode(&data)
	return data, err == nil && data != nil
}

// guard turns a rejected value anywhere below it into a schema error.
func guard(what string, read func()) (err error) {
	defer func() {
		if r := recover(); r != nil {
			if _, ok := r.(readError); !ok {
				panic(r)
			}
			err = schema(what)
		}
	}()
	read()
	return nil
}

func asObject(v any) map[string]any {
	o, ok := v.(map[string]any)
	if !ok {
		reject()
	}
	return o
}

func asList(v any) []any {
	l, ok := v.([]any)
	if !ok {
		reject()
	}
	return l
}

func asInt(v any) (int64, bool) {
	n, ok := v.(json.Number)
	if !ok {
		return 0, false
	}
	i, err := strconv.ParseInt(n.String(), 10, 64)
	return i, err == nil
}

func positiveID(v any) int64 {
	i, ok := asInt(v)
	if !ok || i <= 0 {
		reject()
	}
	return i
}

func count(v any) int {
	i, ok := asInt(v)
	if !ok || i < 0 {
		reject()
	}
	return int(i)
}

func optionalID(v any) *int64 {
	if v == nil {
		return nil
	}
	i := positiveID(v)
	return &i
}

func optionalCount(v any) *int {
	if v == nil {
		return nil
	}
	c := count(v)
	return &c
}

func optionalString(v any) (string, bool) {
	if v == nil {
		return "", false
	}
	s, ok := v.(string)
	if !ok {
		reject()
	}
	return s, true
}

func requiredString(v any) string {
	s, ok := optionalString(v)
	if !ok {
		reject()
	}
	return s
}

func optionalBool(v any) *bool {
	if v == nil {
		return nil
	}
	b, ok := v.(bool)
	if !ok {
		reject()
	}
	return &b
}

// text is a string that is present and not blank.
func text(v any) string {
	s, _ := optionalString(v)
	if strings.TrimSpace(s) == "" {
		return ""
	}
	return s
}

var instantPattern = regexp.MustCompile(`^\d{4}-\d{2}-\d{2}T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d+)?(Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)?$`)

// parseInstant reads a controller time. The controller stores UTC and may omit
// the offset; naiveUTC says whether that is accepted.
func parseInstant(v any, naiveUTC bool) time.Time {
	s, ok := v.(string)
	if !ok {
		reject()
	}
	m := instantPattern.FindStringSubmatch(s)
	if m == nil || (m[1] == "" && !naiveUTC) {
		reject()
	}
	if m[1] == "" {
		s += "Z"
	}
	t, err := time.Parse(time.RFC3339Nano, s)
	if err != nil {
		reject()
	}
	return t.UTC()
}

func optionalInstant(v any) time.Time {
	if v == nil {
		return time.Time{}
	}
	return parseInstant(v, true)
}

func (c *Client) readTeamObject(ctx context.Context, path string) (map[string]any, error) {
	raw, err := c.get(ctx, path, nil)
	if err != nil {
		var he *HTTPError
		if errors.As(err, &he) && he.Status == http.StatusNotFound && path != teamsPath {
			return nil, ErrUnknownTeam
		}
		return nil, err
	}
	data, ok := decodeObject(raw)
	if !ok {
		return nil, schema("team response")
	}
	return data, nil
}

// TeamRoster reads every team in the controller's order.
func (c *Client) TeamRoster(ctx context.Context) ([]TeamPreset, error) {
	data, err := c.readTeamObject(ctx, teamsPath)
	if err != nil {
		return nil, err
	}
	var roster []TeamPreset
	err = guard("team list", func() {
		seen := map[int64]bool{}
		rows := asList(data["presets"])
		roster = make([]TeamPreset, 0, len(rows))
		for _, v := range rows {
			row := asObject(v)
			id := positiveID(row["id"])
			name := requiredString(row["name"])
			if seen[id] || strings.TrimSpace(name) == "" {
				reject()
			}
			seen[id] = true
			p := TeamPreset{ID: id, Name: Plain(name), Autonomy: optionalBool(row["autonomy_enabled"]), Paused: optionalBool(row["dispatch_paused"])}
			if d, ok := optionalString(row["description"]); ok {
				p.Description = Plain(strings.TrimSpace(d))
			}
			if row["slots"] != nil {
				n := len(asList(row["slots"]))
				p.Members = &n
			}
			roster = append(roster, p)
		}
	})
	return roster, err
}

var harnesses = map[string]string{
	"claude-code": "Claude Code", "codex-cli": "Codex CLI", "copilot-cli": "Copilot CLI", "opencode-cli": "OpenCode",
	"pi-cli": "Pi", "muse-cli": "Muse Code", "antigravity-cli": "Antigravity CLI",
}

var (
	bedrockRegion = regexp.MustCompile(`^(?:us|eu|apac|au|jp|global|ca|sa)\.`)
	bedrockVendor = regexp.MustCompile(`^[a-z][a-z0-9-]*\.`)
	modelName     = regexp.MustCompile(`(?i)^[a-z][a-z0-9_-]*(?:\.[0-9][a-z0-9_-]*)*(?::[0-9]+)?$`)
)

// bedrockModel strips [geography.]vendor. from a Bedrock model ID. A dot inside
// the model starts a numeric version, not another provider segment.
func bedrockModel(v any) string {
	id := strings.TrimSpace(text(v))
	if id == "" {
		return ""
	}
	region := bedrockRegion.FindString(id)
	rest := id[len(region):]
	vendor := bedrockVendor.FindString(rest)
	if vendor != "" && (len(rest) == len(vendor) || rest[len(vendor)] < 'a' || rest[len(vendor)] > 'z') {
		vendor = ""
	}
	if region != "" && vendor == "" {
		return ""
	}
	model := id
	if vendor != "" {
		model = rest[len(vendor):]
	}
	if !modelName.MatchString(model) {
		return ""
	}
	return model
}

// TeamMembers reads one team's slots in the controller's order.
func (c *Client) TeamMembers(ctx context.Context, team int64) ([]TeamMember, error) {
	if team <= 0 {
		return nil, ErrUnknownTeam
	}
	data, err := c.readTeamObject(ctx, teamsPath+"/"+strconv.FormatInt(team, 10))
	if err != nil {
		return nil, err
	}
	var members []TeamMember
	err = guard("team members", func() {
		if positiveID(data["id"]) != team {
			reject()
		}
		slots := asList(data["slots"])
		members = make([]TeamMember, 0, len(slots))
		for _, v := range slots {
			slot := asObject(v)
			var options map[string]any
			if slot["launch_options"] != nil {
				options = asObject(slot["launch_options"])
			}
			model := text(options["model"])
			if model == "" {
				model = bedrockModel(options["bedrock_model"])
			}
			members = append(members, TeamMember{
				Name: Plain(text(slot["display_name"])), Role: Plain(text(slot["role"])),
				Harness: harnesses[text(slot["provider"])], Model: Plain(model), Effort: Plain(text(options["reasoning_effort"])),
			})
		}
	})
	return members, err
}

// TeamSummary reads a team's attention preview, active campaign and Supervisor
// observation. clock is the viewer's clock, read after the response arrives and
// used only to judge the summary's validity: the controller stamps the summary
// when it handles the request, so a time taken before the request is too early.
func (c *Client) TeamSummary(ctx context.Context, team int64, clock func() time.Time) (TeamSummary, error) {
	if team <= 0 {
		return TeamSummary{}, ErrUnknownTeam
	}
	data, err := c.readTeamObject(ctx, teamsPath+"/"+strconv.FormatInt(team, 10)+"/summary")
	if err != nil {
		return TeamSummary{}, err
	}
	var s TeamSummary
	err = guard("team summary", func() {
		if positiveID(data["preset_id"]) != team {
			reject()
		}
		if data["supervisor_observation"] != nil {
			s.Supervisor = decodeTeamSupervisor(data["supervisor_observation"])
		}
		s.Campaign = decodeTeamCampaign(data["campaign"])
		s.Attention = teamAttention(data, clock())
	})
	return s, err
}

func decodeTeamCampaign(v any) *TeamCampaign {
	if v == nil {
		return nil
	}
	campaign := asObject(v)
	if status := campaign["campaign_status"]; status != "active" && status != "finishing" {
		return nil
	}
	return &TeamCampaign{
		Done: optionalCount(campaign["done_count"]), InScope: optionalCount(campaign["in_scope_count"]),
		Closed: optionalCount(campaign["closed_without_delivery_count"]), BacklogStale: campaign["backlog_stale"] == true,
	}
}

func decodeTeamSupervisor(v any) *TeamSupervisor {
	data := asObject(v)
	status := requiredString(data["status"])
	o := &TeamSupervisor{}
	if data["actor_id"] != nil {
		o.ActorID = positiveID(data["actor_id"])
	}
	if data["address"] != nil {
		address := asObject(data["address"])
		if positiveID(address["actor_id"]) != o.ActorID {
			reject()
		}
		if name, ok := optionalString(address["display_name"]); ok {
			o.ActorName = Plain(name)
		}
	}
	o.CheckedAt, o.NextCheckAt = optionalInstant(data["checked_at"]), optionalInstant(data["next_check_at"])
	note, _ := optionalString(data["note"])
	attention, hasAttention := optionalString(data["attention"])
	overdue := attention == "Supervisor check-in overdue"
	// Never invent a binding, infer health from these times, or attach a
	// report to an actor the controller has not identified.
	known := true
	switch status {
	case "none":
		if o.ActorID != 0 || !o.CheckedAt.IsZero() || !o.NextCheckAt.IsZero() || note != "" || overdue {
			reject()
		}
	case "healthy", "late":
		if o.ActorID == 0 || o.CheckedAt.IsZero() || o.NextCheckAt.IsZero() || (status == "healthy" && overdue) {
			reject()
		}
	case "absent":
		if o.ActorID == 0 {
			reject()
		}
	default:
		known = false // A new display state has no known invariants.
	}
	if !known || (hasAttention && !overdue) {
		o.Status = "unknown"
	} else {
		o.Status, o.Overdue = status, overdue
	}
	o.Note = Plain(note)
	return o
}
