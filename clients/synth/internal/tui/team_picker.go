package tui

import (
	"context"
	"fmt"
	"strings"

	tea "github.com/charmbracelet/bubbletea"

	"synth.local/client/internal/factory"
	"synth.local/client/internal/observe"
)

// Row zero clears the filter, including when the roster endpoint is unavailable.
type teamPicker struct {
	teams  []factory.Team
	row    int
	cancel context.CancelFunc
	err    error
}

type teamResult struct {
	picker *teamPicker
	teams  []factory.Team
	err    error
}

func teamLabel(t factory.Team) string {
	if t.ID == 0 {
		return "All teams"
	}
	if t.Name == "" {
		return fmt.Sprintf("#%d", t.ID)
	}
	return fmt.Sprintf("%s (#%d)", t.Name, t.ID)
}

func (m *model) pickTeam() tea.Cmd {
	m.closePicker()
	ctx, cancel := context.WithCancel(m.ctx)
	p := &teamPicker{cancel: cancel}
	m.picker = p
	client := m.client
	return func() tea.Msg {
		teams, err := client.Teams(ctx)
		return teamResult{p, teams, err}
	}
}

func (m *model) closePicker() {
	if p := m.picker; p != nil && p.cancel != nil {
		p.cancel()
	}
	m.picker = nil
}

func (m *model) receiveTeams(msg teamResult) {
	if msg.picker != m.picker {
		return
	} // cancelled or superseded
	p := m.picker
	p.cancel()
	p.cancel, p.teams, p.err = nil, msg.teams, msg.err
	for i, t := range p.teams {
		if t.ID == m.query.Team {
			p.row, m.teamName = i+1, t.Name
			break
		}
	}
}

func (m *model) teamKey(key string) tea.Cmd {
	p := m.picker
	switch key {
	case "esc", "t":
		m.closePicker()
	case "r":
		if p.cancel == nil {
			return m.pickTeam()
		}
	case "up", "k":
		p.row = max(0, p.row-1)
	case "down", "j":
		p.row = min(len(p.teams), p.row+1)
	case "home":
		p.row = 0
	case "end":
		p.row = len(p.teams)
	case "enter":
		if p.cancel != nil {
			return nil
		}
		var team factory.Team
		if p.row > 0 {
			team = p.teams[p.row-1]
		}
		m.closePicker()
		if m.query.Team != team.ID {
			m.query.Team, m.teamName = team.ID, team.Name
			m.pages, m.events, m.attention = nil, observe.Feed{}, sample{}
			return m.changePage("", sample{})
		}
	}
	return nil
}

func renderPicker(s screen, p ink) string {
	w, h := s.Width, s.Height
	picker := s.picker
	lines := []string{section(p, "Filter by team", w)}
	if h == 1 {
		return lines[0]
	}
	if picker.cancel != nil {
		lines = append(lines, p.apply(quiet, clip("Reading teams…", w)))
	} else {
		if picker.err != nil && h >= 4 {
			lines = append(lines, p.apply(danger, clip("Could not load teams: "+plain(picker.err.Error()), w)))
		}
		room := max(0, h-len(lines)-1)
		first := max(0, picker.row-room+1)
		for i := first; i <= len(picker.teams) && len(lines) < h-1; i++ {
			var t factory.Team
			if i > 0 {
				t = picker.teams[i-1]
			}
			label := plain(teamLabel(t))
			if i == picker.row {
				lines = append(lines, p.selection("> "+label, w))
			} else {
				lines = append(lines, clip("  "+label, w))
			}
		}
	}
	for len(lines) < h-1 {
		lines = append(lines, "")
	}
	hints := []string{"Enter apply", "Esc cancel", "↑/↓ select", "Home all teams", "r reload"}
	if picker.cancel != nil {
		hints = []string{"Esc cancel"}
	}
	for i, hint := range hints {
		hints[i] = binding(p, hint)
	}
	lines = append(lines[:min(h-1, len(lines))], clip(strings.Join(hints, "  "), w))
	return strings.Join(lines, "\n")
}
