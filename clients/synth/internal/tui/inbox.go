package tui

import (
	"context"
	"fmt"
	"strings"
	"time"

	tea "charm.land/bubbletea/v2"
	"synth.local/client/internal/factory"
)

type inboxPanel struct {
	team int64
	factory.Inbox
	row           int
	cancel        context.CancelFunc
	err           error
	lastGood, due time.Time
}
type inboxResult struct {
	panel *inboxPanel
	data  factory.Inbox
	err   error
}

func (m *model) readInbox() tea.Cmd {
	p := m.inbox
	if p.cancel != nil {
		return nil
	}
	ctx, cancel := context.WithCancel(m.ctx)
	p.cancel, p.due = cancel, time.Time{}
	client, team := m.client, p.team
	return func() tea.Msg { data, err := client.Inbox(ctx, team); return inboxResult{p, data, err} }
}
func (m *model) receiveInbox(msg inboxResult, now time.Time) {
	p := m.inbox
	if p != msg.panel {
		return
	}
	p.cancel()
	p.cancel, p.err = nil, msg.err
	if msg.err == nil {
		var key string
		if p.row < len(p.Rows) {
			key = p.Rows[p.row].Key
		}
		p.Inbox, p.lastGood = msg.data, now
		p.row = min(p.row, max(0, len(p.Rows)-1))
		for i, r := range p.Rows {
			if r.Key == key {
				p.row = i
				break
			}
		}
	}
	if !m.frozen {
		p.due = now.Add(max(30*time.Second, m.interval))
	}
}
func (m *model) closeInbox() {
	if p := m.inbox; p != nil && p.cancel != nil {
		p.cancel()
	}
	m.inbox = nil
}
func (m *model) inboxKey(k string, now time.Time) tea.Cmd {
	p := m.inbox
	switch k {
	case "esc", "n":
		m.closeInbox()
	case "r":
		return m.readInbox()
	case "up", "k":
		p.row = max(0, p.row-1)
	case "down", "j":
		p.row = min(max(0, len(p.Rows)-1), p.row+1)
	case "home", "g":
		p.row = 0
	case "end", "G":
		p.row = max(0, len(p.Rows)-1)
	case "enter":
		if len(p.Rows) > 0 {
			r := p.Rows[p.row]
			if r.Supervisor {
				return m.openSupervisor(factory.Team{ID: r.TeamID, Name: r.Team})
			}
			if r.SlotID > 0 {
				return m.pickAgentFor(r.TeamID, r.SlotID)
			}
			if r.WorkID > 0 {
				return m.jumpFromPanel(sample{work: factory.Work{ID: r.WorkID}}, now)
			}
		}
	}
	return nil
}

func renderInbox(s screen, p ink) string {
	a, w, h := s.inbox, s.Width, s.Height
	scope := s.TeamLabel
	if scope == "" {
		scope = "All teams"
		if a.team > 0 {
			scope = fmt.Sprintf("Team #%d", a.team)
		}
	}
	lines := []string{panelTitle(p, "Needs you", scope, w)}
	if h == 1 {
		return lines[0]
	}
	rails := frameRails(h, h-2)
	bottom := h - 1
	if rails {
		lines = append(lines, frameRule(p, "━", w))
		bottom--
	}
	add := func(text string) {
		if len(lines) < bottom {
			lines = append(lines, clip(text, w))
		}
	}
	switch {
	case a.err != nil:
		prefix := "Read failed"
		if !a.lastGood.IsZero() {
			prefix = "Showing last read"
		}
		add(p.apply(danger, prefix+" · "+plain(a.err.Error())))
	case len(a.Warnings) > 0:
		warn := "Partial · " + plain(a.Warnings[0])
		if n := len(a.Warnings) - 1; n > 0 {
			warn += fmt.Sprintf(" (+%d more)", n)
		}
		add(p.apply(alert, warn))
	case a.lastGood.IsZero():
		add(p.apply(quiet, "Reading team summary…"))
	}
	if len(a.Rows) == 0 && a.err == nil && !a.lastGood.IsZero() {
		if len(a.Warnings) == 0 {
			add(p.apply(ready, "Nothing needs you right now."))
		} else {
			add(p.apply(quiet, "No requests in the available observations."))
		}
	}
	hint := "r refresh  Esc back"
	var detail string
	if len(a.Rows) > 0 {
		sel := a.Rows[a.row]
		action := ""
		if sel.Supervisor {
			action = "Enter Supervisor"
		} else if sel.SlotID > 0 {
			action = "Enter agents"
		} else if sel.WorkID > 0 {
			action = "Enter work"
		}
		if action != "" {
			hint = action + "  " + hint
		}
		hint += "  ↑/↓ select"
		detail = plain(sel.Detail)
		if detail == "" {
			detail = plain(sel.Title)
		}
		if action == "" {
			detail += " · No linked work item"
		}
		room := bottom - len(lines)
		pin := room >= 3
		if pin {
			room--
		}
		first := max(0, a.row-room+1)
		for i := first; i < len(a.Rows) && i < first+room; i++ {
			r := a.Rows[i]
			label := plain(r.Title)
			if r.IssueNumber > 0 {
				label = fmt.Sprintf("GH#%d  %s", r.IssueNumber, label)
			}
			if r.SlotID > 0 {
				label += fmt.Sprintf(" · Slot #%d", r.SlotID)
			}
			if a.team == 0 {
				label += " · " + plain(r.Team)
			}
			if a.row == i {
				add(p.selection("> "+label, w))
			} else {
				add("  " + label)
			}
		}
		if pin {
			for len(lines) < bottom-1 {
				lines = append(lines, "")
			}
			add(p.apply(heading, detail))
		}
	}
	for len(lines) < bottom {
		lines = append(lines, "")
	}
	if rails {
		lines = append(lines, frameRule(p, "─", w))
	}
	lines = append(lines, commandBar(p, hint, w))
	return strings.Join(lines, "\n")
}
