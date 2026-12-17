package tui

import (
	"context"
	"strings"
	"time"

	tea "charm.land/bubbletea/v2"
	"github.com/charmbracelet/x/ansi"

	"synth.local/client/internal/factory"
	"synth.local/client/internal/termtext"
)

// An agentPane is what the Agent pane shows for one item: the newest output of the agent that
// owns it. Like the other panes, it is made for one item and thrown away when the selection moves.
type agentPane struct {
	work                     factory.Work
	pending, unread, noOwner bool // pending: the agents are not found yet
	cancelFind, cancelTail   context.CancelFunc
	findSeq                  uint64 // the discovery that counts: an answer to an older one is dropped
	found                    bool   // exactly one agent owns the item
	match                    factory.AgentPane
	matches                  int
	err                      error
	text                     string
	has                      bool // an output read has arrived
	lines                    []string
	width, offset            int
	follow                   bool // the pane shows the end of the output, and stays there as it grows
}

// agentFound is the answer of the agent discovery. agentTail is the answer of an output read.
type agentFound struct {
	pane  *agentPane
	seq   uint64
	panes []factory.AgentPane
	err   error
}

type agentTail struct {
	pane  *agentPane
	match factory.AgentPane // the agent that was read
	text  string
	err   error
}

// ownerPane finds the agent that owns an item. It finds none unless the item has a team and an
// owner slot, the same guard as the agents picker, so that an unslotted pane never matches.
func ownerPane(panes []factory.AgentPane, work factory.Work) (factory.AgentPane, int) {
	if work.TeamID <= 0 || work.OwnerSlotID <= 0 {
		return factory.AgentPane{}, 0
	}
	var match factory.AgentPane
	n := 0
	for _, p := range panes {
		if p.TeamID == work.TeamID && p.SlotID == work.OwnerSlotID {
			if n == 0 {
				match = p
			}
			n++
		}
	}
	return match, n
}

// sameAgent says two samples of an item have the same owner.
func sameAgent(a, b factory.Work) bool {
	return a.ID == b.ID && a.TeamID == b.TeamID && a.OwnerSlotID == b.OwnerSlotID
}

// followAgent makes the Agent pane show the owner of the selected item. It says whether the pane is
// new, and whether it waits for the settle to find the agents.
func (m *model) followAgent() (changed, settle bool) {
	if !m.panes.open[paneAgent] || m.follow {
		m.dropAgentPane()
		return false, false
	}
	work := m.shown()
	unread := m.pinned != nil && m.pinned.at.IsZero()
	if v := m.apane; v != nil && v.unread == unread && sameAgent(v.work, work) {
		return false, false
	}
	m.dropAgentPane()
	v := &agentPane{work: work, pending: true, follow: true}
	m.apane = v
	switch {
	case unread:
		v.pending, v.unread = false, true
		return true, false
	case work.TeamID <= 0 || work.OwnerSlotID <= 0:
		v.pending, v.noOwner = false, true // no slot: nothing to look for, and no request
		return true, false
	}
	return true, true
}

func (m *model) findAgents(v *agentPane) tea.Cmd {
	if v.cancelFind != nil {
		v.cancelFind() // one discovery at a time
	}
	ctx, cancel := context.WithCancel(m.ctx)
	v.cancelFind = cancel
	v.findSeq++
	seq, team, client := v.findSeq, v.work.TeamID, m.client
	return func() tea.Msg {
		panes, err := client.AgentPanes(ctx, team)
		return agentFound{v, seq, panes, err}
	}
}

// receiveAgentFound keeps the answer only for the pane on screen. With one owner, it starts reading its output.
func (m *model) receiveAgentFound(msg agentFound) tea.Cmd {
	v := msg.pane
	if v != m.apane || msg.seq != v.findSeq {
		return nil
	}
	if v.cancelFind != nil {
		v.cancelFind()
	}
	v.cancelFind, v.pending, v.err = nil, false, msg.err
	if msg.err != nil {
		return nil
	}
	old := v.match
	v.match, v.matches = ownerPane(msg.panes, v.work)
	v.found = v.matches == 1
	if !v.found || v.match.Pane != old.Pane || v.match.Target != old.Target {
		// No agent, several agents, or another agent than before (it was relaunched): the old text is not this agent's.
		v.text, v.has, v.lines, v.width, v.follow = "", false, nil, 0, true
	}
	if !v.found {
		return nil
	}
	return m.readTail(v)
}

func (m *model) readTail(v *agentPane) tea.Cmd {
	if v.cancelTail != nil || !v.found {
		return nil
	}
	ctx, cancel := context.WithCancel(m.ctx)
	v.cancelTail = cancel
	pane, client := v.match, m.client
	return func() tea.Msg {
		text, err := client.PreviewPaneTail(ctx, pane)
		return agentTail{v, pane, text, err}
	}
}

// receiveAgentTail keeps the output only for the pane on screen, so that output of another item never shows.
func (m *model) receiveAgentTail(msg agentTail) {
	v := msg.pane
	if v != m.apane || !v.found || msg.match.Pane != v.match.Pane || msg.match.Target != v.match.Target {
		return // the pane moved on, or the agent it read is not the one it shows
	}
	if v.cancelTail != nil {
		v.cancelTail()
	}
	v.cancelTail, v.err = nil, msg.err
	if msg.err != nil {
		return
	}
	v.text, v.has, v.width = termtext.Markdown(msg.text), true, 0 // the reader cleans it; the screen does not rely on that
}

// agentTick reads the output again. It runs on each board read, while the pane is open, has found its
// agent, and the board is not frozen. A read that is still running is not started twice.
func (m *model) agentTick() tea.Cmd {
	v := m.apane
	if !m.panes.open[paneAgent] || m.frozen || v == nil || !v.found {
		return nil
	}
	return m.readTail(v)
}

func (m *model) dropAgentPane() {
	if v := m.apane; v != nil {
		if v.cancelFind != nil {
			v.cancelFind()
		}
		if v.cancelTail != nil {
			v.cancelTail()
		}
	}
	m.apane = nil
}

// toggleAgent shows or hides the Agent pane. Showing it does not move focus.
func (m *model) toggleAgent() tea.Cmd {
	if m.panes.open[paneAgent] {
		m.closePane(paneAgent)
		return nil
	}
	m.panes.show(paneAgent)
	return m.followIssue()
}

// layout wraps the output for w columns, and keeps the offset in range for h rows. It returns how
// many output lines fit: one row less when the output is cut off, for the marker.
func (v *agentPane) layout(w, h int) int {
	if v.width != w {
		v.width = w
		v.lines = nil
		if v.text != "" {
			v.lines = strings.Split(ansi.Hardwrap(v.text, max(1, w), true), "\n")
		}
	}
	rows := h
	if len(v.lines) > h && h >= 2 {
		rows = h - 1
	}
	limit := max(0, len(v.lines)-rows)
	if v.follow {
		v.offset = limit
	}
	v.offset = min(max(v.offset, 0), limit)
	return rows
}

// agentPaneKey handles a key for the focused Agent pane. It reports whether the pane used the key.
func (m *model) agentPaneKey(key string, now time.Time) (tea.Cmd, bool) {
	v := m.apane
	if v == nil || v.noOwner || v.unread {
		return nil, false
	}
	if key == "r" {
		if v.cancelFind != nil || v.cancelTail != nil { // a read is running
			return nil, true
		}
		// Look for the agents again before reading: the agent may have been relaunched, or may
		// have started since. No read runs until the discovery answers, and one press makes one discovery.
		v.pending, v.err, v.found = true, nil, false
		return m.findAgents(v), true
	}
	if !v.found || !v.has || v.err != nil {
		return nil, false
	}
	w, h := m.paneInner(paneAgent, now)
	rows := v.layout(w, h)
	limit := max(0, len(v.lines)-rows)
	switch key {
	case "up", "k":
		v.offset--
	case "down", "j":
		v.offset++
	case "pgup":
		v.offset -= max(1, rows-1)
	case "pgdown", " ":
		v.offset += max(1, rows-1)
	case "home", "g":
		v.offset = 0
	case "end", "G":
		v.offset = limit
	default:
		return nil, false
	}
	v.offset = min(max(v.offset, 0), limit)
	v.follow = v.offset == limit // scrolling up leaves the end; coming back to it follows the output again
	return nil, true
}

// agentPaneBody is the Agent pane's text: a message, or the newest lines of the agent's output.
func agentPaneBody(s screen, p ink, w, h int) []string {
	v := s.AgentPane
	switch {
	case v == nil:
		return nil
	case v.unread:
		return []string{p.apply(quiet, "The item's details are not read yet")}
	case v.noOwner:
		return []string{p.apply(quiet, "No agent terminal for this item")}
	case v.err != nil:
		return append(field(p, "", v.err.Error(), stateStyle(meaningFailed), w), p.apply(quiet, "r retry"))
	case v.pending || v.cancelFind != nil:
		return []string{p.apply(quiet, "Reading agent output…")}
	case v.matches == 0:
		return []string{p.apply(quiet, "No agent terminal for this item")}
	case v.matches > 1:
		return []string{p.apply(quiet, "Several agents match; press m to choose")}
	case !v.has:
		return []string{p.apply(quiet, "Reading agent output…")}
	case v.text == "":
		return []string{p.apply(quiet, "No output yet")}
	}
	rows := v.layout(w, h)
	out := make([]string, 0, h)
	for _, line := range v.lines[v.offset:min(len(v.lines), v.offset+rows)] {
		out = append(out, clip(line, w))
	}
	if len(v.lines) > rows {
		out = append(out, p.apply(quiet, clip(moreMarker(v.offset, len(v.lines)-rows), w)))
	}
	return out
}

// agentTitle is the Agent pane's title: the agent's name once it is found.
func agentTitle(v *agentPane) string {
	if v != nil && v.found && plain(v.match.Name) != "" {
		return "Agent · " + plain(v.match.Name)
	}
	return "Agent"
}
