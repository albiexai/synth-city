package tui

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"synth.local/client/internal/factory"
	"testing"
	"time"
)

type previewReader struct {
	*script
	pane factory.AgentPane
	ctx  context.Context
	text string
	err  error
}

func (r *previewReader) PreviewPane(ctx context.Context, pane factory.AgentPane) (string, error) {
	r.ctx, r.pane = ctx, pane
	return r.text, r.err
}

func TestPreviewFocusScrollRefreshAndLateResult(t *testing.T) {
	m, c := testModel(t, 0)
	m.width, m.height = 80, 6
	reader := &previewReader{script: c, text: "one\ntwo\nthree\nfour\nfive\nsix"}
	m.client = reader
	c.panes = []factory.AgentPane{{Name: "A", Pane: "%1", TeamID: 3, SlotID: 1}, {Name: "B", Pane: "%2", TeamID: 3, SlotID: 2}}
	m.receiveAgents(m.pickAgentFor(3, 2)().(agentResult))
	v := m.key("v", epoch)().(previewResult)
	if reader.pane != c.panes[1] || !m.agentRefreshDue().IsZero() {
		t.Fatal("wrong pane or list polling during preview")
	}
	for _, key := range []string{"w", "enter"} {
		if m.key(key, epoch) != nil {
			t.Fatalf("%s attached while previewing", key)
		}
	}
	m.receivePreview(v)
	if got := m.View(); !strings.Contains(got, "one") || strings.Contains(got, "six") {
		t.Fatal(got)
	}
	m.key("pgdown", epoch)
	if got := m.View(); strings.Contains(got, "one") || !strings.Contains(got, "six") {
		t.Fatal(got)
	}
	reader.err = errors.New("offline")
	m.receivePreview(m.key("r", epoch)().(previewResult))
	if got := m.View(); !strings.Contains(got, "Preview failed") || strings.Contains(got, "six") {
		t.Fatal(got)
	}
	late := m.key("r", epoch)().(previewResult)
	m.key("esc", epoch)
	if reader.ctx.Err() != context.Canceled || !strings.Contains(m.View(), "> B") {
		t.Fatal("preview did not return to selected row")
	}
	reader.err = nil
	reader.text = "new snapshot"
	m.receivePreview(m.key("v", epoch)().(previewResult))
	m.receivePreview(late)
	if got := m.View(); !strings.Contains(got, "new snapshot") || strings.Contains(got, "offline") {
		t.Fatal(got)
	}
}

func TestScopedPickerRequiresUniqueSelectionAndPreservesRefresh(t *testing.T) {
	m, c := testModel(t, 0)
	m.width, m.height = 80, 16
	a := factory.AgentPane{Pane: "%1", TeamID: 8, SlotID: 1, Name: "Alpha"}
	b := factory.AgentPane{Pane: "%2", TeamID: 8, SlotID: 1, Name: "Beta"}
	c.panes = []factory.AgentPane{a, b}
	m.receiveAgents(m.pickAgentFor(8, 1)().(agentResult))
	if !strings.Contains(m.View(), "choose manually") || m.key("enter", epoch) != nil || m.key("v", epoch) != nil {
		t.Fatal(m.View())
	}
	m.key("down", epoch)
	m.key("down", epoch)
	c.panes = []factory.AgentPane{b, a}
	m.receiveAgents(m.key("r", epoch)().(agentResult))
	if c.panesTeam != 8 || !strings.Contains(m.View(), "> Beta") {
		t.Fatal(m.View())
	}
	due := m.agentRefreshDue()
	if due.Sub(m.agents.refreshed).Seconds() != 10 {
		t.Fatal(due)
	}
	result := m.refreshAgents()().(agentResult)
	result.err = errors.New("unavailable")
	result.panes = nil
	m.receiveAgents(result)
	if got := m.View(); !strings.Contains(got, "> Beta") || !strings.Contains(got, "unavailable") {
		t.Fatal(got)
	}
	c.panes = []factory.AgentPane{a}
	m.receiveAgents(m.refreshAgents()().(agentResult))
	if m.key("w", epoch) != nil || !strings.Contains(m.View(), "choose manually") {
		t.Fatal("refresh silently retargeted selection")
	}
}

func TestPaneActivityRowsAndCompactExpiry(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	var activity factory.PaneActivity
	const observed = `{"activity_state":"idle","activity_reason":"native_input_wait","waiting_input":{"label":"Waiting for input","reason":"question","observed_at":"2026-01-01T12:00:00Z"},"checked_at":"2026-01-01T12:00:00Z","valid_until":"2026-01-01T12:00:15Z"}`
	if err := json.Unmarshal([]byte(observed), &activity); err != nil {
		t.Fatal(err)
	}
	m, c := testModel(t, 0)
	m.width, m.height = 80, 14
	c.panes = []factory.AgentPane{{Name: "Builder", Pane: "%4", Activity: activity}, {Name: "Reviewer", Pane: "%8"}}
	m.receiveAgents(m.pickAgent()().(agentResult))
	now := activity.ValidUntil.Add(-time.Second)
	if !m.agentExpiry(now).Equal(activity.ValidUntil) {
		t.Fatal("missing expiry deadline")
	}
	v := render(m.screen(now))
	if strings.Count(v, "Waiting for input") != 2 || !strings.Contains(v, "Unknown") || !strings.Contains(v, "Question") {
		t.Fatal(v)
	}
	m.width, m.height = 34, 8
	v = render(m.screen(now))
	if !strings.Contains(v, "Question") || !strings.Contains(v, "12:00:15Z") {
		t.Fatal(v)
	}
	v = render(m.screen(activity.ValidUntil))
	if strings.Contains(v, "Waiting for input") || !strings.Contains(v, "Observation expired") {
		t.Fatal(v)
	}
}
