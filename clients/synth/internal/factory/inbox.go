package factory

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"
)

// Rows route by recorded work, slot or team Supervisor identity, never an issue number alone.
type InboxRow struct {
	TeamID, SlotID, WorkID, IssueNumber int64
	Team, Title, Detail, Key            string
	Supervisor                          bool // This is a team Supervisor observation, not a work item or slot.
}
type Inbox struct {
	Rows     []InboxRow
	Warnings []string
}
type teamInbox struct {
	Inbox
	err error
}

func (c *Client) Inbox(ctx context.Context, teamID int64) (Inbox, error) {
	parts, err := readByTeam(ctx, c, teamID, c.readInbox)
	if err != nil {
		return Inbox{}, err
	}
	var out Inbox
	var first error
	successes := 0
	for _, p := range parts {
		if p.err != nil {
			if first == nil {
				first = p.err
			}
			out.Warnings = append(out.Warnings, p.err.Error())
			continue
		}
		successes++
		out.Rows = append(out.Rows, p.Rows...)
		out.Warnings = append(out.Warnings, p.Warnings...)
	}
	if successes == 0 && first != nil {
		return Inbox{}, first
	}
	return out, nil
}

type inboxRef struct {
	Scope int64 `json:"scope_id"`
	Work  int64 `json:"work_item_id"`
	Issue int64 `json:"issue_number"`
}

func (c *Client) readInbox(ctx context.Context, team Team) teamInbox {
	raw, err := c.get(ctx, fmt.Sprintf("/api/v1/agent-teams/presets/%d/summary", team.ID), nil)
	if err != nil {
		return teamInbox{err: fmt.Errorf("%s: %w", team.Name, err)}
	}
	return decodeInbox(raw, team)
}

// decodeInbox is what one team summary says needs the reader.
func decodeInbox(raw json.RawMessage, team Team) teamInbox {
	var s struct {
		ID                int64 `json:"preset_id"`
		Complete          bool  `json:"coverage_complete"`
		RemindersComplete bool  `json:"reminder_attention_complete"`
		Actions           []struct {
			inboxRef
			Kind, State string
			PR          int64 `json:"pull_request_number"`
		} `json:"human_actions"`
		Attention []struct {
			inboxRef
			Code string
		} `json:"attention"`
		Waiting []struct {
			Slot   int64 `json:"slot_id"`
			Reason string
		} `json:"waiting_input"`
		Reminders []struct {
			inboxRef
			Kind   string
			Owner  string  `json:"owner_name"`
			Slot   int64   `json:"owner_slot_id"`
			Count  int     `json:"reminder_count"`
			Cap    int     `json:"reminder_cap"`
			Issues []int64 `json:"issue_numbers"`
		} `json:"reminder_attention"`
		Supervisor *struct {
			Attention string
			Status    string
		} `json:"supervisor_observation"`
		CI []inboxRef `json:"required_ci_unreadable"`
	}
	if json.Unmarshal(raw, &s) != nil || s.ID != team.ID || s.Actions == nil || s.Attention == nil {
		return teamInbox{err: fmt.Errorf("%s: %w: invalid team summary", team.Name, ErrSchema)}
	}
	var out teamInbox
	add := func(ref inboxRef, slot int64, kind, title, detail string) {
		out.Rows = append(out.Rows, InboxRow{TeamID: team.ID, Team: team.Name, WorkID: ref.Work, IssueNumber: ref.Issue, SlotID: slot, Supervisor: kind == "supervisor", Title: title, Detail: detail, Key: fmt.Sprintf("%d/%d/%d/%d/%d/%s", team.ID, ref.Scope, ref.Work, ref.Issue, slot, kind)})
	}
	covered := make(map[[2]int64]bool)
	for _, a := range s.Actions {
		if a.State != "requested" && a.State != "context_pending" {
			continue
		}
		title := map[string]string{"review_pr": "Review pull request", "merge_pr": "Merge pull request", "inspect_attempt": "Inspect stopped attempt", "inspect_checkpoint": "Inspect checkpoint", "milestone_acceptance": "Accept milestone", "pilot_decision": "Pilot decision", "scope_clarification": "Clarify scope", "provide_evidence": "Provide evidence"}[a.Kind]
		if title == "" {
			title = "Human decision requested"
		}
		detail := "Requested"
		if a.State == "context_pending" {
			detail = "Details pending"
		}
		if a.PR > 0 {
			detail += fmt.Sprintf(" · PR #%d", a.PR)
		}
		add(a.inboxRef, 0, a.Kind, title, detail)
		covered[[2]int64{a.Scope, a.Issue}] = true
	}
	for _, a := range s.Attention {
		if a.Issue <= 0 || covered[[2]int64{a.Scope, a.Issue}] {
			continue
		}
		title := map[string]string{"attempt_stopped": "Inspect stopped attempt", "recovery_decision": "Decide how to recover", "human_review": "Human review requested"}[a.Code]
		if title != "" {
			add(a.inboxRef, 0, a.Code, title, "")
		}
	}
	for _, w := range s.Waiting {
		if w.Slot <= 0 {
			continue
		}
		reason := map[string]string{"question": "Question", "trust": "Trust prompt", "sign_in": "Sign-in", "provider_refusal": "Provider refusal"}[w.Reason]
		if reason == "" {
			reason = "Reason not reported"
		}
		title := "Waiting for input"
		if w.Reason == "provider_refusal" {
			title = "Blocked by provider"
		}
		add(inboxRef{}, w.Slot, "input", title, fmt.Sprintf("Slot #%d · %s", w.Slot, reason))
	}
	for _, r := range s.Reminders {
		title := map[string]string{"workspace_release": "Release workspace", "backlog_reconcile": "Reconcile backlog"}[r.Kind]
		if title == "" {
			continue
		}
		detail := fmt.Sprintf("Reminder %d of %d", r.Count, r.Cap)
		if owner := strings.TrimSpace(Plain(r.Owner)); owner != "" {
			detail += " · " + owner
		}
		if len(r.Issues) > 0 {
			detail += fmt.Sprintf(" · %d issues", len(r.Issues))
		}
		add(r.inboxRef, 0, fmt.Sprintf("%s/%d", r.Kind, r.Slot), title, detail)
	}
	if v := s.Supervisor; v != nil && strings.TrimSpace(Plain(v.Attention)) != "" {
		add(inboxRef{}, 0, "supervisor", Plain(v.Attention), "Supervisor: "+Plain(v.Status))
	}
	for _, r := range s.CI {
		add(r, 0, "ci", "Required checks unreadable", "Check GitHub access")
	}
	if !s.Complete || !s.RemindersComplete || s.Waiting == nil || s.Reminders == nil {
		out.Warnings = []string{team.Name + ": some observations unavailable"}
	}
	return out
}
