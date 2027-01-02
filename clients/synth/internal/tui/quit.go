package tui

import (
	"strings"

	tea "charm.land/bubbletea/v2"
	"github.com/charmbracelet/x/ansi"
)

// q asks before it ends the session: a stray q would drop the factory, team, filters and
// panes that are open. Ctrl-C still quits at once, for scripts and a terminal that misbehaves.
// Text entry keeps q: the finder and the add-factory form take it as they take any key.

// quitHints is the command bar of the confirmation, on the board and on the Factories screen.
const quitHints = "y quit  Enter quit  n stay  Esc stay"

// quitBox is the confirmation: what it asks, and the keys that answer it. The words carry
// the meaning, so it reads in every colour profile and with NO_COLOR.
func quitBox(p ink, width int) []string {
	text := []string{"Quit synth?", "", "y or Enter  quit", "n or Esc    stay"}
	inner := 0
	for _, t := range text {
		inner = max(inner, ansi.StringWidth(t))
	}
	if width < inner+4 {
		return text // too narrow for a frame
	}
	edge := func(left, right string) string { return p.apply(rail, left+strings.Repeat("─", inner+2)+right) }
	side := p.apply(rail, "│")
	rows := []string{edge("┌", "┐")}
	for i, t := range text {
		cell := t + strings.Repeat(" ", inner-ansi.StringWidth(t))
		if i == 0 {
			cell = p.apply(heading, t) + strings.Repeat(" ", inner-ansi.StringWidth(t))
		}
		rows = append(rows, side+" "+cell+" "+side)
	}
	return append(rows, edge("└", "┘"))
}

// renderQuit is the whole screen while the confirmation is open: the box, centred, and its keys.
func renderQuit(width, height int, p ink) string {
	box := quitBox(p, width)
	left := strings.Repeat(" ", max(0, (width-ansi.StringWidth(box[0]))/2))
	lines := make([]string, 0, height)
	for range max(0, (height-1-len(box))/2) {
		lines = append(lines, "")
	}
	for _, row := range box {
		lines = append(lines, clip(left+row, width)) // a very narrow screen cuts the words, never overflows
	}
	for len(lines) < height-1 {
		lines = append(lines, "")
	}
	lines = append(lines[:min(len(lines), height-1)], commandBar(p, quitHints, width))
	return strings.Join(lines, "\n")
}

// quit ends the session: it stops every read and every screen's work first.
func (m *model) quit() tea.Cmd {
	m.quitting = true
	m.quitAsk = false
	m.closePicker()
	m.closeTeams()
	m.closeCampaignList()
	m.closeIssue()
	m.dropIssuePane()
	m.dropPRPane()
	m.dropAgentPane()
	m.closeCampaigns()
	m.closeOverview()
	m.closeSearch()
	m.closeAgents()
	m.closeInbox()
	m.closeSupervisor()
	m.closeSignIn()
	for i := range m.reads {
		m.reads[i].stop()
	}
	m.stopWake()
	return tea.Quit
}

// takesText is true while the finder is open or a local code is typed: each
// takes every key as text, q included.
func (m *model) takesText() bool {
	if m.signIn != nil {
		return m.signIn.phase == "local"
	}
	return m.search != nil && !m.overlayHidden
}

// quitKey answers the confirmation. y and Enter quit; any other key closes it and does nothing else.
func (m *model) quitKey(key string) tea.Cmd {
	if key == "y" || key == "enter" {
		return m.quit()
	}
	m.quitAsk = false
	return nil
}
