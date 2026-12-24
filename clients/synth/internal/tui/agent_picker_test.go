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
	if c.panesTeam != 42 || !strings.Contains(m.view(), "> Builder") || !strings.Contains(m.view(), "Enter watch") {
		t.Fatal(m.view())
	}
	m.key("up", epoch)
	if !strings.Contains(m.view(), "> Reviewer") {
		t.Fatal(m.view())
	}
	m.Update(agentDetached{m.agents, errors.New("bridge unavailable")})
	if v := m.view(); !strings.Contains(v, "Attach failed") || !strings.Contains(v, "> Reviewer") {
		t.Fatal(v)
	}
	m.Update(agentDetached{m.agents, nil})
	if v := m.view(); !strings.Contains(v, "> Reviewer") || !strings.Contains(v, "Enter watch") || strings.Contains(v, "Attach failed") {
		t.Fatal(v)
	}
	// The terminal joins its own cleanup errors to the reason.
	m.Update(agentDetached{m.agents, errors.Join(factory.ErrTerminalRefused, errors.New("cleanup detail"))})
	if v := m.view(); !strings.Contains(v, "The factory refused this terminal. Open it again.") || strings.Contains(v, "Attach failed") || strings.Contains(v, "cleanup detail") {
		t.Fatal(v)
	}
	m.Update(agentDetached{m.agents, nil})
	if v := m.view(); strings.Contains(v, "factory refused") {
		t.Fatal(v)
	}
	m.key("esc", epoch)
	if m.agents != nil || !m.panes.open[paneDetails] || m.selected.work.ID != 611 {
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
	if m.key("enter", epoch) != nil || !strings.Contains(m.view(), "No live agent panes") {
		t.Fatal(m.view())
	}
}

func TestAgentTerminalShowsMetadataForSelectedPane(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	m, c := testModel(t, 0)
	m.width, m.height = 140, 24
	c.panes = []factory.AgentPane{
		{Name: "Builder", Pane: "%7", Model: "launch-model", Effort: "high", Platform: "bedrock", MetadataSource: "At launch"},
		{Name: "Reviewer", Pane: "%9", Model: "configured-model", MetadataSource: "Slot config"},
		{Name: "Ad hoc", Pane: "%11"},
	}
	m.receiveAgents(m.key("m", epoch)().(agentResult))
	for _, want := range []string{"MODEL", "EFFORT", "At launch · Model: launch-model", "Effort: high", "Platform: bedrock", "Subscription: not reported"} {
		if !strings.Contains(m.view(), want) {
			t.Fatalf("missing %q:\n%s", want, m.view())
		}
	}
	m.width, m.height = 42, 12
	m.key("down", epoch)
	if v := m.view(); !strings.Contains(v, "Slot config · Model: configured-model") || strings.Contains(v, "bedrock") || !strings.Contains(v, "> Reviewer") {
		t.Fatal(v)
	}
	m.key("down", epoch)
	if v := m.view(); !strings.Contains(v, "Provider settings not reported") || strings.Contains(v, "Slot config") {
		t.Fatal(v)
	}
}
