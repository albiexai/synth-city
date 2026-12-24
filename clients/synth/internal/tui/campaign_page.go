package tui

import (
	"cmp"
	"fmt"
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
	// Items on hold, split or waiting are in scope and in no group above.
	if row.BacklogKnown && row.InScope > total {
		groups = append(groups, campaignGroup{row.InScope - total, "·", "on hold, split or waiting", quiet})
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

// workStatus words the controller's reason for an item's wait. It states
// nothing that the code does not: another code keeps the controller's sentence.
func workStatus(w factory.Work) (short, long string, style lipgloss.Style) {
	switch w.Reason {
	case "changes_requested":
		return "changes", "Changes asked in review", alert
	case "checks_running":
		return "checks", "Checks running", review
	case "checks_failing":
		return "checks", "A check failed", alert
	case "required_check_missing", "required_check_unsuccessful", "required_checks_inconclusive":
		return "checks", "Checks not passed yet", review
	case "work_assigned":
		return "building", "Building", accent
	case "pr_draft":
		return "draft", "The PR is a draft", quiet
	case "verifier_acceptance_missing", "verifier_acceptance_not_current", "head_changed_since_acceptance",
		"independent_acceptance_required", "independent_review_hold", "human_review":
		return "review", "Waiting for review", review
	}
	return plain(w.Category), cmp.Or(plain(w.Waiting), plain(w.Category)), quiet
}

// underWayItems is each item in one line, or in two where the pane is one of two
// columns. The owner is the first word of its name.
func underWayItems(work []factory.Work, p ink, two bool) [][]string {
	owners := make([]string, len(work))
	wide := 0
	for i, w := range work {
		if words := strings.Fields(plain(w.Owner)); len(words) > 0 {
			owners[i] = ansi.Truncate(words[0], 8, "…")
		}
		wide = max(wide, ansi.StringWidth(owners[i]))
	}
	var items [][]string
	for i, w := range work {
		short, long, style := workStatus(w)
		head := " " + p.apply(accent, pad(owners[i], wide)) + "  "
		title := plain(w.Title)
		if !two {
			items = append(items, []string{head + p.apply(style, pad(short, 8)) + "  " + title})
			continue
		}
		if w.IssueNumber > 0 {
			title = p.apply(link, workID(w.IssueNumber)) + "  " + title
			if w.PR > 0 {
				long += " · PR " + workID(w.PR)
			} else {
				long += " · no PR yet"
			}
		}
		items = append(items, []string{head + title, strings.Repeat(" ", wide+3) + p.apply(style, long)})
	}
	return items
}

func nextItems(next []factory.QueuedIssue, p ink) [][]string {
	var items [][]string
	for _, q := range next {
		line := " "
		if q.Position > 0 {
			line += fmt.Sprintf("%2d  ", q.Position)
		}
		if q.Number > 0 {
			line += p.apply(link, workID(q.Number)) + "  "
		}
		items = append(items, []string{line + plain(q.Title)})
	}
	return items
}

// listPane is a pane just tall enough for its notes and items, within room
// rows. A cut list keeps whole items and ends with the count that is left out.
// There is no pane without room for one row.
func listPane(p ink, title string, notes []string, items [][]string, total, width, room int) []string {
	if room < 3 {
		return nil
	}
	body, shown := notes, 0
	for _, item := range items {
		keep := 0
		if shown+1 < total {
			keep = 1 // the line that says how many more there are
		}
		if len(body)+len(item)+keep > room-2 {
			break
		}
		body, shown = append(body, item...), shown+1
	}
	if shown < total && len(body) < room-2 {
		body = append(body, p.apply(quiet, "     + "+strconv.Itoa(total-shown)+" more"))
	}
	return boxPane(p, title, "", body, width, min(room, len(body)+2), false)
}

// underWayPane is absent when the answer names no campaign to list.
func underWayPane(s screen, p ink, two bool, width, room int) []string {
	panel := s.campaigns
	if panel.rows[0].ID == 0 {
		return nil
	}
	title, known := "Under way", !panel.workRead.IsZero()
	var notes []string
	if known {
		title += " · " + strconv.Itoa(panel.workTotal)
	}
	if err := panel.workErr; err != nil {
		note := " Could not read the work list"
		if known {
			old := age(panel.workRead, s.Now)
			unit := map[string]string{"s": "s", "m": "min", "h": "h"}[old.suffix]
			note += " · read " + strconv.FormatInt(old.n, 10) + " " + unit + " ago"
		}
		notes = []string{p.apply(danger, note), p.apply(danger, " "+plain(err.Error()))}
	} else if known && panel.workTotal == 0 {
		notes = []string{p.apply(quiet, " No work is under way.")}
	}
	return listPane(p, title, notes, underWayItems(panel.work, p, two), panel.workTotal, width, room)
}

// nextPane is absent when the answer has no dispatch order.
func nextPane(s screen, p ink, width, room int) []string {
	next := s.campaigns.rows[0].Next
	if next == nil {
		return nil
	}
	var notes []string
	if len(next) == 0 {
		notes = []string{p.apply(quiet, " Nothing is queued.")}
	}
	return listPane(p, "Next · "+strconv.Itoa(len(next)), notes, nextItems(next, p), len(next), width, room)
}

// campaignLists puts Under way beside Next, or above it below narrowWidth.
// Under way takes its room first.
func campaignLists(s screen, p ink, width, room int) []string {
	row := s.campaigns.rows[0]
	two := width >= narrowWidth
	if !two || row.ID == 0 || row.Next == nil {
		under := underWayPane(s, p, two, width, room)
		return append(under, nextPane(s, p, width, room-len(under))...)
	}
	leftWidth := width*3/5 - 1
	left := underWayPane(s, p, true, leftWidth, room)
	right := nextPane(s, p, width-leftWidth-1, room)
	var lines []string
	for i := range max(len(left), len(right)) {
		l, r := "", ""
		if i < len(left) {
			l = left[i]
		}
		if i < len(right) {
			r = right[i]
		}
		lines = append(lines, pad(l, leftWidth)+" "+r)
	}
	return lines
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

	title := p.apply(accent, "SYNTH CITY")
	long, short, fresh := campaignFreshness(s)
	if host := plain(s.Host); host != "" {
		title += p.apply(quiet, " · "+host)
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
	named += p.apply(status, plain(row.Status))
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
		lines = append(lines, campaignLists(s, p, w, h-len(lines)-1)...)
	}
	for len(lines) < h-1 {
		lines = append(lines, "")
	}
	lines = append(lines[:max(0, h-1)], commandBar(p, "r reload  Esc back", w))
	return strings.Join(lines, "\n")
}
