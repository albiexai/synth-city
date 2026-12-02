package tui

import (
	"context"
	"fmt"
	"strings"

	tea "github.com/charmbracelet/bubbletea"
	"synth.local/client/internal/agentterm"
	"synth.local/client/internal/factory"
)

type agentPicker struct {
	team, preferredTeam, preferredSlot int64
	panes                              []factory.AgentPane
	row                                int
	cancel                             context.CancelFunc
	err                                error
}

type agentResult struct {
	picker *agentPicker
	panes  []factory.AgentPane
	err    error
}
type agentDetached struct {
	picker *agentPicker
	err    error
}

func (m *model) pickAgent() tea.Cmd {
	m.closeAgents()
	work := m.selected.work
	if m.inspect != nil {
		work = m.inspect.work
	}
	team := m.query.Team
	if m.follow {
		team = work.TeamID
	}
	ctx, cancel := context.WithCancel(m.ctx)
	p := &agentPicker{team: team, preferredTeam: work.TeamID, preferredSlot: work.OwnerSlotID, cancel: cancel}
	m.agents = p
	client := m.client
	return func() tea.Msg { panes, err := client.AgentPanes(ctx, team); return agentResult{p, panes, err} }
}

func (m *model) closeAgents() {
	if p := m.agents; p != nil && p.cancel != nil {
		p.cancel()
	}
	m.agents = nil
}
func (m *model) receiveAgents(msg agentResult) {
	p := m.agents
	if p != msg.picker {
		return
	}
	p.cancel()
	p.cancel = nil
	p.panes, p.err = msg.panes, msg.err
	if p.preferredSlot > 0 {
		for i, a := range p.panes {
			if a.SlotID == p.preferredSlot && a.TeamID == p.preferredTeam {
				p.row = i
				break
			}
		}
	}
}
func (m *model) agentKey(key string) tea.Cmd {
	p := m.agents
	switch key {
	case "esc", "m":
		m.closeAgents()
	case "r":
		if p.cancel == nil {
			return m.pickAgent()
		}
	case "up", "k":
		p.row = max(0, p.row-1)
	case "down", "j":
		p.row = min(max(0, len(p.panes)-1), p.row+1)
	case "enter", "w":
		if len(p.panes) == 0 {
			return nil
		}
		pane, open, interactive := p.panes[p.row], m.openTerminal, key == "w"
		terminal := agentterm.New(m.ctx, func(ctx context.Context) (agentterm.Stream, error) {
			return open(ctx, pane, interactive)
		}, interactive)
		return tea.Exec(terminal, func(err error) tea.Msg { return agentDetached{p, err} })
	}
	return nil
}

func renderAgents(s screen, p ink) string {
	a, w, h := s.agents, s.Width, s.Height
	scope := "All teams"
	if a.team > 0 {
		scope = fmt.Sprintf("Team #%d", a.team)
	}
	lines := []string{section(p, "Agent terminals · "+scope, w)}
	add := func(line string) {
		if len(lines) < h-1 {
			lines = append(lines, clip(line, w))
		}
	}
	add(p.apply(quiet, "Enter watches without sending keys. Ctrl-] returns to this list."))
	if a.err != nil {
		add(p.apply(danger, plain(a.err.Error())))
	}
	if a.cancel != nil {
		add("Discovering live agents…")
	} else if len(a.panes) == 0 && a.err == nil {
		add("No live agent panes in this scope.")
	}
	room := max(0, h-len(lines)-1)
	start := max(0, a.row-room+1)
	for i := start; i < len(a.panes) && len(lines) < h-1; i++ {
		pane := a.panes[i]
		label := fmt.Sprintf("%s · %s · %s · %s %s", pane.Name, pane.Team, pane.Provider, pane.Target, pane.Pane)
		if i == a.row {
			add(p.selection("> "+label, w))
		} else {
			add("  " + label)
		}
	}
	for len(lines) < h-1 {
		lines = append(lines, "")
	}
	if h > 1 {
		hints := "Esc back  r refresh"
		if len(a.panes) > 0 {
			hints = "Enter watch  w interactive  ↑/↓ select  " + hints
		}
		lines = append(lines, clip(p.apply(accent, hints), w))
	}
	return strings.Join(lines, "\n")
}
