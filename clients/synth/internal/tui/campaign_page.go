package tui

import (
	"cmp"
	"math"
	"strconv"
	"strings"
	"time"

	"charm.land/lipgloss/v2"
	"github.com/charmbracelet/x/ansi"

	"synth.local/client/internal/factory"
)

// The page of one campaign: its name and age, then the board's panes.

// campaignGroup is one part of the campaign's issues. Each has its own fill, so
// the bar reads without colour.
type campaignGroup struct {
	n           int
	fill, label string
	style       lipgloss.Style
}

// campaignGroups splits the issues into groups that add up to total. Without a
// backlog only the known groups are there.
func campaignGroups(row factory.CampaignProgress) (groups []campaignGroup, total int) {
	groups = []campaignGroup{
		{row.Done, "█", "delivered", ready},
		{row.UnderWay, "▓", "under way", accent},
		{row.Attention, "!", "need you", alert},
		{row.Queued, "▒", "queued", heading},
	}
	if row.Attention == 1 {
		groups[2].label = "needs you"
	}
	if row.BacklogKnown {
		groups = append(groups, campaignGroup{row.ToDo - row.Queued, "░", "not started", quiet})
	}
	for _, g := range groups {
		total += g.n
	}
	// Deferred, split and waiting items are in scope and in no group above.
	if row.BacklogKnown && row.InScope > total {
		groups = append(groups, campaignGroup{row.InScope - total, "·", "other", quiet})
		total = row.InScope
	}
	return groups, total
}

// campaignPace says on which day the campaign ends at its pace so far, or why
// there is no day. An unknown backlog never reads as no work remaining.
func campaignPace(row factory.CampaignProgress, total int) (string, lipgloss.Style) {
	remaining := total - row.Done
	switch {
	case !row.BacklogKnown:
		return "No date: the backlog is unknown", alert
	case row.BacklogStale:
		return "No date: the backlog reading is old", alert
	case total == 0:
		return "No date: no issues in scope", quiet
	case remaining == 0:
		return "No work remaining", ready
	case row.Done < 5:
		return "No date yet: fewer than 5 deliveries", quiet
	case row.StartedAt.IsZero() || !row.AsOf.After(row.StartedAt):
		return "No date: the start time is unknown", quiet
	}
	ns := float64(row.AsOf.Sub(row.StartedAt)) * float64(remaining) / float64(row.Done)
	if ns >= float64(math.MaxInt64) {
		return "No date: too far ahead", quiet
	}
	return "At this pace: " + row.AsOf.Add(time.Duration(ns)).Local().Format("Mon 2 Jan"), heading
}

// flow joins the items into lines of at most width cells. An item moves to the
// next line before it is cut.
func flow(items []string, width int) []string {
	var lines []string
	line := ""
	for _, item := range items {
		if line != "" && ansi.StringWidth(line)+3+ansi.StringWidth(item) > width {
			lines, line = append(lines, line), ""
		}
		if line != "" {
			line += "   "
		}
		line += item
	}
	if line != "" {
		lines = append(lines, line)
	}
	return lines
}

// campaignProgressBody is the content of the Progress pane, width cells wide.
func campaignProgressBody(row factory.CampaignProgress, p ink, width int) []string {
	groups, total := campaignGroups(row)
	count := strconv.Itoa(row.Done) + " done"
	if row.BacklogKnown && total > 0 {
		percent := int(100 * float64(row.Done) / float64(total))
		count = strconv.Itoa(percent) + "%  done   " + strconv.Itoa(row.Done) + " of " + strconv.Itoa(total) + " issues"
	}
	pace, style := campaignPace(row, total)
	var body []string
	if gap := width - ansi.StringWidth(count) - ansi.StringWidth(pace); gap >= 3 {
		body = []string{p.apply(ready, count) + strings.Repeat(" ", gap) + p.apply(style, pace)}
	} else {
		for part := range strings.SplitSeq(ansi.Wrap(count, width, ""), "\n") {
			body = append(body, p.apply(ready, part))
		}
		for part := range strings.SplitSeq(ansi.Wrap(pace, width, ""), "\n") {
			body = append(body, p.apply(style, part))
		}
	}
	var bar strings.Builder
	var legend []string
	sum, from := 0.0, 0
	for _, g := range groups {
		if g.n <= 0 {
			continue
		}
		sum += float64(g.n)
		to := min(width, int(sum/float64(total)*float64(width)))
		bar.WriteString(p.apply(g.style, strings.Repeat(g.fill, max(0, to-from))))
		from = max(from, to)
		legend = append(legend, p.apply(g.style, g.fill+" "+strconv.Itoa(g.n)+" "+g.label))
	}
	if bar.Len() > 0 {
		body = append(body, bar.String())
	}
	if !row.BacklogKnown {
		legend = append(legend, p.apply(alert, "backlog unknown: known issues only"))
	}
	body = append(body, flow(legend, width)...)
	if row.Closed > 0 {
		body = append(body, p.apply(quiet, strconv.Itoa(row.Closed)+" closed without delivery, not counted"))
	}
	return body
}

// sides puts right at the end of the line. It takes the first of the choices
// that leaves three cells after left, and none when no choice does.
func sides(p ink, left string, width int, style lipgloss.Style, choices ...string) string {
	for _, right := range choices {
		if gap := width - ansi.StringWidth(left) - ansi.StringWidth(right); right != "" && gap >= 3 {
			return left + strings.Repeat(" ", gap) + p.apply(style, right)
		}
	}
	return clip(left, width)
}

// campaignFreshness is the state and the age of the reading, long then short.
func campaignFreshness(s screen) (long, short string, style lipgloss.Style) {
	state, style := "● Live", ready
	switch {
	case strings.HasPrefix(s.Status, "Frozen"):
		state, style = "Frozen", alert
	case s.campaigns.err != nil:
		state, style = "Cached", alert
	}
	a := age(s.campaigns.lastGood, s.Now)
	unit := map[string]string{"s": "s", "m": "min", "h": "h"}[a.suffix]
	read := strconv.FormatInt(a.n, 10) + " " + unit
	return state + " · read " + read + " ago", state + " · " + read, style
}

// campaignElapsed is the time from the start to the reading, or empty.
func campaignElapsed(row factory.CampaignProgress) string {
	if row.StartedAt.IsZero() || row.AsOf.Before(row.StartedAt) {
		return ""
	}
	d := row.AsOf.Sub(row.StartedAt)
	minutes := strconv.Itoa(int(d/time.Minute)%60) + " min"
	if d < time.Hour {
		return minutes
	}
	return strconv.Itoa(int(d/time.Hour)) + " h " + minutes
}

func renderCampaignPage(s screen, p ink) string {
	w, h := s.Width, s.Height
	panel := s.campaigns
	row := panel.rows[0]

	brand := p.apply(accent, clip("SYNTH CITY", w))
	long, short, fresh := campaignFreshness(s)
	title := brand
	if host := plain(s.Host); host != "" {
		title = clip(brand+p.apply(quiet, " · "+host), w)
	}
	top := sides(p, title, w, fresh, long, short)

	name, tag := campaignTitle(plain(row.Selector))
	named := p.apply(heading, name)
	if tag != "" {
		named += "  " + p.apply(quiet, tag)
	}
	if named != "" {
		named += "   "
	}
	status := accent
	switch row.Status {
	case "finishing":
		status = review
	case "observed":
		status = quiet
	}
	named = clip(named+p.apply(status, plain(row.Status)), w)
	team := plain(row.Team.Name)
	if panel.team > 0 {
		team = cmp.Or(plain(panel.name), plain(s.TeamLabel), team)
	}
	elapsed := campaignElapsed(row)
	join := func(parts ...string) string {
		var out []string
		for _, part := range parts {
			if part != "" {
				out = append(out, part)
			}
		}
		return strings.Join(out, " · ")
	}
	right := []string{join(team, elapsed), cmp.Or(elapsed, team)}
	if elapsed != "" && w >= narrowWidth {
		started := "started " + row.StartedAt.Local().Format("2 Jan 15:04")
		right = append([]string{join(team, started, elapsed)}, right...)
	}
	second := sides(p, named, w, quiet, right...)

	lines := []string{top, second}
	if panel.err != nil {
		lines = append(lines, p.apply(danger, clip("Refresh failed: "+plain(panel.err.Error()), w)))
	}
	// A pane without room for one row is left out.
	if room := h - len(lines) - 1; room >= 3 {
		var body []string
		for _, line := range campaignProgressBody(row, p, max(1, w-4)) {
			body = append(body, " "+line)
		}
		lines = append(lines, boxPane(p, "Progress", "", body, w, min(room, len(body)+2), false)...)
	}
	for len(lines) < h-1 {
		lines = append(lines, "")
	}
	lines = append(lines[:max(0, h-1)], commandBar(p, "r reload  Esc back", w))
	return strings.Join(lines, "\n")
}
