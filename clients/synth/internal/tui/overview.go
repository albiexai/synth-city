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

// The Overview follows the Android Overview: how current the controller's
// observation is, the controller's own counts, and each active campaign's
// progress. It only reads. A count opens the workboard with that category.

// overviewReader is the part of the client that reads the Overview. A client
// without it has no Overview key.
type overviewReader interface {
	Overview(context.Context) (factory.Overview, error)
	ActiveCampaigns(context.Context) (factory.ActiveCampaigns, error)
}

// overviewRows lists the counts in display order. Each opens the board with its
// own category, except total, which opens all work.
var overviewRows = [...]string{"attention", "review", "active", "queued", "waiting", "split", "finished", "unknown", "total"}

var overviewLabels = map[string]string{
	"attention": "Needs attention", "review": "In review", "active": "Active", "queued": "Queued", "waiting": "Waiting",
	"split": "Split", "finished": "Finished", "unknown": "Unknown", "total": "All work",
}

const overviewMissingText = "Overview needs 4.5 or later"

type overviewCampaign struct {
	factory.ActiveCampaign
	stale bool // Progress is from an earlier read, because the refresh failed
}

type overviewPanel struct {
	ctx    context.Context
	cancel context.CancelFunc // set while a read is in flight
	due    time.Time

	counts *factory.Overview // the last good read
	readAt time.Time
	err    error // the last overview read failed with this

	campaigns   []overviewCampaign
	incomplete  bool  // some active campaigns could not be read
	listStale   bool  // the list read failed; the rows are from an earlier read
	campErr     error // the last list read failed with this, and no earlier rows exist
	campRefusal string

	selected int  // index in overviewRows
	scroll   int  // first visible line, when follow is false
	follow   bool // keep the selected count in view

	host       *factory.Host // the last good host report, for an admin
	hostSent   time.Time     // when the read of that report was sent
	hostTried  time.Time     // when the last read was sent
	hostErr    error
	hostCancel context.CancelFunc // set while a host read is in flight
}

type (
	overviewResult struct {
		panel *overviewPanel
		data  factory.Overview
		err   error
	}
	overviewCampaignsResult struct {
		panel *overviewPanel
		list  factory.ActiveCampaigns
		err   error
	}
)

func (m *model) openOverview(now time.Time) tea.Cmd {
	if m.overviewer == nil {
		m.notice("Overview is not available", now)
		return nil
	}
	m.overviewBack = nil
	m.overview = &overviewPanel{follow: true}
	return m.readOverview()
}

func (m *model) closeOverview() {
	if p := m.overview; p != nil && p.cancel != nil {
		p.cancel()
	}
	if p := m.overview; p != nil && p.hostCancel != nil {
		p.hostCancel()
		p.hostCancel, p.hostTried = nil, time.Time{} // no answer came: read again on return
	}
	m.overview = nil
}

func (m *model) readOverview() tea.Cmd {
	p := m.overview
	if p == nil || p.cancel != nil {
		return nil // never queue a second refresh
	}
	ctx, cancel := context.WithCancel(m.ctx)
	p.ctx, p.cancel, p.due = ctx, cancel, time.Time{}
	client := m.overviewer
	return func() tea.Msg {
		data, err := client.Overview(ctx)
		return overviewResult{p, data, err}
	}
}

// receiveOverview shows the counts at once, then reads the campaigns. A route
// the controller lacks, or a refused read, ends this refresh.
func (m *model) receiveOverview(msg overviewResult, now time.Time) tea.Cmd {
	p := m.overview
	if p == nil || p != msg.panel {
		return nil
	}
	p.err = msg.err
	if msg.err == nil {
		p.counts, p.readAt = &msg.data, now
	}
	if errors.Is(msg.err, factory.ErrOverviewMissing) || refusal(msg.err) != "" {
		p.cancel()
		p.cancel = nil
		if !errors.Is(msg.err, factory.ErrOverviewMissing) {
			p.due = now.Add(m.overviewPace())
		}
		return nil
	}
	ctx, client := p.ctx, m.overviewer
	// The list read shares the refresh's context, so closing the panel stops it.
	return func() tea.Msg {
		list, err := client.ActiveCampaigns(ctx)
		return overviewCampaignsResult{p, list, err}
	}
}

func (m *model) overviewPace() time.Duration { return max(30*time.Second, m.interval) }

func (m *model) receiveOverviewCampaigns(msg overviewCampaignsResult, now time.Time) tea.Cmd {
	p := m.overview
	if p == nil || p != msg.panel {
		return nil
	}
	p.cancel()
	p.cancel = nil
	if !m.frozen {
		p.due = now.Add(m.overviewPace())
	}
	p.campRefusal = refusal(msg.err)
	switch {
	case msg.err == nil:
		type key struct{ team, id int64 }
		prior := map[key]*factory.Progress{}
		for _, row := range p.campaigns {
			if row.Progress != nil {
				prior[key{row.TeamID, row.ID}] = row.Progress
			}
		}
		p.campaigns = p.campaigns[:0:0]
		for _, row := range msg.list.Rows {
			next := overviewCampaign{ActiveCampaign: row}
			if earlier := prior[key{row.TeamID, row.ID}]; row.ProgressFailed && earlier != nil {
				next.Progress, next.stale = earlier, true
			}
			p.campaigns = append(p.campaigns, next)
		}
		p.incomplete, p.listStale, p.campErr = msg.list.Incomplete, false, nil
	case p.campRefusal != "":
		p.campaigns, p.listStale, p.campErr = nil, false, nil
	default:
		p.listStale, p.campErr = len(p.campaigns) > 0, msg.err
	}
	return m.readHost(now)
}

func (m *model) overviewKey(key string, now time.Time) tea.Cmd {
	p := m.overview
	switch key {
	case "esc", "H":
		m.closeOverview()
	case "r":
		p.hostTried = time.Time{}
		return m.readOverview()
	case "up", "k":
		p.selected, p.follow = max(0, p.selected-1), true
	case "down", "j":
		p.selected, p.follow = min(len(overviewRows)-1, p.selected+1), true
	case "pgdown", "pgup":
		page := max(1, m.height-3)
		if key == "pgup" {
			page = -page
		}
		p.scroll, p.follow = max(0, p.scroll+page), false
	case "enter":
		if p.counts == nil {
			return nil
		}
		category := overviewRows[p.selected]
		if category == "total" {
			category = "all"
		}
		// The counts cover the whole factory, so the board must too: no team and no campaign scope.
		hadTeam := m.query.Team != 0
		m.closeOverview()
		m.overviewBack = p
		m.query.Team, m.teamName, m.query.Category = 0, "", category
		cmd := m.switchScope(false)
		if hadTeam {
			m.notice("Showing all teams", now) // after the switch, which clears the note
		}
		return cmd
	}
	return nil
}

// returnToOverview brings back the Overview that a count opened the board from, on the same row.
// It is a copy, so a late answer to a read that closing cancelled cannot reach it.
func (m *model) returnToOverview() tea.Cmd {
	back := *m.overviewBack
	m.overviewBack = nil
	back.ctx, back.cancel, back.follow = nil, nil, true
	back.host, back.hostErr, back.hostTried = nil, nil, time.Time{} // another user can be signed in now
	m.overview = &back
	return m.readOverview()
}

func overviewFresh(o *overviewPanel, now time.Time) bool {
	if o.counts == nil || o.err != nil {
		return false
	}
	age := now.Sub(o.counts.GeneratedAt)
	return age >= 0 && age < time.Minute
}

// overviewLines builds every line of the screen, and the line of the selected count.
func overviewLines(o *overviewPanel, now time.Time, p ink, w int) (lines []string, selected int) {
	add := func(style lipgloss.Style, text string) { lines = append(lines, p.apply(style, clip(plain(text), w))) }
	switch {
	case o.counts == nil && errors.Is(o.err, factory.ErrOverviewMissing):
		add(danger, overviewMissingText)
		add(quiet, "The workboard still works.")
		return lines, 0
	case o.counts == nil && o.err != nil:
		text := "Overview unavailable: " + plain(o.err.Error())
		if r := refusal(o.err); r != "" {
			text = r
		}
		add(danger, text)
		return lines, 0
	case o.counts == nil:
		add(quiet, "Reading the overview…")
		return lines, 0
	}
	seen := observedLabel(o.counts.GeneratedAt, now)
	if d := now.Sub(o.counts.GeneratedAt); d >= 0 && d < time.Minute {
		seen = fmt.Sprintf("observed %d s ago", int(d.Seconds()))
	}
	switch {
	case overviewFresh(o, now):
		add(ready, "Current · "+seen)
	case now.Before(o.counts.GeneratedAt):
		add(alert, "Stale · the observation time is ahead of this clock")
	default:
		add(alert, "Stale · "+seen)
	}
	if o.err != nil {
		add(danger, "Refresh failed. Showing the last overview.")
	}
	if host := hostLines(o, now); len(host) > 0 {
		add(sectionStyle, "Host")
		for _, line := range host {
			lines = append(lines, wrapText(p, "  ", line.text, w, line.style)...)
		}
	}
	count := func(name string, i int) {
		n := o.counts.Counts[name]
		mark := "  "
		if i == o.selected {
			mark = "› "
			selected = len(lines)
		}
		label := fmt.Sprintf("%s%-16s %5d", mark, overviewLabels[name], n)
		category := name
		if i == o.selected {
			lines = append(lines, p.apply(focus, clip(label, w)))
			return
		}
		lines = append(lines, p.apply(categoryStyle(category), clip(label, w)))
	}
	add(sectionStyle, "Needs you")
	for i := 0; i < 2; i++ {
		count(overviewRows[i], i)
	}
	add(sectionStyle, "Work")
	for i := 2; i < len(overviewRows); i++ {
		count(overviewRows[i], i)
	}
	if len(o.campaigns) > 0 || o.campRefusal != "" || o.campErr != nil || o.incomplete {
		add(sectionStyle, "Active campaigns")
	}
	if o.campRefusal != "" {
		add(danger, o.campRefusal)
	}
	if o.campErr != nil && o.campRefusal == "" && len(o.campaigns) == 0 {
		add(alert, "Active campaigns could not be read")
	}
	if o.listStale {
		add(alert, "Showing the last active campaign list.")
	}
	for _, c := range o.campaigns {
		lines = append(lines, campaignRowLines(c, o.listStale, p, w)...)
	}
	if o.incomplete {
		add(alert, "Some active campaigns could not be read")
	}
	return lines, selected
}

func campaignRowLines(c overviewCampaign, listStale bool, p ink, w int) []string {
	name := plain(c.Selector) + " · " + plain(c.Team)
	out := wrapText(p, "  ", name, w, itemStyle)
	pr := c.Progress
	if pr == nil || pr.Done == nil {
		return append(out, p.apply(quiet, clip("  Campaign progress unavailable", w)))
	}
	text := strconv.Itoa(*pr.Done) + " done"
	if pr.InScope != nil {
		text = fmt.Sprintf("%d of %d done", *pr.Done, *pr.InScope)
	}
	head := clip("  "+text, w)
	line := p.apply(stateStyle(meaningRunning), head)
	if pr.InScope != nil && *pr.InScope > 0 {
		// The bar takes only the room the line has left, so the line never passes the width.
		if cells := min(20, max(4, w-len(text)-6), w-ansi.StringWidth(head)-1); cells >= 1 {
			line += " " + bar(p, min(*pr.Done, *pr.InScope), *pr.InScope, cells)
		}
	}
	out = append(out, line)
	var notes []string
	staleFrom := -1 // the notes from here on are about staleness
	if pr.InScope == nil {
		notes = append(notes, "scope unknown")
	}
	if pr.Closed != nil && *pr.Closed > 0 {
		notes = append(notes, strconv.Itoa(*pr.Closed)+" closed without delivery")
	}
	if c.stale || listStale {
		staleFrom = len(notes)
		notes = append(notes, "Campaign progress is stale · refresh failed")
	}
	if pr.BacklogStale {
		if staleFrom < 0 {
			staleFrom = len(notes)
		}
		notes = append(notes, "Backlog observation is stale")
	}
	if len(notes) > 0 {
		out = append(out, noteLines(p, "  ", notes, staleFrom, w)...)
	}
	return out
}

func renderOverview(s screen, p ink) string {
	w, h := s.Width, s.Height
	if w < 1 || h < 1 {
		return ""
	}
	o := s.overview
	lines, selected := overviewLines(o, s.Now, p, w)
	var out []string
	room := h
	if h >= 3 {
		out = append(out, panelTitle(p, "Overview", plain(s.Host), w))
		room--
	}
	footer := h >= 2
	if footer {
		room--
	}
	start := min(max(0, o.scroll), max(0, len(lines)-room))
	if o.follow {
		start = min(max(0, start), max(0, len(lines)-room))
		if selected < start {
			start = selected
		}
		if selected >= start+room {
			start = selected - room + 1
		}
	}
	end := min(len(lines), start+room)
	out = append(out, lines[start:end]...)
	target := h
	if footer {
		target--
	}
	for len(out) < target {
		out = append(out, "")
	}
	if footer {
		hints := []string{"Enter open  ↑/↓ select  r refresh  Esc back", "Enter open  ↑/↓ move  r reload  Esc back", "Enter open  r reload  Esc back", "Esc back"}
		if len(lines) > room {
			hints = append([]string{"Enter open  ↑/↓ select  PgUp/PgDn scroll  r refresh  Esc back", "Enter open  ↑/↓ move  PgUp/PgDn  r reload  Esc back"}, hints...)
		}
		if o.counts == nil {
			hints = []string{"r refresh  Esc back", "r reload  Esc back", "Esc back"}
		}
		hint := hints[len(hints)-1]
		for _, h := range hints {
			if len(h) <= w {
				hint = h
				break
			}
		}
		out = append(out, commandBar(p, hint, w))
	}
	return strings.Join(out, "\n")
}

// noteLines lists notes on one line, as before. Notes from staleFrom on say that
// something is stale, so they are in the action tone. When the line does not fit,
// it wraps in one tone: the action tone if any note is stale.
func noteLines(p ink, indent string, notes []string, staleFrom, w int) []string {
	joined := strings.Join(notes, " · ")
	if staleFrom < 0 {
		return wrapText(p, indent, joined, w, quiet)
	}
	if ansi.StringWidth(indent+joined) > w {
		return wrapText(p, indent, joined, w, stateStyle(meaningAction))
	}
	line := p.apply(quiet, indent)
	for i, note := range notes {
		tone := quiet
		if i >= staleFrom {
			tone = stateStyle(meaningAction)
		}
		if i > 0 {
			line += p.apply(quiet, " · ")
		}
		line += p.apply(tone, plain(note))
	}
	return []string{line}
}
