package tui

import (
	"fmt"
	"strings"
	"time"

	tea "charm.land/bubbletea/v2"

	"charm.land/lipgloss/v2"
	"github.com/charmbracelet/x/ansi"
)

// paneKind names a pane. The constants are in display order, left to right.
type paneKind int

const (
	paneDetails paneKind = iota
	paneIssue
	panePR
	paneAgent
)

const paneKinds = 4

// focusList is the focus when the work list owns the keys.
const focusList = -1

// paneSet says which panes are open, which one has focus, and whether the focused
// one fills the screen. focus is focusList or a paneKind.
type paneSet struct {
	open   [paneKinds]bool
	focus  int
	full   bool
	opened int // the pane opened last, as its kind plus one; 0 when none was
}

// show opens a pane, and makes it the one on screen when only one fits. A pane that
// fills the screen, or the list in full screen, would hide it, so it gives way. Opening
// from the list does not move focus. Opening from another pane moves focus to the new
// pane, because the focused pane is the one that shows when only one fits.
func (s *paneSet) show(k paneKind) {
	s.open[k], s.opened = true, int(k)+1
	if s.focus != focusList {
		s.focus = int(k) // a full screen stays, and now shows the new pane
	}
	if s.full && s.focus != int(k) {
		s.full = false
	}
}

// visible lists the open panes in display order.
func (s paneSet) visible() []paneKind {
	var out []paneKind
	for k := range s.open {
		if s.open[k] {
			out = append(out, paneKind(k))
		}
	}
	return out
}

// hide closes a pane. When it had focus, focus goes to the previous open pane in display
// order, else the next one, else the list, and a full screen ends.
func (s *paneSet) hide(k paneKind) {
	s.open[k] = false
	if s.focus == int(k) {
		s.focus, s.full = focusList, false
		for j := int(k) - 1; j >= 0; j-- {
			if s.open[j] {
				s.focus = j
				return
			}
		}
		for j := int(k) + 1; j < paneKinds; j++ {
			if s.open[j] {
				s.focus = j
				return
			}
		}
	}
	if len(s.visible()) == 0 {
		s.full = false
	}
}

// paneRect is a place in the body area. The list and every pane are rectangles.
type paneRect struct {
	kind       paneKind
	x, y, w, h int
}

// paneLayout is where the list and the panes go. tabs is set when more than one
// pane is open and only one fits, below 100 columns: it lists them for a tab strip,
// which takes the first row of the pane area. A zero-size list means the list is absent.
type paneLayout struct {
	list  paneRect
	panes []paneRect
	tabs  []paneKind
	full  bool
}

// paneWeight is the share of the width of each pane. Details has short content.
var paneWeight = [paneKinds]int{2, 3, 4, 3}

const (
	narrowWidth = 100 // below this, one pane shows at a time
	minListRows = 5
)

// layoutPanes places the list and the open panes in a body of width by height.
// The caller passes forceFull when the terminal is too short for panes beside the list.
// Nothing it returns is negative, at any size.
func layoutPanes(width, height int, s paneSet, forceFull bool) paneLayout {
	width, height = max(0, width), max(0, height)
	whole := paneRect{w: width, h: height}
	visible := s.visible()
	if len(visible) == 0 {
		return paneLayout{list: whole}
	}
	// The focused pane, when it is open. Otherwise the pane opened last, or else the last in display order.
	focused := visible[len(visible)-1]
	if k := s.opened - 1; k >= 0 && k < paneKinds && s.open[k] {
		focused = paneKind(k)
	}
	if s.focus >= 0 && s.focus < paneKinds && s.open[s.focus] {
		focused = paneKind(s.focus)
	}
	full := s.full || forceFull
	if full {
		if s.focus == focusList && s.full && !forceFull {
			return paneLayout{list: whole, full: true}
		}
		return paneLayout{panes: []paneRect{{kind: focused, w: width, h: height}}, full: true}
	}
	list := paneRect{w: width, h: min(height, max(minListRows, height*40/100))}
	below := height - list.h
	if below < 3 { // a pane needs its border and one row
		return paneLayout{list: whole}
	}
	out := paneLayout{list: list}
	area := paneRect{y: list.h, w: width, h: below}
	if width < narrowWidth {
		if len(visible) > 1 {
			out.tabs = visible
			area.y, area.h = area.y+1, area.h-1
			if area.h < 3 {
				return paneLayout{list: whole, tabs: out.tabs}
			}
		}
		area.kind = focused
		out.panes = []paneRect{area}
		return out
	}
	total := 0
	for _, k := range visible {
		total += paneWeight[k]
	}
	x := 0
	for i, k := range visible {
		w := width * paneWeight[k] / total
		if i == len(visible)-1 {
			w = width - x // the remainder goes to the last pane
		}
		out.panes = append(out.panes, paneRect{kind: k, x: x, y: area.y, w: w, h: area.h})
		x += w
	}
	return out
}

// boxPane draws a bordered pane of exactly w by h cells, with the title and its
// key on the top edge and the body clipped inside. A focused pane has a thick
// border and a ▶ before its title, so it is plain to see without colour.
func boxPane(p ink, title, key string, body []string, w, h int, focused bool) []string {
	if w < 1 || h < 1 {
		return nil
	}
	border, tone := lipgloss.RoundedBorder(), rail
	if focused {
		border, tone = lipgloss.ThickBorder(), accent
		title = "▶ " + title
	}
	edge := func(s string) string { return p.apply(tone, s) }
	if w < 4 || h < 3 { // too small for a frame: the title alone
		return []string{pad(clip(title, w), w)}
	}
	head := " " + title
	if key != "" {
		head += "  " + key
	}
	head = clip(head+" ", w-2)
	top := edge(border.TopLeft) + p.apply(tone, head) + edge(strings.Repeat(border.Top, max(0, w-2-ansi.StringWidth(head)))+border.TopRight)
	rows := []string{top}
	for i := range h - 2 {
		line := ""
		if i < len(body) {
			line = body[i]
		}
		rows = append(rows, edge(border.Left)+pad(clip(line, w-2), w-2)+edge(border.Right))
	}
	return append(rows, edge(border.BottomLeft+strings.Repeat(border.Bottom, w-2)+border.BottomRight))
}

// paneTitle is the title and toggle key of a pane. A pane names the item its
// content belongs to; "not in this list" says the item has left the current page.
// In full screen, the title also says where the item is in the list: "2 of 5".
func paneTitle(s screen, k paneKind, full bool) (title, key string) {
	switch k {
	case paneIssue:
		title, key = "Issue", "i"
		if v := s.IssuePane; v != nil && !v.noRef && !v.unread {
			switch n := workID(v.work.IssueNumber); {
			case v.loading() && !v.refreshing:
				title = "Reading issue " + n + "…"
			case v.refreshing:
				title = "Issue " + n + " · refreshing"
			default:
				title = "Issue " + n
			}
		}
	case panePR, paneAgent:
		// These panes get their content in later tasks. Until then each has a title.
		title, key = [...]string{panePR: "PR", paneAgent: "Agent"}[k], [...]string{panePR: "D", paneAgent: "L"}[k]
		if s.Selected != 0 {
			title += " · work " + workID(s.Selected)
		}
	case paneDetails:
		title, key = "Details", "d"
		if s.Selected != 0 {
			title += " · work " + workID(s.Selected)
		}
		if s.Pinned {
			title += " · not in this list"
		} else if full {
			for i := range s.Items {
				if s.Items[i].ID == s.Selected {
					title += fmt.Sprintf(" · %d of %d", i+1, len(s.Items))
					break
				}
			}
		}
	}
	return title, key
}

// paneBody is the content of a pane in a w by h space.
func paneBody(s screen, p ink, k paneKind, w, h int) []string {
	switch k {
	case paneDetails:
		rows, _ := detailWindow(s, p, w, h)
		return rows
	case paneIssue:
		return issuePaneBody(s, p, w, h)
	}
	return nil
}

// issuePaneBody is the Issue pane's text: the issue, or its comments under a heading.
func issuePaneBody(s screen, p ink, w, h int) []string {
	v := s.IssuePane
	switch {
	case v == nil:
		return nil
	case v.noRef:
		return []string{p.apply(quiet, "No GitHub issue for this item")}
	case v.unread:
		return []string{p.apply(quiet, "The item's details are not read yet")}
	}
	var rows []string
	if v.showComments {
		head := fmt.Sprintf("Comments · page %d", v.comments.page)
		if v.comments.page > 1 {
			head += "  [ prev"
		}
		if v.comments.data.HasNext {
			head += "  ] next"
		}
		rows = append(rows, p.apply(accent, clip(head, w)))
	}
	text := v.window(w, h)
	pane := v.pane()
	margin := strings.Repeat(" ", issueMargin(w))
	for _, l := range pane.lines[pane.offset:min(len(pane.lines), pane.offset+text)] {
		rows = append(rows, margin+toneRow(p, l, w-len(margin)))
	}
	if len(pane.lines) > text && text < v.rows(h) { // a row was kept for the marker
		rows = append(rows, p.apply(quiet, clip(moreMarker(pane.offset, len(pane.lines)-text), w)))
	}
	return rows
}

// paneRows draws the board with panes open: the list in a box on top, then the
// open panes side by side, or one pane under a tab strip when the width is short.
// A pane that fills the body (full screen) replaces the list.
func paneRows(s screen, p ink, width, height int) []string {
	l := layoutPanes(width, height, s.Panes, s.Height < 20)
	var rows []string
	if l.list.w > 0 && l.list.h > 0 {
		list := listRows(s, p, max(1, l.list.w-2), max(1, l.list.h-2))
		rows = append(rows, boxPane(p, "Work", "", list, l.list.w, l.list.h, s.Panes.focus == focusList)...)
	}
	if l.tabs != nil {
		var tabs []string
		for _, k := range l.tabs {
			name, _ := paneTitle(s, k, false)
			name, _, _ = strings.Cut(name, " · ")
			style := quiet
			if k == l.panes[0].kind {
				style = accent
			}
			tabs = append(tabs, p.apply(style, name))
		}
		rows = append(rows, clip(strings.Join(tabs, p.apply(quiet, " · ")), width))
	}
	var boxes [][]string
	for _, r := range l.panes {
		title, key := paneTitle(s, r.kind, l.full)
		body := paneBody(s, p, r.kind, max(1, r.w-2), max(1, r.h-2))
		boxes = append(boxes, boxPane(p, title, key, body, r.w, r.h, s.Panes.focus == int(r.kind)))
	}
	for i := 0; len(boxes) > 0 && i < len(boxes[0]); i++ {
		var line strings.Builder
		for _, b := range boxes {
			if i < len(b) {
				line.WriteString(b[i])
			}
		}
		rows = append(rows, line.String())
	}
	return rows
}

// globalKey is true for the keys that work whichever pane has focus. No pane takes them for itself.
func globalKey(key string) bool {
	switch key {
	case "tab", "shift+tab", "shift+up", "shift+down", "f", "esc", "d", "enter", "i", "D", "L", "?", "q":
		return true
	}
	return false
}

// listOnlyKey is true for the keys that belong to the list. With a pane focused they do nothing.
func listOnlyKey(key string) bool {
	switch key {
	case "c", "s", "t", "w", "/", "[", "]", " ":
		return true
	}
	return false
}

// forcedFull says the terminal is too short for panes beside the list: a pane fills the body.
func (m *model) forcedFull() bool { return m.height > 0 && m.height < 20 }

// cycleFocus moves focus through the list and then the open panes, in display order.
func (m *model) cycleFocus(direction int) {
	order := []int{focusList}
	for _, k := range m.panes.visible() {
		order = append(order, int(k))
	}
	at := 0
	for i, f := range order {
		if f == m.panes.focus {
			at = i
		}
	}
	m.panes.focus = order[(at+direction+len(order))%len(order)]
}

// paneGlobal handles the keys that act on the panes as a whole. It reports whether it used the key.
func (m *model) paneGlobal(key string, now time.Time) (tea.Cmd, bool) {
	switch key {
	case "tab":
		m.cycleFocus(1)
	case "shift+tab":
		m.cycleFocus(-1)
	case "shift+up", "shift+down":
		step := map[string]int{"shift+up": -1, "shift+down": 1}[key]
		return m.move(step, now), true
	case "f":
		if !m.forcedFull() && len(m.panes.visible()) > 0 {
			m.panes.full = !m.panes.full
		}
	case "D", "L":
		// The PR and Agent panes are built in later tasks.
	case "esc":
		switch {
		case m.panes.full && !m.forcedFull():
			m.panes.full = false
		default: // under forced full screen, Esc is the ordinary Esc: it closes the pane after any jump is undone
			return nil, false
		}
	default:
		return nil, false
	}
	return nil, true
}

// paneKey handles a key for the focused pane. It reports whether the pane used the key.
func (m *model) paneKey(kind paneKind, key string, now time.Time) (tea.Cmd, bool) {
	if kind == paneIssue {
		return m.issuePaneKey(key, now)
	}
	if kind != paneDetails {
		return nil, false
	}
	limit, page := m.detailsLimit(now)
	at := &m.paneScroll[paneDetails]
	*at = max(0, min(*at, limit)) // the content may have got shorter since it was drawn
	switch key {
	case "up", "k":
		*at--
	case "down", "j":
		*at++
	case "pgup":
		*at -= page
	case "pgdown":
		*at += page
	case "home", "g":
		*at = 0
	case "end", "G":
		*at = limit
	default:
		return nil, false
	}
	*at = max(0, min(*at, limit))
	return nil, true
}

// detailsLimit is how far the Details pane can scroll, and how many rows make a page.
func (m *model) detailsLimit(now time.Time) (limit, page int) {
	s := m.screen(now)
	s.DetailScroll = 0
	f := compose(s, false)
	l := layoutPanes(s.Width, f.body, s.Panes, m.forcedFull())
	for _, r := range l.panes {
		if r.kind == paneDetails {
			_, limit = detailWindow(s, false, max(1, r.w-2), max(1, r.h-2))
			return limit, max(1, r.h-3)
		}
	}
	return 0, 1
}
