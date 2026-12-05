package factory

import (
	"encoding/json"
	"time"
)

// PaneActivity contains display facts only. Do not infer activity from tmux liveness.
type PaneActivity struct {
	CheckedAt, ValidUntil time.Time
	state, reason         string
}

// Keep one malformed optional observation from hiding the other live panes.
func (a *PaneActivity) UnmarshalJSON(b []byte) error {
	var wire struct {
		State     string     `json:"activity_state"`
		Reason    string     `json:"activity_reason"`
		Checked   time.Time  `json:"checked_at"`
		Until     time.Time  `json:"valid_until"`
		IdleSince *time.Time `json:"idle_since"`
		Wait      *struct {
			Reason, Label string
			At            time.Time `json:"observed_at"`
		} `json:"waiting_input"`
	}
	*a = PaneActivity{}
	if json.Unmarshal(b, &wire) != nil || wire.Checked.IsZero() || !wire.Until.After(wire.Checked) {
		return nil
	}
	a.CheckedAt, a.ValidUntil = wire.Checked, wire.Until
	if wire.IdleSince != nil && (wire.State != "idle" || wire.IdleSince.After(wire.Checked)) {
		return nil
	}
	if w := wire.Wait; w != nil {
		if wire.State != "idle" || wire.Reason != "native_input_wait" || w.At.IsZero() || w.At.After(wire.Checked) {
			return nil
		}
		label := "Waiting for input"
		var reason string
		switch w.Reason {
		case "question":
			reason = "Question"
		case "trust":
			reason = "Trust confirmation"
		case "sign_in":
			reason = "Sign-in required"
		case "provider_refusal":
			reason, label = "Provider refusal", "Blocked: provider refusal"
		default:
			return nil
		}
		if w.Label == label {
			a.state, a.reason = "Waiting for input", reason
		}
		return nil
	}
	if pair, ok := activityReasons[wire.Reason]; ok && pair.state == wire.State {
		a.state, a.reason = pair.label, pair.reason
	}
	return nil
}

// Match both parts: an idle fact carrying a working reason is not evidence.
var activityReasons = map[string]struct{ state, label, reason string }{
	"native_turn_started":          {"working", "Working", "Turn started"},
	"native_turn_in_progress_long": {"working", "Working", "Long-running turn"},
	"native_progress":              {"working", "Working", "Native progress"},
	"native_question_open":         {"working", "Working", "Question open"},
	"native_turn_completed":        {"idle", "Idle", "Turn completed"},
	"native_turn_interrupted":      {"idle", "Idle", "Turn interrupted"},
	"native_input_requested":       {"idle", "Idle", "Input requested"},
	"process_stopped":              {"stopped", "Stopped", "Process stopped"},
	"process_ended":                {"stopped", "Stopped", "Process ended"},
}

// Display evaluates freshness at render time, not just when discovery finishes.
func (a PaneActivity) Display(now time.Time) (state, reason string) {
	if !a.ValidUntil.IsZero() && !now.Before(a.ValidUntil) {
		return "Unknown", "Observation expired"
	}
	if a.state == "" || now.Before(a.CheckedAt) {
		return "Unknown", "No confirmed observation"
	}
	return a.state, a.reason
}
