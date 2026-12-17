package tui

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"strings"
	"time"

	tea "charm.land/bubbletea/v2"
	"charm.land/lipgloss/v2"
	"github.com/charmbracelet/x/ansi"

	"synth.local/client/internal/factory"
)

// The Campaigns view lists campaigns as the Android list does: live first, then
// finished, by cursor. A value the controller does not report shows as
// unknown, never as a default. The view is read-only.

// campaignPos is where the next page starts. Each filter has its own cursor chain.
type campaignPos struct {
	finished bool
	cursor   string
}

type campaignListPanel struct {
	team     int64
	teamName string
	items    []factory.Campaign
	ids      map[int64]bool
	next     *campaignPos // nil when every page is loaded
	loaded   int          // pages in the window
	total    int
	readAt   time.Time // zero until a read succeeds
	cancel   context.CancelFunc
	pending  string // "first" or "next" while a read runs
	failed   string // the read that failed last, if any
	err      error
	blocked  string // sign-in or permission refusal; no further reads
	row      int
	scroll   int
	notice   string // a short remark for the last key
	retro    *campaignRetro
}

type campaignListResult struct {
	panel   *campaignListPanel
	refresh bool
	pages   []factory.CampaignPage
	next    *campaignPos
	err     error
}

func (m *model) openCampaignList() tea.Cmd {
	m.closeCampaignList()
	m.campaignList = &campaignListPanel{team: m.query.Team, teamName: m.teamName, ids: map[int64]bool{}}
	return m.readCampaignList(true)
}

func (m *model) closeCampaignList() {
	if p := m.campaignList; p != nil {
		if p.cancel != nil {
			p.cancel()
		}
		if p.retro != nil && p.retro.cancel != nil {
			p.retro.cancel()
		}
	}
	m.campaignList = nil
}

// readCampaignList reads the first page of the window again (refresh) or the next page.
func (m *model) readCampaignList(refresh bool) tea.Cmd {
	p := m.campaignList
	if p.cancel != nil || p.blocked != "" || (!refresh && (p.next == nil || p.failed == "first")) {
		return nil
	}
	ctx, cancel := context.WithCancel(m.ctx)
	p.cancel, p.pending = cancel, "next"
	start := p.next
	if refresh {
		p.pending, start = "first", &campaignPos{}
	}
	client, team, loaded := m.client, p.team, p.loaded
	return func() tea.Msg {
		pages, next, err := campaignWindow(ctx, client, team, *start, refresh, loaded)
		return campaignListResult{p, refresh, pages, next, err}
	}
}

// campaignWindow follows the cursor chains. A refresh follows fresh cursors
// over the whole loaded window. The finished chain starts only when the live
// chain is exhausted and the controller counts finished campaigns.
func campaignWindow(ctx context.Context, client reader, team int64, pos campaignPos, refresh bool, loaded int) ([]factory.CampaignPage, *campaignPos, error) {
	var pages []factory.CampaignPage
	for {
		page, err := client.CampaignList(ctx, factory.CampaignQuery{Finished: pos.finished, Team: team, Cursor: pos.cursor})
		if err != nil {
			return nil, nil, err
		}
		next := &campaignPos{finished: pos.finished, cursor: page.NextCursor}
		skip := false
		switch {
		case page.NextCursor != "":
		case !pos.finished && page.Finished > 0:
			next, skip = &campaignPos{finished: true}, len(page.Items) == 0 // No live rows: show the first finished page at once.
		default:
			next = nil
		}
		if !skip {
			pages = append(pages, page)
		}
		if next == nil || (len(pages) > 0 && !(refresh && len(pages) < loaded)) {
			return pages, next, nil
		}
		pos = *next
	}
}

func (m *model) receiveCampaignList(msg campaignListResult, now time.Time) {
	p := m.campaignList
	if msg.panel != p || p == nil {
		return
	}
	p.cancel()
	p.cancel, p.pending = nil, ""
	switch blocked := campaignRefusal(msg.err); {
	case msg.err == nil:
		if msg.refresh {
			p.items, p.ids, p.loaded, p.row, p.scroll = nil, map[int64]bool{}, 0, 0, 0
		}
		for _, page := range msg.pages {
			for _, c := range page.Items {
				if !p.ids[c.ID] { // A campaign can move between filters during paging.
					p.ids[c.ID] = true
					p.items = append(p.items, c)
				}
			}
		}
		p.loaded += len(msg.pages)
		p.next, p.total, p.readAt, p.failed, p.err = msg.next, msg.pages[len(msg.pages)-1].Total, now, "", nil
	case blocked != "":
		p.items, p.ids, p.next, p.blocked = nil, map[int64]bool{}, nil, blocked
	default:
		p.failed, p.err = "next", msg.err
		if msg.refresh {
			p.failed = "first"
		}
	}
}

// campaignRefusal words a 401 or 403, which stop all further reads; any other error is "".
func campaignRefusal(err error) string {
	var he *factory.HTTPError
	switch {
	case errors.As(err, &he) && he.Status == http.StatusUnauthorized:
		return "Sign-in required · This controller requires sign-in to read campaigns."
	case errors.As(err, &he) && he.Status == http.StatusForbidden:
		return "Not allowed · You don’t have permission to view this information."
	}
	return ""
}

func (m *model) campaignListKey(key string) tea.Cmd {
	p := m.campaignList
	if p.retro != nil {
		return m.campaignRetroKey(key)
	}
	p.notice = ""
	switch key {
	case "enter":
		if p.row < len(p.items) {
			return m.openCampaignRetro(p.items[p.row])
		}
	case "esc", "C":
		m.closeCampaignList()
	case "r":
		return m.readCampaignList(true)
	case "]":
		return m.readCampaignList(false)
	case "up", "k":
		p.row, p.scroll = max(0, p.row-1), 0
	case "down", "j":
		p.row, p.scroll = min(max(0, len(p.items)-1), p.row+1), 0
	case "home", "g":
		p.row, p.scroll = 0, 0
	case "end", "G":
		p.row, p.scroll = max(0, len(p.items)-1), 0
	case "pgdown", "ctrl+d":
		p.scroll += 5
	case "pgup", "ctrl+u":
		p.scroll = max(0, p.scroll-5)
	}
	return nil
}

func renderCampaignList(s screen, p ink) string {
	if s.campaignList.retro != nil {
		return renderCampaignRetro(s, p)
	}
	w, h := s.Width, s.Height
	l := s.campaignList
	title := "Campaigns"
	if l.team > 0 {
		title += " · " + orElse(l.teamName, fmt.Sprintf("Team #%d", l.team))
	}
	lines := []string{screenTitle(p, title, w)}
	note := func(style lipgloss.Style, text string) {
		lines = append(lines, wrapText(p, "", text, w, style)...)
	}
	switch {
	case l.blocked != "":
		note(danger, l.blocked)
	case l.pending == "first":
		note(quiet, "Reading campaigns…")
	case l.failed == "first" && l.readAt.IsZero():
		note(danger, "Controller unavailable · "+plain(l.err.Error()))
	case l.failed == "first":
		note(danger, "Stale · refresh failed")
	}
	if l.notice != "" {
		note(quiet, l.notice)
	}
	if !l.readAt.IsZero() {
		note(quiet, observedLabel(l.readAt, s.Now))
		if len(l.items) == 0 && l.next == nil {
			note(quiet, "No campaigns · The controller has no active or finished campaigns.")
		} else {
			plural := "campaigns"
			if l.total == 1 {
				plural = "campaign"
			}
			note(quiet, fmt.Sprintf("%d loaded · %d %s", len(l.items), l.total, plural))
		}
	}
	switch {
	case l.pending == "next":
		note(quiet, "Reading next page…")
	case l.failed == "next":
		note(danger, "Could not load the next page. Showing loaded campaigns.")
	case l.next != nil && l.failed != "first":
		note(quiet, "] load more")
	}
	lines = append(lines, campaignListLines(s, p)...)
	hints := []string{"Enter retrospective", "Esc close", "↑/↓ select", "PgUp/PgDn scroll", "] more", "r reload"}
	for len(lines) < h-1 {
		lines = append(lines, "")
	}
	return strings.Join(append(lines[:min(h-1, len(lines))], commandBar(p, strings.Join(hints, "  "), w)), "\n")
}

// campaignListLines lists the campaigns; the view scrolls to keep the selected one in sight.
func campaignListLines(s screen, p ink) []string {
	l, w := s.campaignList, s.Width
	var lines []string
	var selected int
	for i, c := range l.items {
		if i == l.row {
			selected = len(lines)
		}
		name, tag := campaignTitle(c.Selector)
		head := name
		if tag != "" {
			head += "  [" + tag + "]"
		}
		if i == l.row {
			lines = append(lines, p.selection("> "+plain(head), w))
		} else {
			lines = append(lines, p.apply(itemStyle, clip("  "+plain(head), w)))
		}
		status, team := campaignStatus(c.Status), " · "+plain(orElse(c.TeamName, "Retired team"))
		if ansi.StringWidth("  "+status+team) <= w {
			lines = append(lines, p.apply(campaignTone(c.Status), "  "+status)+p.apply(quiet, team))
		} else {
			lines = append(lines, wrapText(p, "  ", status+team, w, quiet)...)
		}
		progress, barCells := campaignProgressLines(c, w-2)
		for i, line := range progress {
			lines = append(lines, wrapText(p, "  ", line, w, quiet)...)
			if i == 0 && barCells != nil && min(barCells.cells, w-2) >= 1 { // the bar sits under "N of M merged"
				lines = append(lines, "  "+bar(p, barCells.done, barCells.scope, min(barCells.cells, w-2)))
			}
		}
		source := "No snapshot yet"
		if c.Source != nil {
			source = "Counts from a " + c.Source.Kind + " snapshot · as of " + c.Source.AsOf.UTC().Format("2006-01-02 15:04 UTC")
		}
		lines = append(lines, wrapText(p, "  ", source, w, quiet)...)
		indented := func(label, value string, tone lipgloss.Style) {
			for _, line := range field(p, label, value, tone, w-2) {
				lines = append(lines, "  "+line)
			}
		}
		indented("Started", c.StartedAt.UTC().Format("2006-01-02 15:04 UTC"), noTone)
		switch {
		case !c.FinishedAt.IsZero():
			indented("Finished", c.FinishedAt.UTC().Format("2006-01-02 15:04 UTC"), noTone)
		case c.Status == "finished":
			indented("Finished", "date not reported", quiet)
		}
	}
	first := min(max(0, selected-min(selected, 3))+l.scroll, max(0, len(lines)-1))
	return lines[first:]
}

// campaignTitle formats only the selector kinds the controller defines.
func campaignTitle(selector string) (name, tag string) {
	kind, rest, ok := strings.Cut(selector, ":")
	if ok {
		if tag = map[string]string{"milestone": "Milestone", "label": "Label"}[kind]; tag != "" && strings.TrimSpace(rest) != "" {
			return strings.TrimSpace(rest), tag
		}
	}
	return selector, ""
}

func campaignStatus(status string) string {
	if label := map[string]string{"active": "Active", "finishing": "Finishing", "finished": "Finished"}[status]; label != "" {
		return label
	}
	return "Unknown"
}

var campaignExplanations = map[string]string{
	"not_read_yet":     "Progress not read yet. Open this campaign in the web UI to read it.",
	"no_snapshot":      "No snapshot was recorded for this campaign.",
	"before_recording": "This campaign predates progress recording.",
}

// campaignTone is the tone of a campaign's status word.
func campaignTone(status string) lipgloss.Style {
	switch status {
	case "active":
		return stateStyle(meaningRunning)
	case "finished":
		return stateStyle(meaningHealthy)
	}
	return quiet
}

// barSpec is a progress bar to draw below "N of M merged".
type barSpec struct{ done, scope, cells int }

// campaignProgressLines says how far a campaign is, or why that is unknown. The
// bar, when there is one, goes under the first line.
func campaignProgressLines(c factory.Campaign, width int) ([]string, *barSpec) {
	var lines []string
	var barCells *barSpec
	done, scope := c.Merged.Value, c.InScope.Value
	if done != nil && scope != nil {
		lines = append(lines, fmt.Sprintf("%d of %d merged", *done, *scope))
		if *scope > 0 && c.Source != nil {
			barCells = &barSpec{*done, *scope, min(20, max(4, width-6))}
		}
	}
	// The reasons are distinct codes; an absent code (no reason for an absent value) counts as unexplained.
	var codes []string
	seen := map[string]bool{}
	add := func(code string) {
		if !seen[code] {
			seen[code] = true
			codes = append(codes, code)
		}
	}
	for _, m := range []factory.CampaignMeasure{c.Merged, c.InScope} {
		if m.Reason != "" || (m.Value == nil && len(m.Reasons) == 0) {
			add(m.Reason)
		}
		for _, r := range m.Reasons {
			add(r)
		}
	}
	unexplained := false
	for _, code := range codes {
		if text, ok := campaignExplanations[code]; ok {
			lines = append(lines, text)
		} else {
			unexplained = true
		}
	}
	if unexplained {
		if done == nil || scope == nil {
			lines = append(lines, "Progress unknown")
		}
		for _, code := range codes {
			if _, ok := campaignExplanations[code]; !ok && code != "" {
				lines = append(lines, code)
			}
		}
	}
	if done == nil || scope == nil {
		if done != nil {
			lines = append(lines, fmt.Sprintf("Merged: %d", *done))
		}
		if scope != nil {
			lines = append(lines, fmt.Sprintf("In scope: %d", *scope))
		}
	}
	if n := c.Merged.UnknownCount; n != nil && *n > 0 {
		lines = append(lines, fmt.Sprintf("Merged: %d unknown", *n))
	}
	if n := c.InScope.UnknownCount; n != nil && *n > 0 {
		lines = append(lines, fmt.Sprintf("In scope: %d unknown", *n))
	}
	return lines, barCells
}
