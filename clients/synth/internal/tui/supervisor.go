package tui

import (
	"context"
	"errors"
	"fmt"
	"io"
	"slices"
	"strconv"
	"strings"
	"time"

	tea "github.com/charmbracelet/bubbletea"
	"github.com/charmbracelet/lipgloss"
	"github.com/charmbracelet/x/ansi"

	"synth.local/client/internal/agentterm"
	"synth.local/client/internal/factory"
)

// A client that can read managed Supervisor consoles and open their terminals.
// The Supervisor screen offers Watch and Type only when the client does both.
type supervisorConsoles interface {
	SupervisorSessions(context.Context) ([]factory.SupervisorSession, error)
	SupervisorSession(context.Context, int64) (factory.SupervisorSession, error)
}

type supervisorTerminals interface {
	OpenSupervisorTerminal(context.Context, int64, bool) (agentterm.Stream, error)
}

type supervisorPanel struct {
	team factory.Team
	readState
	observation factory.SupervisorObservation
	offset      int
	sessions    []factory.SupervisorSession // running consoles of this team: the user's own first
	sessionsErr error
	notice      string                                          // why the last key or terminal did nothing, until the next key
	dial        func(context.Context) (agentterm.Stream, error) // the terminal opened last
}

type supervisorResult struct {
	panel       *supervisorPanel
	ticket      uint64
	observation factory.SupervisorObservation
	err         error
	sessions    []factory.SupervisorSession
	sessionsErr error
	detached    bool // a terminal ended; err is how
}

func (m *model) openSupervisor(team factory.Team) tea.Cmd {
	if team.ID <= 0 {
		return nil // An observation always belongs to one explicitly chosen team.
	}
	m.closeSupervisor()
	m.supervisor = &supervisorPanel{team: team}
	return m.readSupervisor()
}

func (m *model) readSupervisor() tea.Cmd {
	a := m.supervisor
	if a == nil || a.cancel != nil {
		return nil
	}
	ctx, cancel := context.WithCancel(m.ctx)
	a.cancel, a.due = cancel, time.Time{}
	a.ticket++
	client, team, ticket := m.client, a.team.ID, a.ticket
	consoles, _ := m.client.(supervisorConsoles)
	return func() tea.Msg {
		o, err := client.Supervisor(ctx, team)
		msg := supervisorResult{panel: a, ticket: ticket, observation: o, err: err}
		if consoles != nil {
			msg.sessions, msg.sessionsErr = readConsoles(ctx, consoles, team)
		}
		return msg
	}
}

// readConsoles lists the team's running consoles, the user's own first, each
// with whether it waits for input. A failed detail read leaves that fact out.
func readConsoles(ctx context.Context, c supervisorConsoles, team int64) ([]factory.SupervisorSession, error) {
	all, err := c.SupervisorSessions(ctx)
	if err != nil {
		return nil, err
	}
	var own, watched []factory.SupervisorSession
	for _, s := range all {
		if s.PresetID != team || s.State != "running" {
			continue
		}
		if detail, err := c.SupervisorSession(ctx, s.ID); err == nil && detail.ID == s.ID {
			s.WaitingReason, s.WaitingSince = detail.WaitingReason, detail.WaitingSince
		}
		if s.Role == "type" {
			own = append(own, s)
		} else {
			watched = append(watched, s)
		}
	}
	return slices.Concat(own, watched), nil
}

func (m *model) receiveSupervisor(msg supervisorResult, now time.Time) {
	a := m.supervisor
	if msg.detached {
		if a != nil && a == msg.panel {
			m.supervisorDetached(msg.err, now)
		}
		return
	}
	if a == nil || a != msg.panel || a.ticket != msg.ticket || a.cancel == nil {
		return
	}
	a.stop()
	a.err = msg.err
	a.sessions, a.sessionsErr = msg.sessions, msg.sessionsErr // a stale role is never kept
	if msg.err == nil {
		a.observation, a.lastGood = msg.observation, now
	}
	if !m.frozen {
		a.due = now.Add(m.interval)
	}
}

func (m *model) closeSupervisor() {
	if a := m.supervisor; a != nil {
		a.stop()
		m.supervisor = nil
	}
}

// supervisorDetached says why a terminal ended and reads the screen again,
// so a lost role or a stopped console shows at once. Ctrl-] and a normal end say nothing.
func (m *model) supervisorDetached(err error, now time.Time) {
	a := m.supervisor
	switch {
	case err == nil || errors.Is(err, io.EOF):
	case refusal(err) != "":
		a.notice = refusal(err)
	case errors.Is(err, factory.ErrNotAllowed), errors.Is(err, factory.ErrPaneGone), errors.Is(err, factory.ErrDisconnected),
		errors.Is(err, factory.ErrWriterBusy), errors.Is(err, factory.ErrWriterLost):
		a.notice = err.Error()
	default:
		a.notice = "Terminal ended · " + plain(err.Error())
	}
	if a.cancel == nil && !m.frozen {
		a.due = now
	}
}

// attachSupervisor opens the first console's terminal. A watcher never asks
// for a typing ticket: the screen says why and nothing is sent.
func (m *model) attachSupervisor(typing bool) tea.Cmd {
	a := m.supervisor
	open, ok := m.client.(supervisorTerminals)
	switch {
	case !ok || len(a.sessions) == 0:
		a.notice = "No managed console to " + map[bool]string{false: "watch", true: "type into"}[typing]
		return nil
	case typing && a.sessions[0].Role != "type":
		a.notice = "Watch only · only the Supervisor's owner can type · press w to watch"
		return nil
	}
	id := a.sessions[0].ID
	a.dial = func(ctx context.Context) (agentterm.Stream, error) {
		return open.OpenSupervisorTerminal(ctx, id, typing)
	}
	terminal := agentterm.New(m.ctx, a.dial, typing)
	return tea.Exec(terminal, func(err error) tea.Msg { return supervisorResult{panel: a, detached: true, err: err} })
}

func (m *model) supervisorKey(key string) tea.Cmd {
	a := m.supervisor
	a.notice = ""
	switch key {
	case "w", "t":
		return m.attachSupervisor(key == "t")
	case "esc", "S":
		m.closeSupervisor()
	case "r":
		return m.readSupervisor()
	case "home", "g":
		a.offset = 0
	case "up", "k", "down", "j", "pgup", "pgdown", "end", "G":
		page := max(1, m.height-2)
		last := max(0, len(a.rows(false, max(1, m.width), time.Now(), m.frozen))-page)
		a.offset = min(a.offset, last)
		switch key {
		case "up", "k":
			a.offset = max(0, a.offset-1)
		case "down", "j":
			a.offset = min(last, a.offset+1)
		case "pgup":
			a.offset = max(0, a.offset-page)
		case "pgdown":
			a.offset = min(last, a.offset+page)
		default:
			a.offset = last
		}
	}
	return nil
}

// Keep the clock comparison descriptive: only the controller can assign status
// or raise an overdue finding. A cached observation may outlive its deadline.
func supervisorTime(at, now time.Time) string {
	if at.IsZero() {
		return "not reported"
	}
	return supervisorRelative(at.Sub(now)) + " · " + at.Local().Format("2006-01-02 15:04:05 -0700")
}

func supervisorRelative(d time.Duration) string {
	relative := "now"
	if d != 0 {
		elapsed := d.Abs()
		var span string
		switch {
		case elapsed >= time.Hour:
			span = fmt.Sprintf("%d h", elapsed/time.Hour)
		case elapsed >= time.Minute:
			span = fmt.Sprintf("%d min", elapsed/time.Minute)
		case elapsed >= time.Second:
			span = fmt.Sprintf("%d s", elapsed/time.Second)
		default:
			span = "<1 s"
		}
		if d > 0 {
			relative = "in " + span
		} else {
			relative = span + " ago"
		}
	}
	return relative
}

func (a *supervisorPanel) rows(p ink, width int, now time.Time, frozen bool) []string {
	var rows []string
	add := func(style lipgloss.Style, text string) {
		for line := range strings.SplitSeq(ansi.Wrap(text, width, ""), "\n") {
			rows = append(rows, p.apply(style, clip(line, width)))
		}
	}
	switch {
	case refusal(a.err) != "":
		add(danger, refusal(a.err))
	case errors.Is(a.err, factory.ErrSupervisorAuth):
		add(danger, "Authentication required · set a valid SYNTH_CITY_OPERATOR_TOKEN")
	case errors.Is(a.err, factory.ErrUnavailable):
		add(danger, "Disconnected · cannot reach the controller")
	case errors.Is(a.err, factory.ErrSchema):
		add(danger, "Incompatible Supervisor observation · check the controller version")
	case a.err != nil:
		add(danger, "Read failed · "+plain(a.err.Error()))
	case a.cancel != nil:
		add(quiet, "Reading Supervisor observation…")
	}
	if a.notice != "" {
		add(alert, a.notice)
	}
	if frozen {
		add(quiet, "Polling frozen · r to refresh once")
	}
	if a.lastGood.IsZero() {
		return rows
	}
	o := a.observation
	switch o.Status {
	case "healthy":
		add(ready, "Check-in: Healthy")
	case "late":
		add(alert, "Check-in: Late")
	case "absent":
		switch {
		case o.CheckedAt.IsZero():
			add(alert, "No check-in recorded")
		case o.NextCheckAt.IsZero():
			add(alert, "No next check-in reported")
		default:
			headline := "Missed check-in"
			// Status comes from the controller. Only describe the elapsed grace
			// period when the local clock also places its end in the past.
			sinceDue := now.Sub(o.NextCheckAt)
			if int64(sinceDue/time.Second) >= o.GraceSeconds {
				elapsed := sinceDue - time.Duration(o.GraceSeconds)*time.Second
				if elapsed >= time.Minute {
					elapsed = elapsed.Round(time.Minute)
				}
				headline += " · grace expired " + supervisorRelative(-elapsed)
			}
			add(alert, headline)
		}
	case "none":
		add(quiet, "No binding · this team has no bound Supervisor")
	}
	if o.Overdue {
		add(danger, "Supervisor check-in overdue")
	}
	if a.err != nil {
		add(alert, "Stale · last successful read: "+supervisorTime(a.lastGood, now))
	} else {
		add(quiet, "Last successful read: "+supervisorTime(a.lastGood, now))
	}
	actor := plain(o.ActorName)
	if o.ActorID > 0 {
		actor = strings.TrimSpace(actor + " #" + strconv.FormatInt(o.ActorID, 10))
	} else if o.Status == "none" {
		actor = "not bound"
	}
	version := "not reported"
	if o.BindingVersion != nil {
		version = strconv.FormatInt(*o.BindingVersion, 10)
	}
	add(heading, "Actor: "+metadataValue(actor)+" · Binding version: "+version)
	if o.Status != "none" {
		add(heading, "Last check-in: "+supervisorTime(o.CheckedAt, now))
		add(heading, "Next check due: "+supervisorTime(o.NextCheckAt, now))
	}
	add(quiet, fmt.Sprintf("Grace period: %d s", o.GraceSeconds))
	switch {
	case refusal(a.sessionsErr) != "":
		add(danger, refusal(a.sessionsErr))
	case a.sessionsErr != nil:
		add(quiet, "Managed console unavailable")
	case len(a.sessions) == 0:
		add(quiet, "No managed console")
	}
	for _, c := range a.sessions {
		access := "watch only"
		if c.Role == "type" {
			access = "yours · you may type"
		}
		console := "Console #" + strconv.FormatInt(c.ID, 10) + " · " + plain(c.Provider)
		if c.Model != "" {
			console += " (" + plain(c.Model) + ")"
		}
		add(heading, console+" · "+access)
		if c.WaitingReason != "" {
			add(alert, "Waiting for input · "+metadataValue(plain(c.WaitingReason))+" · since "+supervisorRelative(c.WaitingSince.Sub(now)))
		}
	}
	if o.Status != "none" {
		add(accent, "Last report")
		add(heading, metadataValue(plain(o.Note)))
	}
	return rows
}

func renderSupervisor(s screen, p ink) string {
	a, w, h := s.supervisor, s.Width, s.Height
	if w < 1 || h < 1 {
		return ""
	}
	scope := plain(teamLabel(a.team))
	if a.err != nil && !a.lastGood.IsZero() {
		scope = "Stale · " + scope // Still visible when scrolled down into the report.
	}
	lines := []string{panelTitle(p, "Supervisor", scope, w)}
	if h == 1 {
		return lines[0]
	}
	rows := a.rows(p, w, s.Now, s.Frozen)
	page := h - 2
	start := min(a.offset, max(0, len(rows)-page))
	lines = append(lines, rows[start:min(start+page, len(rows))]...)
	for len(lines) < h-1 {
		lines = append(lines, "")
	}
	hints := "Esc back  r refresh"
	if len(a.sessions) > 0 {
		hints += "  w watch"
		if a.sessions[0].Role == "type" {
			hints += "  t type"
		}
	}
	if len(rows) > page {
		hints += "  ↑/↓ scroll  PgUp/PgDn page"
	}
	lines = append(lines, commandBar(p, hints, w))
	return strings.Join(lines, "\n")
}
