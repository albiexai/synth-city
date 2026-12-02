package tui

import (
	"context"
	"errors"
	"strings"
	"testing"

	"synth.local/client/internal/factory"
)

func TestAgentPickerScopeAndReturn(t *testing.T) {
	m, c := testModel(t, 0)
	m.width, m.height = 96, 18
	w := row(611, "active")
	w.TeamID, w.OwnerSlotID = 42, 7
	sendPage(m, epoch, w)
	m.key("enter", epoch)
	c.panes = []factory.AgentPane{{Name: "Reviewer", TeamID: 42, SlotID: 1, Pane: "%5"}, {Name: "Builder", TeamID: 42, SlotID: 7, Pane: "%6"}}
	msg := m.key("m", epoch)().(agentResult)
	m.receiveAgents(msg)
	if c.panesTeam != 42 || !strings.Contains(m.View(), "> Builder") || !strings.Contains(m.View(), "Enter watch") {
		t.Fatal(m.View())
	}
	m.key("up", epoch)
	if !strings.Contains(m.View(), "> Reviewer") {
		t.Fatal(m.View())
	}
	m.Update(agentDetached{m.agents, errors.New("bridge unavailable")})
	if v := m.View(); !strings.Contains(v, "Attach failed") || !strings.Contains(v, "> Reviewer") {
		t.Fatal(v)
	}
	m.Update(agentDetached{m.agents, nil})
	if v := m.View(); !strings.Contains(v, "> Reviewer") || !strings.Contains(v, "Enter watch") || strings.Contains(v, "Attach failed") {
		t.Fatal(v)
	}
	m.key("esc", epoch)
	if m.agents != nil || m.inspect == nil || m.inspect.id != 611 || m.selected.work.ID != 611 {
		t.Fatal("detach lost inspection")
	}
}
func TestAgentPickerEmptyAndLateDiscovery(t *testing.T) {
	m, c := testModel(t, 0)
	m.width, m.height = 90, 12
	c.panes = []factory.AgentPane{{Name: "Agent", Pane: "%3"}}
	discovery := m.key("m", epoch)
	result := discovery().(agentResult)
	m.key("esc", epoch)
	if c.lastCtx.Err() != context.Canceled {
		t.Fatal("discovery not cancelled")
	}
	m.key("m", epoch)
	m.receiveAgents(result)
	if len(m.agents.panes) != 0 {
		t.Fatal("stale discovery reused")
	}
	m.receiveAgents(agentResult{m.agents, nil, nil})
	if m.key("enter", epoch) != nil || !strings.Contains(m.View(), "No live agent panes") {
		t.Fatal(m.View())
	}
}
