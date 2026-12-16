package tui

import (
	"context"
	"errors"
	"fmt"
	"strconv"
	"strings"
	"time"

	tea "charm.land/bubbletea/v2"
	"charm.land/lipgloss/v2"
	"github.com/charmbracelet/x/ansi"

	"synth.local/client/internal/factory"
)

// The Teams view is read-only. It shows the facts of the Android Teams screen,
// in its order, from the same three reads. A fact the controller does not
// report shows as unknown, never as a default.
type teamsPanel struct {
	roster  []factory.TeamPreset
	err     error
	cancel  context.CancelFunc // roster read in flight
	readAt  time.Time          // when the roster was read; zero when it was not
	row     int
	scroll  int
	details map[int64]*teamDetail
	reading *teamDetail // the one detail read in flight; a row change cancels it
}

type teamDetail struct {
	team       int64
	cancel     context.CancelFunc
	members    []factory.TeamMember
	membersErr error
	summary    factory.TeamSummary
	summaryErr error
	readAt     time.Time // when a part was read; zero when both reads failed
}

type teamsResult struct {
	panel  *teamsPanel
	roster []factory.TeamPreset
	err    error
}

type teamDetailResult struct {
	panel  *teamsPanel
	detail *teamDetail
}

func (m *model) openTeams() tea.Cmd {
	m.closeTeams()
	ctx, cancel := context.WithCancel(m.ctx)
	p := &teamsPanel{cancel: cancel, details: map[int64]*teamDetail{}}
	m.teams = p
	client := m.client
	return func() tea.Msg {
		roster, err := client.TeamRoster(ctx)
		return teamsResult{p, roster, err}
	}
}

func (m *model) closeTeams() {
	if p := m.teams; p != nil {
		if p.cancel != nil {
			p.cancel()
		}
		if p.reading != nil {
			p.reading.cancel()
		}
	}
	m.teams = nil
}

func (m *model) receiveTeamsRoster(msg teamsResult, now time.Time) tea.Cmd {
	p := m.teams
	if msg.panel != p || p == nil {
		return nil
	}
	p.cancel()
	p.cancel, p.roster, p.err = nil, msg.roster, msg.err
	if msg.err != nil {
		return nil
	}
	p.readAt = now
	for i, t := range p.roster {
		if t.ID == m.query.Team {
			p.row = i
		}
	}
	return m.readTeamDetail()
}

// readTeamDetail reads the highlighted team once. A cached team is not read again until r.
func (m *model) readTeamDetail() tea.Cmd {
	p := m.teams
	if p.reading != nil {
		p.reading.cancel()
		p.reading = nil
	}
	if p.row >= len(p.roster) || p.details[p.roster[p.row].ID] != nil {
		return nil
	}
	ctx, cancel := context.WithCancel(m.ctx)
	d := &teamDetail{team: p.roster[p.row].ID, cancel: cancel}
	p.reading = d
	client := m.client
	return func() tea.Msg {
		d.members, d.membersErr = client.TeamMembers(ctx, d.team)
		d.summary, d.summaryErr = client.TeamSummary(ctx, d.team, time.Now)
		return teamDetailResult{p, d}
	}
}

func (m *model) receiveTeamDetail(msg teamDetailResult, now time.Time) {
	p := m.teams
	if msg.panel != p || p == nil || p.reading != msg.detail {
		return // The row changed, so this read was cancelled or superseded.
	}
	p.reading = nil
	msg.detail.cancel()
	if errors.Is(msg.detail.membersErr, context.Canceled) || errors.Is(msg.detail.summaryErr, context.Canceled) {
		return
	}
	if msg.detail.membersErr == nil || msg.detail.summaryErr == nil {
		msg.detail.readAt = now
	}
	p.details[msg.detail.team] = msg.detail
}

func (m *model) teamsKey(key string) tea.Cmd {
	p := m.teams
	move := func(row int) tea.Cmd {
		row = max(0, min(row, len(p.roster)-1))
		if row == p.row {
			return nil
		}
		p.row, p.scroll = row, 0
		return m.readTeamDetail()
	}
	switch key {
	case "esc", "T":
		m.closeTeams()
	case "r":
		if p.cancel == nil {
			return m.openTeams()
		}
	case "up", "k":
		return move(p.row - 1)
	case "down", "j":
		return move(p.row + 1)
	case "home", "g":
		return move(0)
	case "end", "G":
		return move(len(p.roster) - 1)
	case "pgdown", "ctrl+d":
		p.scroll += 5
	case "pgup", "ctrl+u":
		p.scroll = max(0, p.scroll-5)
	case "enter":
		if p.cancel == nil && p.row < len(p.roster) {
			t := p.roster[p.row]
			m.closeTeams()
			return m.applyTeamFilter(factory.Team{ID: t.ID, Name: t.Name})
		}
	}
	return nil
}

func renderTeams(s screen, p ink) string {
	w, h := s.Width, s.Height
	t := s.teams
	lines := []string{screenTitle(p, "Teams", w)}
	if t.cancel != nil {
		lines = append(lines, p.apply(quiet, clip("Reading teams…", w)))
	} else {
		lines = append(lines, p.apply(quiet, clip(observedLabel(t.readAt, s.Now), w)))
		switch {
		case t.err != nil:
			lines = append(lines, p.apply(danger, clip("Could not load teams: "+plain(t.err.Error()), w)))
		case len(t.roster) == 0:
			lines = append(lines, p.apply(quiet, "No teams available."))
		default:
			lines = append(lines, teamLines(s, p)...)
		}
	}
	hints := []string{"Enter filter board", "Esc close", "↑/↓ select", "PgUp/PgDn scroll", "r reload"}
	if t.cancel != nil {
		hints = []string{"Esc close"}
	}
	for len(lines) < h-1 {
		lines = append(lines, "")
	}
	return strings.Join(append(lines[:min(h-1, len(lines))], commandBar(p, strings.Join(hints, "  "), w)), "\n")
}

// teamLines lists every team as an Android roster row. The highlighted team
// expands with its details; the view scrolls to keep it in sight.
func teamLines(s screen, p ink) []string {
	w, t := s.Width, s.teams
	var lines []string
	var selected int
	for i, team := range t.roster {
		if i == t.row {
			selected = len(lines)
		}
		title := plain(team.Name)
		if i == t.row {
			lines = append(lines, p.selection("> "+title, w))
		} else {
			lines = append(lines, p.apply(itemStyle, clip("  "+title, w)))
		}
		lines = append(lines, p.apply(quiet, clip("  Team #"+strconv.FormatInt(team.ID, 10), w)))
		lines = append(lines, wrapText(p, "  ", teamFacts(team), w, quiet)...)
		if team.Description != "" {
			lines = append(lines, p.apply(quiet, clip("  "+plain(team.Description), w)))
		}
		if i == t.row {
			lines = append(lines, teamDetailLines(s, p, t.details[team.ID])...)
		}
	}
	room := max(1, s.Height-3)
	first := max(0, selected-min(selected, room/4)) + t.scroll
	first = min(first, max(0, len(lines)-room))
	return lines[first:min(first+room, len(lines))]
}

func teamFacts(t factory.TeamPreset) string {
	autonomy, pause, members := "Autonomy unknown", "Pause status unknown", "Member count unknown"
	if t.Autonomy != nil {
		autonomy = map[bool]string{true: "Autonomy on", false: "Autonomy off"}[*t.Autonomy]
	}
	if t.Paused != nil {
		pause = map[bool]string{true: "Dispatch paused", false: "Dispatch not paused"}[*t.Paused]
	}
	if n := t.Members; n != nil {
		members = fmt.Sprintf("%d members", *n)
		if *n == 1 {
			members = "1 member"
		}
	}
	return strings.Join([]string{autonomy, pause, members}, " · ")
}

func wrapText(p ink, indent, value string, width int, style lipgloss.Style) []string {
	var out []string
	for line := range strings.SplitSeq(ansi.Wrap(plain(value), max(1, width-len(indent)), ""), "\n") {
		out = append(out, p.apply(style, clip(indent+line, width)))
	}
	return out
}

func teamDetailLines(s screen, p ink, d *teamDetail) []string {
	const indent = "    "
	w := s.Width
	if d == nil {
		return []string{p.apply(quiet, indent+"Reading team details…")}
	}
	var lines []string
	add := func(style lipgloss.Style, text string) {
		lines = append(lines, wrapText(p, indent, text, w, style)...)
	}
	// Labels are at most 14 characters, so every field of this screen shares one 16-column label column.
	field := func(label, value string, tone lipgloss.Style) {
		for _, line := range fieldIn(p, wideLabelWidth, label, value, tone, w-len(indent)) {
			lines = append(lines, indent+line)
		}
	}
	add(quiet, observedLabel(d.readAt, s.Now))
	if d.summaryErr != nil {
		add(danger, teamReadFailure("Team summary unavailable", d.summaryErr))
	} else {
		sum := d.summary
		add(sectionStyle, "Why it needs you")
		for _, line := range attentionText(sum.Attention, s.Now) {
			if line == sum.Attention.ContextNote || line == attentionStale {
				add(stateStyle(meaningAction), line) // the controller's note on why this team needs you, or an expired observation
			} else {
				add(quiet, line)
			}
		}
		if c := sum.Campaign; c != nil {
			add(sectionStyle, "Active campaign")
			switch {
			case c.Done == nil:
				add(quiet, "Campaign progress unavailable")
			case c.InScope == nil:
				add(quiet, fmt.Sprintf("%d done", *c.Done))
				add(quiet, "scope unknown")
			default:
				add(quiet, fmt.Sprintf("%d of %d done", *c.Done, *c.InScope))
			}
			if c.Closed != nil && *c.Closed > 0 {
				add(quiet, fmt.Sprintf("%d closed without delivery", *c.Closed))
			}
			if c.BacklogStale {
				add(stateStyle(meaningAction), "Backlog observation is stale")
			}
		}
		supervisorLines(sum.Supervisor, s.Now, add, field)
	}
	add(sectionStyle, "Team members")
	switch {
	case d.membersErr != nil:
		add(danger, teamReadFailure("Team members unavailable", d.membersErr))
	case len(d.members) == 0:
		add(quiet, "No team members · This team has no members.")
	}
	for _, mem := range d.members {
		add(itemStyle, orElse(mem.Name, "Unknown"))
		field("Role", orElse(mem.Role, "Unknown"), noTone)
		field("Harness", orElse(mem.Harness, "Unknown"), noTone)
		field("Model", orElse(mem.Model, "Not reported"), noTone)
		field("Effort", orElse(mem.Effort, "Not reported"), noTone)
		// No permitted read reports a member's live state.
		field("State", "Unknown", noTone)
	}
	return lines
}

func orElse(value, missing string) string {
	if strings.TrimSpace(value) == "" {
		return missing
	}
	return value
}

func teamReadFailure(what string, err error) string {
	if errors.Is(err, factory.ErrUnknownTeam) {
		return err.Error()
	}
	return what + ": " + plain(err.Error())
}

// attentionStale is the line for an observation past its validity time.
const attentionStale = "Reasons unknown · observation is stale."

// attentionText is the "Why it needs you" body. A summary past its validity
// time is stale; one with no validity window is incomplete, never clear.
func attentionText(a factory.AttentionPreview, now time.Time) []string {
	if a.ValidUntil.IsZero() {
		a = factory.AttentionPreview{}
	} else if !now.Before(a.ValidUntil) {
		return []string{attentionStale}
	}
	var lines []string
	if !a.Complete {
		lines = append(lines, "Other reasons unknown · observation is incomplete.")
		if len(a.Reasons) == 0 {
			lines[0] = "Reasons unknown · observation is incomplete."
		}
	}
	if a.ContextNote != "" {
		lines = append(lines, a.ContextNote)
	}
	if a.Complete && len(a.Reasons) == 0 && a.ContextNote == "" {
		lines = append(lines, "No Director action reported.")
	}
	for _, r := range a.Reasons {
		lines = append(lines, "· "+r.Label)
	}
	return lines
}

// noTone is the body text: the terminal's own colour.
var noTone = lipgloss.NewStyle()

// supervisorLines is the Supervisor health block of a team. Late, overdue and
// missed check-ins are in the action tone, healthy in the healthy tone.
func supervisorLines(o *factory.TeamSupervisor, now time.Time, add func(lipgloss.Style, string), field func(label, value string, tone lipgloss.Style)) {
	if o == nil {
		add(quiet, "No Supervisor observation reported")
		add(quiet, "The controller did not report this team’s Supervisor state.")
		return
	}
	add(sectionStyle, "Supervisor health")
	switch o.Status {
	case "none":
		add(quiet, "No Supervisor bound")
	case "healthy":
		field("Check-in", "Healthy", stateStyle(meaningHealthy))
	case "late":
		field("Check-in", "Late", stateStyle(meaningAction))
	case "absent":
		switch {
		case o.CheckedAt.IsZero():
			add(stateStyle(meaningAction), "No check-in recorded")
		case o.NextCheckAt.IsZero():
			add(stateStyle(meaningAction), "No next check-in reported")
		default:
			add(stateStyle(meaningAction), "Missed check-in")
		}
	default:
		add(quiet, "Unknown Supervisor state")
	}
	if o.Overdue {
		add(stateStyle(meaningAction), "Supervisor check-in overdue")
	}
	if o.ActorID != 0 {
		field("Bound actor", orElse(o.ActorName, "Name not reported")+" · Actor #"+strconv.FormatInt(o.ActorID, 10), noTone)
		field("Last check-in", eventTime(o.CheckedAt, now), noTone)
		field("Next check due", eventTime(o.NextCheckAt, now), noTone)
	}
	if o.Status != "none" {
		field("Last report", orElse(o.Note, "No report provided"), noTone)
	}
}

// eventTime is relative to now and may be in the future; it implies no health.
func eventTime(at, now time.Time) string {
	if at.IsZero() {
		return "Not reported"
	}
	d := now.Sub(at)
	abs := " (" + at.UTC().Format("2006-01-02 15:04 UTC") + ")"
	if d < 0 {
		left := -d
		switch {
		case left > 24*time.Hour:
			return fmt.Sprintf("in %dd", (left+24*time.Hour-1)/(24*time.Hour)) + abs
		case left > time.Hour:
			return fmt.Sprintf("in %dh", (left+time.Hour-1)/time.Hour) + abs
		}
		return fmt.Sprintf("in %dm", (left+time.Minute-1)/time.Minute) + abs
	}
	switch {
	case d >= 24*time.Hour:
		return fmt.Sprintf("%dd ago", d/(24*time.Hour)) + abs
	case d >= time.Hour:
		return fmt.Sprintf("%dh ago", d/time.Hour) + abs
	case d >= time.Minute:
		return fmt.Sprintf("%dm ago", d/time.Minute) + abs
	}
	return "just now" + abs
}
