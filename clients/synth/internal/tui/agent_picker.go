package tui

import (
	"context"
	"fmt"
	"strings"
	"time"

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
	scoped                             bool
	preview                            *panePreview
	refreshed                          time.Time
	hasSnapshot                        bool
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
	work := m.selected.work
	if m.inspect != nil {
		work = m.inspect.work
	}
	team := m.query.Team
	if m.follow {
		team = work.TeamID
	}
	return m.discoverAgents(team, work.TeamID, work.OwnerSlotID, false)
}

func (m *model) pickAgentFor(team, slot int64) tea.Cmd {
	return m.discoverAgents(team, team, slot, true)
}

func (m *model) discoverAgents(team, preferredTeam, slot int64, scoped bool) tea.Cmd {
	m.closeAgents()
	ctx, cancel := context.WithCancel(m.ctx)
	p := &agentPicker{team: team, preferredTeam: preferredTeam, preferredSlot: slot, scoped: scoped, cancel: cancel}
	return m.readAgents(p, ctx)
}

func (m *model) readAgents(p *agentPicker, ctx context.Context) tea.Cmd {
	m.agents = p
	team := p.team
	client := m.client
	return func() tea.Msg { panes, err := client.AgentPanes(ctx, team); return agentResult{p, panes, err} }
}

func (m *model) agentRefreshDue() time.Time {
	p := m.agents
	if m.frozen || p == nil || p.preview != nil || p.cancel != nil {
		return time.Time{}
	}
	return p.refreshed.Add(max(m.interval, 10*time.Second))
}

func (m *model) refreshAgents() tea.Cmd {
	if m.agents == nil || m.agents.preview != nil || m.agents.cancel != nil {
		return nil
	}
	p := *m.agents // new identity rejects responses from an abandoned request
	ctx, cancel := context.WithCancel(m.ctx)
	p.cancel = cancel
	return m.readAgents(&p, ctx)
}

func (m *model) closeAgents() {
	if m.agents != nil {
		m.agents.closePreview()
	}
	if p := m.agents; p != nil && p.cancel != nil {
		p.cancel()
	}
	m.agents = nil
}
func (m *model) receiveAgents(msg agentResult) {
	p := m.agents
	if p == nil || p != msg.picker || p.cancel == nil {
		return
	}
	p.cancel()
	p.cancel = nil
	p.refreshed, p.err = time.Now(), msg.err
	if msg.err != nil {
		if p.hasSnapshot {
			p.err = fmt.Errorf("Refresh failed (showing last list): %w", msg.err)
		}
		return
	}
	previous := p.panes
	p.panes = msg.panes
	if p.hasSnapshot && len(previous) != 0 {
		old := p.row
		p.row = -1
		if old >= 0 {
			selected := previous[old]
			for i, pane := range p.panes {
				if pane.Pane == selected.Pane && pane.Target == selected.Target && pane.TeamID == selected.TeamID && pane.SlotID == selected.SlotID {
					p.row = i
					break
				}
			}
		}
		return
	}
	p.hasSnapshot = true
	p.row = 0
	if p.preferredSlot > 0 || p.scoped {
		p.row = -1
		if p.preferredSlot > 0 && p.preferredTeam > 0 {
			for i, a := range p.panes {
				if a.SlotID == p.preferredSlot && a.TeamID == p.preferredTeam {
					if p.row != -1 {
						p.row = -1
						break
					}
					p.row = i
				}
			}
		}
	}
}

func (m *model) agentExpiry(now time.Time) time.Time {
	var next time.Time
	if m.agents != nil {
		for _, pane := range m.agents.panes {
			t := pane.Activity.ValidUntil
			if t.After(now) && (next.IsZero() || t.Before(next)) {
				next = t
			}
		}
	}
	return next
}
func (m *model) agentKey(key string) tea.Cmd {
	p := m.agents
	if p.preview != nil {
		return m.previewKey(key)
	}
	switch key {
	case "esc", "m":
		m.closeAgents()
	case "r":
		if p.cancel == nil {
			return m.refreshAgents()
		}
	case "up", "k":
		p.row = max(0, p.row-1)
	case "down", "j":
		p.row = min(max(0, len(p.panes)-1), p.row+1)
	case "v":
		if p.row >= 0 && p.row < len(p.panes) {
			if p.cancel != nil {
				p.cancel()
				p.cancel = nil
			}
			return m.loadPreview(p.panes[p.row])
		}
	case "enter", "w":
		if p.row < 0 || p.row >= len(p.panes) {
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
	if a.preview != nil {
		return renderPreview(s, p)
	}
	scope := "All teams"
	if a.team > 0 {
		scope = fmt.Sprintf("Team #%d", a.team)
		for _, pane := range a.panes {
			if pane.TeamID == a.team && pane.Team != "" {
				scope = pane.Team
				break
			}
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
	if a.row < 0 && len(a.panes) > 0 {
		add("No unique selection · choose manually (↑/↓)")
	} else if h >= 10 {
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
	activityWidth := 0
	if w >= 38 {
		activityWidth = 17
	}
	providerWidth, modelWidth, effortWidth, targetWidth := 0, 0, 0, 0
	if w >= 48 {
		providerWidth = min(16, w/7)
	}
	if w >= 82 {
		modelWidth, effortWidth = min(28, w/5), 7
	}
	if w >= 130 {
		targetWidth = min(30, w/5)
	}
	nameWidth := max(1, w-4-paneWidth)
	for _, field := range []int{providerWidth, modelWidth, effortWidth, targetWidth, activityWidth} {
		if field > 0 {
			nameWidth -= field + 2
		}
	}
	row := func(c ink, name, activity, provider, model, effort, target, pane string) string {
		text := pad(clip(name, nameWidth), nameWidth)
		if activityWidth > 0 {
			text += "  " + pad(activity, activityWidth)
		}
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
		add(p.apply(quiet, "  "+row(false, "AGENT", "ACTIVITY", "PROVIDER", "MODEL", "EFFORT", "TMUX TARGET", "PANE")))
	}
	var details []string
	room := bottom - len(lines)
	if a.row >= 0 && a.row < len(a.panes) && room >= 2 {
		pane := a.panes[a.row]
		state, reason := pane.Activity.Display(s.Now)
		status := state + " · " + reason
		if until := pane.Activity.ValidUntil; !until.IsZero() {
			status += " · expires " + until.UTC().Format("15:04:05Z")
		}
		for line := range strings.SplitSeq(ansi.Wrap(status, w, ""), "\n") {
			if len(details) >= room-1 {
				break
			}
			details = append(details, p.apply(heading, clip(line, w)))
		}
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
		if len(details) < room-1 {
			details = append(details, p.apply(quiet, "Selected: ")+p.apply(heading, clip(identity, max(1, w-10))))
		}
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
		state, _ := pane.Activity.Display(s.Now)
		label := row(p && i != a.row, pane.Name, state, pane.Provider, pane.Model, pane.Effort, pane.Target, pane.Pane)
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
			hints = "v preview  Enter watch  w interactive  ↑/↓ select  " + hints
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
