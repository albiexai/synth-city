package factory

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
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
