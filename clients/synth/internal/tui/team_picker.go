package tui

import (
	"context"
	"fmt"
	"strings"

	tea "github.com/charmbracelet/bubbletea"

	"synth.local/client/internal/factory"
	"synth.local/client/internal/observe"
)

// The filter picker includes “All teams”; Supervisor observation requires one team.
type teamPicker struct {
	teams         []factory.Team
	forSupervisor bool
	row           int
	cancel        context.CancelFunc
	err           error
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

func (p *teamPicker) firstTeam() int {
	if p.forSupervisor {
		return 0
	}
	return 1
}

func (m *model) pickTeam(forSupervisor bool) tea.Cmd {
	m.closePicker()
	ctx, cancel := context.WithCancel(m.ctx)
	p := &teamPicker{cancel: cancel, forSupervisor: forSupervisor}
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
			p.row, m.teamName = i+p.firstTeam(), t.Name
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
			return m.pickTeam(p.forSupervisor)
		}
	case "up", "k":
		p.row = max(0, p.row-1)
	case "down", "j":
		p.row = min(max(0, len(p.teams)+p.firstTeam()-1), p.row+1)
	case "home":
		p.row = 0
	case "end":
		p.row = max(0, len(p.teams)+p.firstTeam()-1)
	case "enter":
		if p.cancel != nil || (p.forSupervisor && len(p.teams) == 0) {
			return nil
		}
		var team factory.Team
		if index := p.row - p.firstTeam(); index >= 0 {
			team = p.teams[index]
		}
		m.closePicker()
		if p.forSupervisor {
			return m.openSupervisor(team)
		}
		return m.applyTeamFilter(team)
	}
	return nil
}

// applyTeamFilter narrows the workboard to one team, for the picker and the Teams view.
func (m *model) applyTeamFilter(team factory.Team) tea.Cmd {
	if m.query.Team == team.ID {
		return nil
	}
	m.query.Team, m.teamName = team.ID, team.Name
	m.pages, m.events, m.attention = nil, observe.Feed{}, sample{}
	return m.changePage("", sample{})
}

func renderPicker(s screen, p ink) string {
	w, h := s.Width, s.Height
	picker := s.picker
	title := "Filter by team"
	if picker.forSupervisor {
		title = "Supervisor · Choose a team"
	}
	lines := []string{section(p, title, w)}
	if h == 1 {
		return lines[0]
	}
	if picker.cancel != nil && h > 2 {
		lines = append(lines, p.apply(quiet, clip("Reading teams…", w)))
	} else if picker.cancel == nil {
		if picker.err != nil && h >= 4 {
			lines = append(lines, p.apply(danger, clip("Could not load teams: "+plain(picker.err.Error()), w)))
		}
		if picker.forSupervisor && picker.err == nil && len(picker.teams) == 0 && h > 2 {
			lines = append(lines, p.apply(quiet, clip("No teams available.", w)))
		}
		room := max(0, h-len(lines)-1)
		first := max(0, picker.row-room+1)
		for i := first; i < len(picker.teams)+picker.firstTeam() && len(lines) < h-1; i++ {
			var t factory.Team
			if index := i - picker.firstTeam(); index >= 0 {
				t = picker.teams[index]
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
	if picker.forSupervisor {
		hints = []string{"Enter observe", "Esc cancel", "↑/↓ select", "r reload"}
	}
	if picker.cancel != nil {
		hints = []string{"Esc cancel"}
	}
	lines = append(lines[:min(h-1, len(lines))], commandBar(p, strings.Join(hints, "  "), w))
	return strings.Join(lines, "\n")
}
