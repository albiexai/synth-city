package factory

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"
)

var ErrSupervisorAuth = errors.New("operator authorization required; check SYNTH_CITY_OPERATOR_TOKEN")

type SupervisorObservation struct {
	Status, ActorName, Note string
	ActorID, GraceSeconds   int64
	BindingVersion          *int64 // absent on older controllers; zero is a reported version
	CheckedAt, NextCheckAt  time.Time
	Overdue                 bool // explicit controller attention; not derived from the viewer's clock
}

// Supervisor reads only the public display facts of the team's bound external actor.
func (c *Client) Supervisor(ctx context.Context, teamID int64) (SupervisorObservation, error) {
	var o SupervisorObservation
	if teamID <= 0 {
		return o, errors.New("select a team to observe its Supervisor")
	}
	raw, err := c.getJSON(ctx, fmt.Sprintf("/api/v1/agent-teams/presets/%d/supervisor", teamID), nil, true)
	if err != nil {
		var he *HTTPError
		// The user's own refusals keep their meaning: the screen words them.
		if errors.Is(err, ErrSignInNeeded) || errors.As(err, &he) && he.Code == "not_team_director" {
			return o, err
		}
		if errors.Is(err, errNoCredential) || errors.As(err, &he) && (he.Status == http.StatusUnauthorized || he.Status == http.StatusForbidden) {
			return o, ErrSupervisorAuth
		}
		return o, err
	}
	var s struct {
		Status, Note, Attention string
		ActorID                 *int64 `json:"actor_id"`
		Address                 *struct {
			ID   int64  `json:"actor_id"`
			Name string `json:"display_name"`
		}
		Grace   int64   `json:"grace_seconds"`
		Version *int64  `json:"binding_version"`
		Checked *string `json:"checked_at"`
		Next    *string `json:"next_check_at"`
	}
	invalid := fmt.Errorf("%w: invalid Supervisor observation", ErrSchema)
	if json.Unmarshal(raw, &s) != nil || s.Grace < 1 || (s.Version != nil && *s.Version < 0) {
		return o, invalid
	}
	switch s.Status {
	case "none":
		if s.ActorID != nil || s.Address != nil || s.Checked != nil || s.Next != nil || s.Note != "" {
			return o, invalid
		}
	case "healthy", "late", "absent":
		if s.ActorID == nil || *s.ActorID <= 0 || s.Status != "absent" && (s.Checked == nil || s.Next == nil) {
			return o, invalid
		}
		o.ActorID = *s.ActorID
	default:
		return o, invalid
	}
	if s.Address != nil {
		if s.Address.ID != o.ActorID {
			return SupervisorObservation{}, invalid
		}
		o.ActorName = Plain(s.Address.Name)
	}
	if s.Checked != nil {
		o.CheckedAt = controllerUTC(*s.Checked)
		if o.CheckedAt.IsZero() {
			return SupervisorObservation{}, invalid
		}
	}
	if s.Next != nil {
		o.NextCheckAt = controllerUTC(*s.Next)
		if o.NextCheckAt.IsZero() {
			return SupervisorObservation{}, invalid
		}
	}
	o.Status, o.Note, o.GraceSeconds, o.BindingVersion, o.Overdue = s.Status, Plain(s.Note), s.Grace, s.Version, s.Attention == "Supervisor check-in overdue"
	return o, nil
}

var ErrSupervisorSessions = fmt.Errorf("%w: invalid Supervisor session", ErrSchema)

// SupervisorSession is one managed Supervisor console. Role is what the caller
// may do in its terminal: its owner types, a watcher only watches.
type SupervisorSession struct {
	ID, PresetID    int64
	State, Role     string
	Provider, Model string
	WaitingReason   string // set only while the session waits for input
	WaitingSince    time.Time
	PermissionMode  string // empty from a controller before 4.7
	CanRestart      bool   // the controller's hint: the owner may restart it
}

type sessionRow struct {
	ID       int64  `json:"id"`
	PresetID int64  `json:"preset_id"`
	State    string `json:"state"`
	Role     string `json:"my_role"`
	Provider string `json:"provider"`
	Model    string `json:"model"`
	Mode     string `json:"permission_mode"`
	Restart  bool   `json:"can_restart"`
	Waiting  *struct {
		Reason string `json:"reason"`
		Since  string `json:"since"`
	} `json:"waiting_input"`
}

func (r sessionRow) session() (SupervisorSession, error) {
	if r.ID <= 0 || r.PresetID <= 0 || r.State == "" || r.Role != "type" && r.Role != "watch" {
		return SupervisorSession{}, ErrSupervisorSessions
	}
	s := SupervisorSession{ID: r.ID, PresetID: r.PresetID, State: Plain(r.State), Role: r.Role, Provider: Plain(r.Provider), Model: Plain(r.Model),
		PermissionMode: Plain(r.Mode), CanRestart: r.Restart}
	if r.Waiting != nil {
		if s.WaitingSince = controllerUTC(r.Waiting.Since); s.WaitingSince.IsZero() {
			return SupervisorSession{}, ErrSupervisorSessions
		}
		s.WaitingReason = Plain(r.Waiting.Reason)
	}
	return s, nil
}

const supervisorSessionsPath = "/api/v1/supervisor-sessions"

// SupervisorSessions reads the sessions the user may see, each with the user's role.
// Consoles belong to signed-in users. With no stored session for this origin, or when
// a v4.6 controller answers 409 because sign-in is off, there are none and the screen
// stays as it is without sign-in.
func (c *Client) SupervisorSessions(ctx context.Context) ([]SupervisorSession, error) {
	if _, found, err := c.sessions.Load(c.origin); err != nil || !found {
		return nil, nil // no request goes out; a session file error shows on the observation read
	}
	raw, err := c.getJSON(ctx, supervisorSessionsPath, nil, true)
	if err != nil {
		var he *HTTPError
		if errors.As(err, &he) && he.Status == http.StatusConflict {
			return nil, nil
		}
		return nil, err
	}
	var rows []sessionRow
	if json.Unmarshal(raw, &rows) != nil || rows == nil {
		return nil, ErrSupervisorSessions
	}
	sessions := make([]SupervisorSession, 0, len(rows))
	for _, row := range rows {
		s, err := row.session()
		if err != nil {
			return nil, err
		}
		sessions = append(sessions, s)
	}
	return sessions, nil
}

// SupervisorSession reads one session, including whether it waits for input.
func (c *Client) SupervisorSession(ctx context.Context, id int64) (SupervisorSession, error) {
	if id <= 0 {
		return SupervisorSession{}, errors.New("Supervisor session ID must be positive")
	}
	raw, err := c.getJSON(ctx, fmt.Sprintf("%s/%d", supervisorSessionsPath, id), nil, true)
	if err != nil {
		return SupervisorSession{}, err
	}
	var row sessionRow
	if json.Unmarshal(raw, &row) != nil || row.ID != id {
		return SupervisorSession{}, ErrSupervisorSessions
	}
	return row.session()
}

// SupervisorTicket asks for a one-use terminal ticket. Purpose is watch or type.
func (c *Client) SupervisorTicket(ctx context.Context, id int64, purpose string) (string, error) {
	if id <= 0 || purpose != "watch" && purpose != "type" {
		return "", errors.New("invalid Supervisor terminal request")
	}
	raw, err := c.getJSON(ctx, fmt.Sprintf("%s/%d/terminal-ticket", supervisorSessionsPath, id), url.Values{"purpose": {purpose}}, true)
	if err != nil {
		var he *HTTPError
		if errors.As(err, &he) && he.Status == http.StatusForbidden {
			return "", ErrNotAllowed
		}
		return "", err
	}
	var grant struct{ Token string }
	if json.Unmarshal(raw, &grant) != nil || len(grant.Token) > 256 || !grantToken.MatchString(grant.Token) {
		return "", fmt.Errorf("%w: invalid terminal ticket", ErrSchema)
	}
	return grant.Token, nil
}

// supervisorRefusals is the fixed text for each code the Supervisor routes refuse with.
// The controller's own text is never shown. The codes join the public error vocabulary.
var supervisorRefusals = map[string]string{
	"supervisor_session_active":          "Your Supervisor is already running · Nothing was changed.",
	"external_supervisor_recent":         "Another Supervisor checked in recently · Stop the other one, then confirm that you stopped it.",
	"team_has_other_supervisor":          "This team has another Supervisor · Choose a team that has none of its own. Nothing was changed.",
	"supervisor_identity_unproven":       "The factory could not confirm this Supervisor · Stop it and launch again.",
	"supervisor_resume_unverified":       "The last conversation cannot be resumed · The factory could not confirm which conversation it was.",
	"supervisor_stop_pending":            "The Supervisor is still stopping · Wait a minute, then try again.",
	"supervisor_launch_failed":           "The Supervisor did not start · Try again. If it fails again, ask an admin to look at the factory.",
	"supervisor_launch_unconfirmed":      "The factory could not confirm the launch · Wait a minute and press r before you launch again.",
	"supervisor_launch_context_changed":  "Your teams changed during the launch · Nothing was started. Launch again.",
	"supervisor_scope_mismatch":          "That repository does not belong to the team · Choose a repository of the team.",
	"supervisor_session_missing":         "That Supervisor no longer exists · Press r to read again.",
	"supervisor_session_not_owner":       "Only the owner can do this · This Supervisor belongs to another user.",
	"supervisor_sessions_require_signin": "Supervisor sessions need sign-in · This factory runs without sign-in.",
	"signin_required":                    "Sign in needed · Your sign-in ended. Sign in again to use your Supervisor.",

	"supervisor_permission_mode_not_allowed": "The factory does not allow that permission mode · Launch with another mode, or ask an admin.",
	"supervisor_end_unproven":                "The old process may still run · Wait for the factory to check it, then try again.",
	"supervisor_restart_unbound":             "The team is no longer tied to this Supervisor · Press L to launch again.",
}

func init() {
	for code, text := range supervisorRefusals {
		messages[code] = text
	}
}

// SupervisorRefusalText words a Supervisor refusal by its code. The second result is
// false for any other error, and for a code this client does not know.
func SupervisorRefusalText(err error) (string, bool) {
	var he *HTTPError
	if !errors.As(err, &he) {
		return "", false
	}
	text, ok := supervisorRefusals[he.Code]
	return text, ok
}

// SupervisorLaunch is what the Launch form asks for. Empty Model and Effort leave the harness default.
type SupervisorLaunch struct {
	PresetID, ScopeID      int64
	Provider, Model        string
	Effort                 string
	PermissionMode         string // empty leaves the factory default
	ConfirmExternalStopped bool
}

// SupervisorRepository is one repository of a team.
type SupervisorRepository struct {
	ID   int64
	Name string
}

// SupervisorChoice is one model or effort a harness offers.
type SupervisorChoice struct{ Value, Label string }

// SupervisorOptions are the choices one harness offers. Efforts is empty when it has none.
// A controller that knows the team's settings also gives the model and effort that the
// default resolves to, and Models are then the team's models. Otherwise those stay empty
// and Models are the harness's own examples.
type SupervisorOptions struct {
	Models, Efforts             []SupervisorChoice
	DefaultModel, DefaultEffort string
	Modes                       []string // the permission modes the factory allows, the default first
	HostWarning                 string   // about a critical host problem; empty from an older factory
}

// Launch and restart answer with the new session, which only needs its ID here.
func supervisorSessionID(raw json.RawMessage) (int64, error) {
	var view struct{ ID int64 }
	if json.Unmarshal(raw, &view) != nil || view.ID <= 0 {
		return 0, ErrSupervisorSessions
	}
	return view.ID, nil
}

// LaunchSupervisor starts the user's Supervisor and returns its session ID.
func (c *Client) LaunchSupervisor(ctx context.Context, req SupervisorLaunch) (int64, error) {
	if req.PresetID <= 0 || req.ScopeID <= 0 || req.Provider == "" {
		return 0, errors.New("invalid Supervisor launch")
	}
	body := struct {
		PresetID  int64  `json:"preset_id"`
		ScopeID   int64  `json:"scope_id"`
		Provider  string `json:"provider"`
		Model     string `json:"model,omitempty"`
		Effort    string `json:"effort,omitempty"`
		Mode      string `json:"permission_mode,omitempty"`
		Confirmed bool   `json:"confirm_external_stopped"`
	}{req.PresetID, req.ScopeID, req.Provider, req.Model, req.Effort, req.PermissionMode, req.ConfirmExternalStopped}
	raw, _, err := c.postJSON(ctx, supervisorSessionsPath, body, true)
	if err != nil {
		return 0, err
	}
	return supervisorSessionID(raw)
}

// StopSupervisor asks to stop one of the user's Supervisors and returns the state in the
// answer. An accepted request can leave the Supervisor "stopping", so only the state says
// that it stopped. It is empty when the answer has no readable state.
func (c *Client) StopSupervisor(ctx context.Context, id int64) (string, error) {
	if id <= 0 {
		return "", errors.New("Supervisor session ID must be positive")
	}
	raw, _, err := c.postJSON(ctx, fmt.Sprintf("%s/%d/stop", supervisorSessionsPath, id), struct{}{}, true)
	if err != nil {
		return "", err
	}
	var view struct{ State string }
	if json.Unmarshal(raw, &view) != nil {
		return "", nil
	}
	return view.State, nil
}

// RestartSupervisor stops and launches again. Mode is plain or resume. It returns the new session ID.
func (c *Client) RestartSupervisor(ctx context.Context, id int64, mode string) (int64, error) {
	if id <= 0 || mode != "plain" && mode != "resume" {
		return 0, errors.New("invalid Supervisor restart")
	}
	raw, _, err := c.postJSON(ctx, fmt.Sprintf("%s/%d/restart", supervisorSessionsPath, id), map[string]string{"mode": mode}, true)
	if err != nil {
		return 0, err
	}
	return supervisorSessionID(raw)
}

// SupervisorRepositories reads the repositories of a team, as the web Launch dialog does.
func (c *Client) SupervisorRepositories(ctx context.Context, team int64) ([]SupervisorRepository, error) {
	if team <= 0 {
		return nil, errors.New("select a team")
	}
	raw, err := c.getJSON(ctx, fmt.Sprintf("/api/v1/agent-teams/presets/%d/github-scopes", team), nil, true)
	if err != nil {
		return nil, err
	}
	var body struct {
		Scopes []struct {
			ID       int64  `json:"id"`
			PresetID int64  `json:"preset_id"`
			Owner    string `json:"repo_owner"`
			Name     string `json:"repo_name"`
		}
	}
	if json.Unmarshal(raw, &body) != nil {
		return nil, ErrSupervisorSessions
	}
	var out []SupervisorRepository
	for _, s := range body.Scopes {
		if s.ID <= 0 || s.PresetID != team || s.Name == "" {
			continue
		}
		out = append(out, SupervisorRepository{ID: s.ID, Name: Plain(s.Owner) + "/" + Plain(s.Name)})
	}
	return out, nil
}

// SupervisorLaunchOptions reads the models and efforts a harness offers to a team. A choice
// without a value is dropped. A controller that lists the team's models gets them instead of
// the harness's examples, with the model and effort that the default resolves to.
func (c *Client) SupervisorLaunchOptions(ctx context.Context, presetID int64, provider string) (SupervisorOptions, error) {
	var o SupervisorOptions
	if provider != "claude-code" && provider != "codex-cli" || presetID <= 0 {
		return o, errors.New("unknown harness")
	}
	raw, err := c.getJSON(ctx, "/api/v1/providers/"+provider+"/launch-options", nil, true)
	if err != nil {
		return o, err
	}
	var body struct {
		Models  []struct{ Value, Label string } `json:"model_options"`
		Efforts []struct{ Value, Label string } `json:"reasoning_effort_options"`
	}
	if json.Unmarshal(raw, &body) != nil {
		return o, ErrSupervisorSessions
	}
	pick := func(in []struct{ Value, Label string }) []SupervisorChoice {
		var out []SupervisorChoice
		for _, v := range in {
			if v.Value = Plain(v.Value); v.Value != "" && len(v.Value) <= 200 {
				out = append(out, SupervisorChoice{Value: v.Value, Label: Plain(v.Label)})
			}
		}
		return out
	}
	o.Models, o.Efforts = pick(body.Models), pick(body.Efforts)
	c.teamLaunchOptions(ctx, presetID, provider, &o)
	return o, nil
}

// hostWarning is the factory's sentence about a critical host problem (#3706), cleaned and bounded.
// A factory without the field gives none.
func hostWarning(raw []byte) string {
	var body struct {
		Warning string `json:"host_warning"`
	}
	if json.Unmarshal(raw, &body) != nil {
		return ""
	}
	words := []rune(Plain(body.Warning))
	return string(words[:min(len(words), 300)])
}

// SupervisorHostWarning reads the warning before a restart. A failed or refused read gives none:
// the person can still restart.
func (c *Client) SupervisorHostWarning(ctx context.Context, presetID int64, provider string) string {
	if provider != "claude-code" && provider != "codex-cli" || presetID <= 0 {
		return ""
	}
	raw, err := c.getJSON(ctx, supervisorSessionsPath+"/launch-options", url.Values{"provider": {provider}, "preset_id": {strconv.FormatInt(presetID, 10)}}, true)
	if err != nil {
		return ""
	}
	return hostWarning(raw)
}

// teamLaunchOptions adds what the controller knows of the team's settings. A 4.6.0 controller
// has no such route, and any failed or unexpected read leaves the options as they are.
func (c *Client) teamLaunchOptions(ctx context.Context, presetID int64, provider string, o *SupervisorOptions) {
	raw, err := c.getJSON(ctx, supervisorSessionsPath+"/launch-options", url.Values{"provider": {provider}, "preset_id": {strconv.FormatInt(presetID, 10)}}, true)
	if err != nil {
		return
	}
	o.HostWarning = hostWarning(raw)
	var team struct {
		DefaultModel  *string  `json:"default_model"`
		DefaultEffort *string  `json:"default_effort"`
		Modes         []string `json:"permission_modes"`
		TeamModels    *[]struct {
			Model      string
			SlotNames  []string `json:"slot_names"`
			Selectable bool
		} `json:"team_models"`
	}
	if json.Unmarshal(raw, &team) != nil || team.TeamModels == nil {
		return // the controller does not give the team's models
	}
	var models []SupervisorChoice
	for _, m := range *team.TeamModels {
		// The controller refuses a model that needs another launch configuration, so it is not offered.
		if m.Model = Plain(m.Model); !m.Selectable || m.Model == "" || len(m.Model) > 200 {
			continue
		}
		names := make([]string, 0, len(m.SlotNames))
		for _, n := range m.SlotNames {
			names = append(names, Plain(n))
		}
		models = append(models, SupervisorChoice{Value: m.Model, Label: m.Model + " (" + strings.Join(names, ", ") + ")"})
	}
	o.Models = models
	for _, mode := range team.Modes {
		if mode = Plain(mode); mode != "" {
			o.Modes = append(o.Modes, mode)
		}
	}
	if team.DefaultModel != nil {
		o.DefaultModel = Plain(*team.DefaultModel)
	}
	if team.DefaultEffort != nil {
		o.DefaultEffort = Plain(*team.DefaultEffort)
	}
}
