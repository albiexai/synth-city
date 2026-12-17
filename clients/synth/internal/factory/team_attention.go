package factory

import (
	"slices"
	"sort"
	"strconv"
	"strings"
	"time"
)

// AttentionReason is one reason a team needs the Director. Rows come from the
// team summary, so the destination is always that team.
type AttentionReason struct {
	Label      string
	WorkItemID int64 // Zero when the reason is team-wide.
}

// AttentionPreview lists at most three reasons. Complete is false when the
// summary left out evidence, so an empty list is then unknown, not clear.
type AttentionPreview struct {
	Reasons     []AttentionReason
	Complete    bool
	ValidUntil  time.Time // Zero when the summary reported no validity window.
	ContextNote string
}

var attentionActionLabels = map[string]string{
	"review_pr": "PR review", "merge_pr": "PR merge", "inspect_attempt": "Attempt inspection",
	"inspect_checkpoint": "Recovery decision", "milestone_acceptance": "Milestone acceptance",
	"pilot_decision": "Pilot decision", "scope_clarification": "Scope clarification", "provide_evidence": "Evidence",
}

// Dispatch attention is collected before human_actions checks current PRs and
// assessment revisions. A resolved, historical or unready action must still
// shadow that less specific dispatch observation (including an unbound issue).
var attentionDispatchGate = map[string]string{
	"review_pr": "human_review", "merge_pr": "human_review",
	"inspect_attempt": "attempt_stopped", "inspect_checkpoint": "recovery_decision",
}

type rankedReason struct {
	priority int
	reason   AttentionReason
}

func rank(a, b rankedReason) int {
	if a.priority != b.priority {
		return a.priority - b.priority
	}
	if a.reason.WorkItemID != b.reason.WorkItemID {
		if a.reason.WorkItemID < b.reason.WorkItemID {
			return -1
		}
		return 1
	}
	return strings.Compare(a.reason.Label, b.reason.Label)
}

// evidence collects the top reasons. A row it cannot read makes coverage
// unknown but never discards the reasons and notes that were readable.
type evidence struct {
	complete bool
	top      []rankedReason
	notes    map[string]bool
}

func (e *evidence) read(decode func()) (ok bool) {
	defer func() {
		if r := recover(); r != nil {
			if _, bad := r.(readError); !bad {
				panic(r)
			}
			e.complete, ok = false, false
		}
	}()
	decode()
	return true
}

func (e *evidence) rows(v any, decode func(map[string]any)) bool {
	list, ok := v.([]any)
	if !ok {
		e.complete = false
		return false
	}
	valid := true
	for _, row := range list {
		if !e.read(func() { decode(asObject(row)) }) {
			valid = false
		}
	}
	return valid
}

func (e *evidence) add(priority int, label string, item, issue *int64) {
	if issue != nil {
		label += " · #" + strconv.FormatInt(*issue, 10)
	}
	entry := rankedReason{priority, AttentionReason{Label: Plain(label)}}
	if item != nil {
		entry.reason.WorkItemID = *item
	}
	// One destination per item; distinct team-wide reasons can share the team.
	prior := slices.IndexFunc(e.top, func(r rankedReason) bool {
		return r.reason.WorkItemID == entry.reason.WorkItemID && (item != nil || r.reason.Label == entry.reason.Label)
	})
	if prior >= 0 {
		if rank(entry, e.top[prior]) >= 0 {
			return
		}
		e.top = slices.Delete(e.top, prior, prior+1)
	} else if len(e.top) == 3 && rank(entry, e.top[2]) >= 0 {
		return
	}
	e.top = append(e.top, entry)
	sort.SliceStable(e.top, func(i, j int) bool { return rank(e.top[i], e.top[j]) < 0 })
	if len(e.top) > 3 {
		e.top = e.top[:3]
	}
}

func (e *evidence) finish(validUntil time.Time) AttentionPreview {
	p := AttentionPreview{Complete: e.complete, ValidUntil: validUntil}
	for _, r := range e.top {
		p.Reasons = append(p.Reasons, r.reason)
	}
	notes := make([]string, 0, len(e.notes))
	for n := range e.notes {
		notes = append(notes, n)
	}
	sort.Strings(notes)
	p.ContextNote = strings.Join(notes, " · ")
	return p
}

type issueKey struct{ gate, scope, issue int64 }

// teamAttention ports the Android team attention preview rule for rule.
func teamAttention(data map[string]any, now time.Time) AttentionPreview {
	coverage, isList := data["coverage_reason"].([]any)
	_, hasReminders := data["reminder_attention_complete"]
	e := &evidence{notes: map[string]bool{}, complete: data["coverage_complete"] == true && data["next_actor_coverage_complete"] == true &&
		isList && len(coverage) == 0 && (!hasReminders || data["reminder_attention_complete"] == true)}
	var deadline time.Time
	e.read(func() {
		checked, until := parseInstant(data["checked_at"], false), parseInstant(data["valid_until"], false)
		if checked.After(now) || !until.After(checked) {
			reject()
		}
		deadline = until
		if !until.After(now) {
			e.complete = false
		}
	})

	gates := []string{"human_review", "attempt_stopped", "recovery_decision"}
	gateID := func(name string) int64 { return int64(slices.Index(gates, name)) + 1 }
	handledIssues := map[issueKey]bool{}
	handledItems := map[[2]int64]bool{}
	actions := data["human_actions"]
	actionsValid := e.rows(actions, func(row map[string]any) {
		kind, _ := row["kind"].(string)
		label := attentionActionLabels[kind]
		if label == "" {
			reject()
		}
		scope, issue, item := positiveID(row["scope_id"]), positiveID(row["issue_number"]), optionalID(row["work_item_id"])
		if gate := attentionDispatchGate[kind]; gate != "" {
			handledIssues[issueKey{gateID(gate), scope, issue}] = true
			if item != nil {
				handledItems[[2]int64{gateID(gate), *item}] = true
			}
		}
		current, ok := row["assessment_current"].(bool)
		if !ok || (row["source"] != "leader" && row["source"] != "dispatch") {
			reject()
		}
		switch row["state"] {
		case "historical", "resolved":
		case "waiting_for_prerequisites":
			if !current {
				e.complete = false
			}
		case "pr_identity_unavailable", "pr_unavailable", "head_changed":
			e.complete = false
		case "requested", "context_pending":
			if !current {
				reject()
			}
			if row["state"] == "context_pending" {
				e.complete = false
				e.add(1, label+" details pending", item, &issue)
			} else {
				e.add(0, label+" requested", item, &issue)
			}
		default:
			reject()
		}
	})

	hold, hasHold := data["hold_code"]
	if !hasHold {
		e.complete = false
	}
	switch hold {
	case nil:
	case "hold":
		e.add(4, "Team on hold", nil, nil)
	case "recovery_only":
		e.add(4, "Team in recovery-only mode", nil, nil)
	default: // Includes hold_unavailable: not evidence that a hold exists.
		e.complete = false
	}
	attentionValid := e.rows(data["attention"], func(row map[string]any) {
		code := requiredString(row["code"])
		item, scope, issue := optionalID(row["work_item_id"]), optionalID(row["scope_id"]), optionalID(row["issue_number"])
		switch code {
		case "hold", "recovery_only", "hold_unavailable":
			if code != hold || code == "hold_unavailable" {
				reject()
			}
		case "unanswered_request_incomplete":
			e.complete = false
		case "team_idle", "unanswered_request": // Not Director asks.
		case "human_review", "attempt_stopped", "recovery_decision":
			if item == nil && (issue == nil || scope == nil) {
				reject()
			}
			gate := gateID(code)
			if !actionsValid || (item != nil && handledItems[[2]int64{gate, *item}]) ||
				(scope != nil && issue != nil && handledIssues[issueKey{gate, *scope, *issue}]) {
				return
			}
			label := map[string]string{"human_review": "PR review requested", "attempt_stopped": "Attempt stopped"}[code]
			if label == "" {
				label = "Recovery decision needed"
			}
			e.add(2, label, item, issue)
		case "owner_stalled":
			// An owner stall can coincide with a stopped attempt whose next step
			// is the Leader's. Only the explicit decision gate is a Director row.
			if item == nil {
				reject()
			}
			e.notes["Work owner stalled"] = true
		case "observation_pause":
			if item == nil {
				reject()
			}
			e.add(3, "Observation paused", item, issue)
		case "milestone_routing_conflict":
			if scope == nil {
				reject()
			}
			e.add(3, "Milestone claimed by multiple teams", nil, nil)
		default:
			reject()
		}
	})
	e.rows(data["required_ci_unreadable"], func(row map[string]any) {
		if reason, _ := row["reason"].(string); row["code"] != "required_ci_unreadable" ||
			!slices.Contains([]string{"permission_missing", "workflow_missing", "api_error", "unknown"}, reason) {
			reject()
		}
		positiveID(row["scope_id"])
		item, issue := positiveID(row["work_item_id"]), positiveID(row["issue_number"])
		e.add(2, "Required CI cannot be read", &item, &issue)
	})
	e.rows(data["waiting_input"], func(row map[string]any) {
		slot := positiveID(row["slot_id"])
		reason, _ := row["reason"].(string)
		refusal := reason == "provider_refusal"
		want := "Waiting for input"
		if refusal {
			want = "Blocked: provider refusal"
		}
		if row["label"] != nil && row["label"] != want {
			reject()
		}
		if refusal {
			e.notes["Provider refused a member request"] = true
			return
		}
		wait := map[string]string{"question": "has an unanswered prompt", "sign_in": "is waiting for sign-in", "trust": "is waiting for workspace trust"}[reason]
		if wait == "" {
			reject()
		}
		e.add(5, "Member in slot "+strconv.FormatInt(slot, 10)+" "+wait, nil, nil)
	})
	actors, isActors := data["next_actors"].([]any)
	if !isActors || slices.ContainsFunc(actors, func(v any) bool {
		return !slices.Contains([]any{"owner", "leader", "reviewer", "operator", "controller"}, v)
	}) {
		e.complete = false
	}
	// `operator` is also emitted for gates whose current PR is unavailable or
	// not ready. Never turn a suppressed action back into a generic request.
	if isActors && slices.Contains(actors, any("operator")) && len(e.top) == 0 {
		list, isActions := actions.([]any)
		if actionsValid && isActions && len(list) == 0 && attentionValid && hold == nil && hasHold {
			e.add(6, "Director is the next actor", nil, nil)
		} else {
			e.complete = false
		}
	}
	return e.finish(deadline)
}
