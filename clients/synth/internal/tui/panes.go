package tui

import (
	"strings"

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
	open  [paneKinds]bool
	focus int
	full  bool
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
	// The focused pane, when it is open. Otherwise the last pane in display order.
	focused := visible[len(visible)-1]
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
func paneTitle(s screen, k paneKind) (title, key string) {
	switch k {
	case paneDetails:
		title, key = "Details", "d"
		if s.Selected != 0 {
			title += " · work " + workID(s.Selected)
		}
		if s.Pinned {
			title += " · not in this list"
		}
	}
	return title, key
}

// paneBody is the content of a pane in a w by h space.
func paneBody(s screen, p ink, k paneKind, w, h int) []string {
	if k == paneDetails {
		rows, _ := detailFacts(s, p, w, h)
		return rows
	}
	return nil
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
			name, _ := paneTitle(s, k)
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
		title, key := paneTitle(s, r.kind)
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
