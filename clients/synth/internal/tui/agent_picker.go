package tui

import (
	"context"
	"fmt"
	"strings"

	tea "github.com/charmbracelet/bubbletea"
	"github.com/charmbracelet/x/ansi"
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
		scope = s.TeamLabel
		if scope == "" {
			scope = fmt.Sprintf("Team #%d", a.team)
		}
	}
	lines := []string{panelTitle(p, "Agent terminals", scope, w)}
	bottom := h - 1
	rails := frameRails(h, h-2)
	if rails {
		lines = append(lines, frameRule(p, "━", w))
		bottom--
	}
	add := func(line string) {
		if len(lines) < bottom {
			lines = append(lines, clip(line, w))
		}
	}
	if h >= 7 {
		add(p.apply(quiet, "Enter watches without sending keys. Ctrl-] returns to this list."))
	}
	if a.err != nil {
		add(p.apply(danger, plain(a.err.Error())))
	}
	if a.cancel != nil {
		add("Discovering live agents…")
	} else if len(a.panes) == 0 && a.err == nil {
		add("No live agent panes in this scope.")
	}
	// Reserve the pane ID even when long agent names or tmux targets don't fit.
	paneWidth := min(8, w/4)
	providerWidth, modelWidth, effortWidth, targetWidth := 0, 0, 0, 0
	if w >= 48 {
		providerWidth = min(16, w/5)
	}
	if w >= 82 {
		modelWidth, effortWidth = min(28, w/4), 8
	}
	if w >= 130 {
		targetWidth = min(30, w/5)
	}
	nameWidth := max(1, w-4-paneWidth)
	for _, field := range []int{providerWidth, modelWidth, effortWidth, targetWidth} {
		if field > 0 {
			nameWidth -= field + 2
		}
	}
	row := func(c ink, name, provider, model, effort, target, pane string) string {
		text := pad(clip(name, nameWidth), nameWidth)
		if providerWidth > 0 {
			text += "  " + c.apply(heading, pad(clip(provider, providerWidth), providerWidth))
		}
		if modelWidth > 0 {
			text += "  " + c.apply(link, pad(clip(model, modelWidth), modelWidth))
			text += "  " + c.apply(review, pad(clip(effort, effortWidth), effortWidth))
		}
		if targetWidth > 0 {
			text += "  " + c.apply(quiet, pad(clip(target, targetWidth), targetWidth))
		}
		return text + "  " + c.apply(changes, clip(pane, paneWidth))
	}
	if len(a.panes) > 0 && bottom-len(lines) >= 3 {
		add(p.apply(quiet, "  "+row(false, "AGENT", "PROVIDER", "MODEL", "EFFORT", "TMUX TARGET", "PANE")))
	}
	var details []string
	room := bottom - len(lines)
	if len(a.panes) > 0 && room >= 3 {
		pane := a.panes[a.row]
		identity := pane.Target
		if identity == "" {
			identity = pane.Pane
		}
		if pane.Team != "" {
			identity += " · " + pane.Team
		}
		if providerWidth == 0 && pane.Provider != "" {
			identity += " · " + pane.Provider
		}
		details = append(details, p.apply(quiet, "Selected: ")+p.apply(heading, clip(identity, max(1, w-10))))
		meta := "Provider settings not reported"
		if pane.MetadataSource != "" {
			meta = pane.MetadataSource + " · Model: " + metadataValue(pane.Model) + "  Effort: " + metadataValue(pane.Effort) +
				"  Platform: " + metadataValue(pane.Platform) + "  Subscription: " + metadataValue(pane.Subscription)
		}
		for line := range strings.SplitSeq(ansi.Hardwrap(ansi.Wrap(meta, w, ""), w, true), "\n") {
			if len(details) >= room-1 {
				break // keep at least one selectable terminal
			}
			details = append(details, p.apply(quiet, line))
		}
		room -= len(details)
	}
	start := max(0, a.row-room+1)
	for i := start; i < len(a.panes) && i < start+room; i++ {
		pane := a.panes[i]
		label := row(p && i != a.row, pane.Name, pane.Provider, pane.Model, pane.Effort, pane.Target, pane.Pane)
		if i == a.row {
			add(p.selection("> "+label, w))
		} else {
			add("  " + label)
		}
	}
	for len(lines) < bottom-len(details) {
		lines = append(lines, "")
	}
	lines = append(lines, details...)
	if rails {
		lines = append(lines, frameRule(p, "─", w))
	}
	if h > 1 {
		hints := "Esc back  r refresh"
		if len(a.panes) > 0 {
			hints = "Enter watch  w interactive  ↑/↓ select  " + hints
		}
		lines = append(lines, commandBar(p, hints, w))
	}
	return strings.Join(lines, "\n")
}

func metadataValue(value string) string {
	if value == "" {
		return "not reported"
	}
	return value
}
