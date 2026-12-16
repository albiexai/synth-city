package factory

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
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
}

type sessionRow struct {
	ID       int64  `json:"id"`
	PresetID int64  `json:"preset_id"`
	State    string `json:"state"`
	Role     string `json:"my_role"`
	Provider string `json:"provider"`
	Model    string `json:"model"`
	Waiting  *struct {
		Reason string `json:"reason"`
		Since  string `json:"since"`
	} `json:"waiting_input"`
}

func (r sessionRow) session() (SupervisorSession, error) {
	if r.ID <= 0 || r.PresetID <= 0 || r.State == "" || r.Role != "type" && r.Role != "watch" {
		return SupervisorSession{}, ErrSupervisorSessions
	}
	s := SupervisorSession{ID: r.ID, PresetID: r.PresetID, State: Plain(r.State), Role: r.Role, Provider: Plain(r.Provider), Model: Plain(r.Model)}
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
// the controller answers 409 because sign-in is off, there are none and the screen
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
