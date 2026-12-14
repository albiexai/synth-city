package factory

import (
	"encoding/json"
	"fmt"
	"net/http"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

// The cases follow the team cases of clients/mobile/test/attention_projection_test.dart.
// The Android Overview cases have no TUI twin.

var attentionNow = time.Date(2026, 9, 30, 12, 0, 0, 0, time.UTC)

type wire = map[string]any

func teamWire() wire {
	return wire{
		"preset_id": 8, "checked_at": attentionNow.Format(time.RFC3339), "valid_until": attentionNow.Add(15 * time.Second).Format(time.RFC3339),
		"coverage_complete": true, "coverage_reason": []any{}, "hold_code": nil, "next_actor_coverage_complete": true,
		"next_actors": []any{}, "attention": []any{}, "waiting_input": []any{}, "human_actions": []any{}, "required_ci_unreadable": []any{},
	}
}

func actionWire(fields wire) wire {
	a := wire{"scope_id": 9, "issue_number": 3, "work_item_id": 54, "kind": "review_pr", "state": "requested", "assessment_current": true, "source": "dispatch"}
	for k, v := range fields {
		a[k] = v
	}
	return a
}

func previewOf(t *testing.T, data wire) AttentionPreview {
	t.Helper()
	raw, err := json.Marshal(data)
	if err != nil {
		t.Fatal(err)
	}
	obj, ok := decodeObject(raw)
	if !ok {
		t.Fatal("not an object")
	}
	return teamAttention(obj, attentionNow)
}

func rowsOf(p AttentionPreview) []string {
	var rows []string
	for _, r := range p.Reasons {
		rows = append(rows, fmt.Sprintf("%s|%d", r.Label, r.WorkItemID))
	}
	return rows
}

func TestTeamAttentionFollowsAndroidCases(t *testing.T) {
	check := func(t *testing.T, got AttentionPreview, complete bool, rows ...string) {
		t.Helper()
		if got.Complete != complete || !slices.Equal(rowsOf(got), rows) {
			t.Fatalf("complete=%v rows=%q, want complete=%v rows=%q (note %q)", got.Complete, rowsOf(got), complete, rows, got.ContextNote)
		}
	}

	t.Run("terminal or unready actions shadow dispatch mirrors, not other repositories", func(t *testing.T) {
		for _, state := range []string{"historical", "resolved", "waiting_for_prerequisites", "head_changed", "pr_unavailable", "pr_identity_unavailable"} {
			team := teamWire()
			team["human_actions"] = []any{actionWire(wire{"work_item_id": nil, "state": state, "assessment_current": state != "historical"})}
			team["attention"] = []any{
				wire{"code": "human_review", "scope_id": 9, "issue_number": 3, "work_item_id": 54},
				wire{"code": "human_review", "scope_id": 10, "issue_number": 3, "work_item_id": 55},
			}
			team["next_actors"] = []any{"operator"}
			if got := rowsOf(previewOf(t, team)); !slices.Equal(got, []string{"PR review requested · #3|55"}) {
				t.Errorf("%s: %q", state, got)
			}
			team["attention"] = []any{}
			if got := previewOf(t, team); len(got.Reasons) != 0 {
				t.Errorf("%s: a generic operator fallback appeared: %q", state, rowsOf(got))
			}
		}
	})

	t.Run("item, unbound action and current team keep their identities, ranked", func(t *testing.T) {
		team := teamWire()
		team["human_actions"] = []any{actionWire(nil), actionWire(nil), actionWire(wire{"work_item_id": nil, "issue_number": 90, "kind": "scope_clarification"})}
		team["attention"] = []any{wire{"code": "human_review", "scope_id": 9, "issue_number": 3, "work_item_id": 54}, wire{"code": "hold"}}
		team["hold_code"], team["next_actors"] = "hold", []any{"operator"}
		check(t, previewOf(t, team), true, "Scope clarification requested · #90|0", "PR review requested · #3|54", "Team on hold|0")
	})

	t.Run("context pending is partial; unknown or obsolete action implies no gate", func(t *testing.T) {
		team := teamWire()
		team["human_actions"] = []any{actionWire(wire{"state": "context_pending"})}
		got := previewOf(t, team)
		if got.Complete || len(got.Reasons) != 1 || !strings.Contains(got.Reasons[0].Label, "details pending") {
			t.Fatalf("pending: %+v", got)
		}
		for _, action := range []wire{
			actionWire(wire{"assessment_current": false}), actionWire(wire{"state": "future"}), actionWire(wire{"kind": "future"}),
			actionWire(wire{"source": "unknown"}), actionWire(wire{"assessment_current": nil}),
		} {
			team["human_actions"] = []any{action}
			team["attention"] = []any{wire{"code": "human_review", "work_item_id": 54}}
			team["next_actors"] = []any{"operator"}
			check(t, previewOf(t, team), false)
		}
	})

	t.Run("an escalated owner does not resurrect a historical stopped attempt", func(t *testing.T) {
		team := teamWire()
		team["human_actions"] = []any{actionWire(wire{"kind": "inspect_attempt", "state": "historical", "assessment_current": false})}
		team["attention"] = []any{
			wire{"code": "attempt_stopped", "scope_id": 9, "issue_number": 3, "work_item_id": 54},
			wire{"code": "owner_stalled", "scope_id": 9, "issue_number": 3, "work_item_id": 54},
		}
		team["next_actors"] = []any{"operator"}
		got := previewOf(t, team)
		check(t, got, false)
		if !strings.Contains(got.ContextNote, "Work owner stalled") {
			t.Errorf("note %q", got.ContextNote)
		}
	})

	t.Run("interactive prompts differ from a provider refusal or an agent turn", func(t *testing.T) {
		team := teamWire()
		team["attention"] = []any{wire{"code": "team_idle"}, wire{"code": "unanswered_request"}}
		team["next_actors"] = []any{"owner", "leader", "reviewer", "controller"}
		team["waiting_input"] = []any{wire{"slot_id": 77, "reason": "provider_refusal", "label": "Blocked: provider refusal"}}
		refused := previewOf(t, team)
		if len(refused.Reasons) != 0 || !strings.Contains(refused.ContextNote, "Provider refused") {
			t.Fatalf("refusal: %+v", refused)
		}
		for _, reason := range []string{"sign_in", "trust", "question"} {
			team["waiting_input"] = []any{wire{"slot_id": 77, "reason": reason, "label": "Waiting for input", "prompt": "private wire text"}}
			got := previewOf(t, team)
			if len(got.Reasons) != 1 || got.Reasons[0].WorkItemID != 0 || !strings.Contains(got.Reasons[0].Label, "slot 77") || strings.Contains(got.Reasons[0].Label, "private") {
				t.Errorf("%s: %+v", reason, got.Reasons)
			}
		}
		next := teamWire()
		next["next_actors"] = []any{"owner", "operator"}
		check(t, previewOf(t, next), true, "Director is the next actor|0")
	})

	t.Run("unreadable CI names the work item, not the issue, actor, PR or scope", func(t *testing.T) {
		team := teamWire()
		team["required_ci_unreadable"] = []any{wire{"code": "required_ci_unreadable", "scope_id": 9, "issue_number": 70, "work_item_id": 99, "actor_id": 43, "pr_number": 11, "reason": "permission_missing"}}
		check(t, previewOf(t, team), true, "Required CI cannot be read · #70|99")
	})

	t.Run("all six sources and the flags are needed for a known empty state", func(t *testing.T) {
		clear := previewOf(t, teamWire())
		check(t, clear, true)
		if !clear.ValidUntil.Equal(attentionNow.Add(15 * time.Second)) {
			t.Errorf("valid until %v", clear.ValidUntil)
		}
		for _, field := range []string{"checked_at", "valid_until", "hold_code", "coverage_complete", "next_actor_coverage_complete", "coverage_reason",
			"attention", "required_ci_unreadable", "waiting_input", "human_actions", "next_actors"} {
			team := teamWire()
			delete(team, field)
			if previewOf(t, team).Complete {
				t.Errorf("missing %s still looks complete", field)
			}
		}
		for field, bad := range map[string]any{
			"coverage_complete": false, "next_actor_coverage_complete": false, "reminder_attention_complete": false,
			"coverage_reason": []any{wire{"code": "pause_limit"}}, "hold_code": "hold_unavailable", "next_actors": []any{"future"},
			"attention": []any{wire{"code": "unanswered_request_incomplete"}}, "waiting_input": nil,
			"required_ci_unreadable": []any{wire{"code": "required_ci_unreadable", "work_item_id": -1}}, "human_actions": 7,
			"valid_until": attentionNow.Format(time.RFC3339), "checked_at": "2026-02-31T12:00:00Z",
		} {
			team := teamWire()
			team[field] = bad
			if previewOf(t, team).Complete {
				t.Errorf("bad %s still looks complete", field)
			}
		}
		for field, bad := range map[string]any{"hold_code": 0, "checked_at": "2026-09-30T12:00:01Z", "valid_until": "2026-09-30T12:00:30"} {
			team := teamWire()
			team[field] = bad
			if previewOf(t, team).Complete {
				t.Errorf("bad %s (%v) still looks complete", field, bad)
			}
		}
		team := teamWire()
		team["checked_at"], team["valid_until"], team["human_actions"] = "2026-09-30T11:59:30Z", attentionNow.Format(time.RFC3339), []any{actionWire(nil)}
		expired := previewOf(t, team)
		check(t, expired, false, "PR review requested · #3|54")
		if !expired.ValidUntil.Equal(attentionNow) {
			t.Errorf("expired window %v", expired.ValidUntil)
		}
	})
}

func TestTeamAttentionNeverCrashesOnUnreadableValues(t *testing.T) {
	odd := []any{[]any{"x"}, wire{"x": 1}}
	for _, v := range odd {
		for name, mutate := range map[string]func(wire){
			"waiting_input reason": func(w wire) { w["waiting_input"] = []any{wire{"slot_id": 1, "reason": v}} },
			"action kind":          func(w wire) { w["human_actions"] = []any{actionWire(wire{"kind": v})} },
			"action state":         func(w wire) { w["human_actions"] = []any{actionWire(wire{"state": v})} },
			"action source":        func(w wire) { w["human_actions"] = []any{actionWire(wire{"source": v})} },
			"hold_code":            func(w wire) { w["hold_code"] = v },
			"attention code":       func(w wire) { w["attention"] = []any{wire{"code": v}} },
			"next_actors entry":    func(w wire) { w["next_actors"] = []any{v} },
			"CI reason":            func(w wire) { w["required_ci_unreadable"] = []any{wire{"code": "required_ci_unreadable", "reason": v}} },
		} {
			team := teamWire()
			mutate(team)
			if previewOf(t, team).Complete {
				t.Errorf("%s = %v still looks complete", name, v)
			}
		}
	}
}

func TestTeamSummaryJudgesValidityWhenTheResponseArrives(t *testing.T) {
	start := attentionNow
	team := teamWire()
	// The controller stamps the summary while it handles the request, so the stamp is later than a clock read before the request.
	team["checked_at"], team["valid_until"] = start.Add(2*time.Second).Format(time.RFC3339), start.Add(17*time.Second).Format(time.RFC3339)
	team["human_actions"] = []any{actionWire(nil)}
	body, err := json.Marshal(team)
	if err != nil {
		t.Fatal(err)
	}
	var responded atomic.Bool
	c := serve(t, func(w http.ResponseWriter, r *http.Request) {
		responded.Store(true)
		w.Write(body)
	})
	clock := func() time.Time {
		if responded.Load() {
			return start.Add(3 * time.Second)
		}
		return start
	}
	s, err := c.TeamSummary(t.Context(), 8, clock)
	if err != nil || !s.Attention.Complete || len(s.Attention.Reasons) != 1 || s.Attention.ValidUntil.IsZero() {
		t.Fatalf("a summary stamped after the read began lost its reasons: %+v, %v", s.Attention, err)
	}
}
