package tui

import (
	"cmp"
	"fmt"
	"math"
	"regexp"
	"slices"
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
		{row.Attention, "!", "need attention", alert},
		{row.Queued, "▒", "queued", heading},
	}
	if row.Attention == 1 {
		groups[2].label = "needs attention"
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
	case row.StartedAt.IsZero() || !row.AsOf.After(row.StartedAt):
		return "No date: the start time is unknown", quiet
	// Done also counts deliveries before the start, so it cannot give the pace.
	case !row.SinceStartKnown:
		return "No date: deliveries before the start are not separated", quiet
	case row.SinceStart < 5:
		return "No date yet: fewer than 5 deliveries", quiet
	}
	ns := float64(row.AsOf.Sub(row.StartedAt)) * float64(remaining) / float64(row.SinceStart)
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

// hourChart has one cell for each hour. An hour without a delivery has the
// lowest cell, and every other hour a taller one.
func hourChart(counts []int) (chart string, sum int) {
	cells, most := []rune("▁▂▃▄▅▆▇█"), 1
	for _, n := range counts {
		most, sum = max(most, n), sum+n
	}
	for _, n := range counts {
		chart += string(cells[(n*7+most-1)/most])
	}
	return chart, sum
}

// hourAverage words the deliveries an hour. It never says more than is known.
func hourAverage(sum, hours int, atLeast bool) string {
	switch {
	case atLeast && sum >= hours:
		return "at least " + strconv.Itoa(sum/hours) + " an hour"
	case atLeast:
		return "some delivery times are unknown"
	case sum == 0 && hours == 1:
		return "none in the last full hour"
	case sum == 0:
		return "none in the last " + strconv.Itoa(hours) + " full hours"
	case sum < hours:
		return "less than 1 an hour"
	}
	return "about " + strconv.Itoa((2*sum+hours)/(2*hours)) + " an hour"
}

// deliveredLines is the chart of the hours and the closed count, on one line
// when both fit. Without counts only the closed count is there.
func deliveredLines(row factory.CampaignProgress, p ink, width int) []string {
	var lines []string
	if len(row.PerHour) > 0 {
		chart, sum := hourChart(row.PerHour)
		average := hourAverage(sum, len(row.PerHour), row.PerHourAtLeast)
		name := "Delivered per hour  "
		if ansi.StringWidth(name+chart+"   "+average) > width {
			name = "Per hour  "
		}
		lines = flow([]string{name + p.apply(ready, chart), average}, width)
	}
	// The issues that the finish day leaves out: each on the line of the chart when it fits there.
	for _, outside := range []struct {
		n    int
		what string
	}{{row.Closed, "closed without delivery"}, {row.Elsewhere, "with another factory"}} {
		if outside.n <= 0 {
			continue
		}
		text := strconv.Itoa(outside.n) + " " + outside.what + ", not counted"
		if len(lines) == 1 {
			if gap := width - ansi.StringWidth(lines[0]) - ansi.StringWidth(text); gap >= 3 {
				lines[0] += strings.Repeat(" ", gap) + p.apply(quiet, text)
				continue
			}
		}
		lines = append(lines, p.apply(quiet, text))
	}
	return lines
}

// chainRows is the most issues that the chain pane shows, as in the approved picture.
const chainRows = 6

func longChain(c factory.Chain) bool { return len(c.Issues) > 1 }

// shownChain is the chain of the repository of the selected issue. unchosen says
// that there are several repositories and no selected issue names one of them.
func (p *campaignPanel) shownChain() (chain *factory.Chain, unchosen bool) {
	if len(p.chains) == 1 {
		return &p.chains[0], false
	}
	// A chain that has the focus stays on its repository.
	if p.sel.pinned && p.sel.list == listChain {
		if i := p.chainOf(p.sel.marks[listChain].repo); i >= 0 && longChain(p.chains[i]) {
			return &p.chains[i], false
		}
	}
	// Else it follows the selected row of the other lists.
	for _, list := range []int{p.sel.list, listNeeds, listUnder, listNext} {
		if list == listChain {
			continue
		}
		if rows := p.issueRows(list); len(rows) > 0 {
			if i := p.chainOf(rows[p.sel.marks[list].find(rows)].repo); i >= 0 {
				return &p.chains[i], false
			}
			break
		}
	}
	return nil, slices.ContainsFunc(p.chains, longChain)
}

// chainOf is the place of the chain of a row's repository, or -1. A Needs you
// row names the scope, the other rows name the repository.
func (p *campaignPanel) chainOf(repo string) int {
	return slices.IndexFunc(p.chains, func(c factory.Chain) bool {
		return repo == strconv.FormatInt(c.Scope, 10) || strings.EqualFold(repo, c.Repository)
	})
}

// inRow words the chain for the finish line. It is empty for a chain that cannot
// be read now, or that is shorter than two.
func (p *campaignPanel) inRow() string {
	chain, _ := p.shownChain()
	if p.chainErr != nil || chain == nil || !longChain(*chain) {
		return ""
	}
	text := strconv.Itoa(len(chain.Issues)) + " in a row"
	if chain.Incomplete {
		text = "at least " + text
	}
	return " · " + text
}

// chainPane is absent when there is no chain of two or more.
func chainPane(s screen, p ink, width, room int) []string {
	panel := s.campaigns
	chain, unchosen := panel.shownChain()
	var notes []string
	var items [][]string
	if err := panel.chainErr; err != nil {
		notes = readFailed(p, "the chain", err, panel.chainRead, s.Now)
	}
	switch {
	case unchosen:
		notes = append(notes, p.apply(quiet, " "+strconv.Itoa(len(panel.chains))+" repositories: select an issue of one."))
	case chain != nil && longChain(*chain):
		count := strconv.Itoa(len(chain.Issues)) + " issues, one after another"
		if chain.Incomplete {
			count = "At least " + count
		}
		notes = append(notes, " "+count)
		if len(panel.chains) > 1 {
			notes = append(notes, p.apply(quiet, " in "+plain(chain.Repository)))
		}
		for _, issue := range chain.Issues {
			mark := p.apply(quiet, "│")
			if issue.UnderWay {
				mark = p.apply(accent, "●")
			}
			items = append(items, []string{" " + mark + " " + p.apply(link, workID(issue.Number)) + "  " + plain(issue.Title)})
		}
	case notes == nil:
		return nil
	}
	// The frame, the notes, the rows and the line that says how many more there are.
	room = min(room, len(notes)+chainRows+3)
	selected := panel.selectedItem(listChain)
	// The selected row is worth more than the notes.
	if selected >= 0 && len(notes) > room-3 {
		notes = nil
	}
	return listPane(p, "Longest chain left", notes, items, len(items), width, room, selected)
}

// campaignProgressBody is the content of the Progress pane, width cells wide.
// inRow follows the finish day, when there is one.
func campaignProgressBody(row factory.CampaignProgress, p ink, width int, inRow string) []string {
	groups, total := campaignGroups(row)
	count := strconv.Itoa(row.Done) + " done"
	if row.BacklogKnown && total > 0 {
		percent := int(100 * float64(row.Done) / float64(total))
		count = strconv.Itoa(percent) + "%  done   " + strconv.Itoa(row.Done) + " of " + strconv.Itoa(total) + " issues"
	}
	pace, style := campaignPace(row, total)
	if strings.HasPrefix(pace, "At this pace: ") {
		pace += inRow
	}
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
	return append(body, deliveredLines(row, p, width)...)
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
// The pane with the selected item has the focus, and scrolls to show it. No
// item is selected with -1. There is no pane without room for one row.
func listPane(p ink, title string, notes []string, items [][]string, total, width, room, selected int) []string {
	if room < 3 {
		return nil
	}
	fit := func(start int) (body []string, shown int) {
		body = slices.Clone(notes)
		for i := start; i < len(items); i++ {
			item, keep := items[i], 0
			if start > 0 || shown+1 < total {
				keep = 1 // the line that says how many more there are
			}
			if i == selected && shown == 0 && len(body)+len(item) == room-2 {
				keep = 0 // the selected row is worth more than the count
			}
			if len(body)+len(item)+keep > room-2 {
				break
			}
			if i == selected {
				item = markedRow(p, item, width-2)
			}
			body, shown = append(body, item...), shown+1
		}
		return body, shown
	}
	start := 0
	body, shown := fit(start)
	for selected >= start+shown && start < selected {
		start++
		body, shown = fit(start)
	}
	if shown < total && len(body) < room-2 {
		body = append(body, p.apply(quiet, "     + "+strconv.Itoa(total-shown)+" more"))
	}
	return boxPane(p, title, "", body, width, min(room, len(body)+2), selected >= 0)
}

// span words an age: "39 min".
func span(a observationAge) string {
	unit := map[string]string{"s": "s", "m": "min", "h": "h"}[a.suffix]
	return strconv.FormatInt(a.n, 10) + " " + unit
}

// readFailed is the note of a pane whose read failed. It says how old the kept rows are.
func readFailed(p ink, what string, err error, read, now time.Time) []string {
	note := " Could not read " + what
	if !read.IsZero() {
		note += " · read " + span(age(read, now)) + " ago"
	}
	return []string{p.apply(danger, note), p.apply(danger, " "+plain(err.Error()))}
}

// needsPane is there when something needs the reader, or when that cannot be known.
func needsPane(s screen, p ink, width, room int) []string {
	panel := s.campaigns
	title, total := "Needs you", len(panel.needs)
	if total > 0 {
		title += " · " + strconv.Itoa(total)
	}
	var items [][]string
	for _, r := range panel.needs {
		line := " " + p.apply(alert, "!") + " "
		if r.IssueNumber > 0 {
			line += p.apply(link, workID(r.IssueNumber)) + "  "
		}
		line += p.apply(alert, plain(r.Title))
		if detail := plain(r.Detail); detail != "" {
			line += p.apply(quiet, " · "+detail)
		}
		items = append(items, []string{line})
	}
	var notes []string
	switch {
	case panel.needsErr != nil:
		notes = readFailed(p, "what needs you", panel.needsErr, panel.needsRead, s.Now)
	case panel.needsPartial:
		notes = []string{p.apply(alert, " Some observations are unavailable.")}
	case total == 0 && panel.needsRead.IsZero():
		notes = unreadNote(p, panel.cancel != nil)
	case total == 0:
		return nil
	}
	return listPane(p, title, notes, items, total, width, room, panel.selectedItem(listNeeds))
}

// unreadNote is for a pane that has no reading. Empty would look like nothing to show.
func unreadNote(p ink, reading bool) []string {
	if reading {
		return []string{p.apply(quiet, " Reading…")}
	}
	return []string{p.apply(quiet, " Not read yet.")}
}

// underWayPane is absent when the answer names no campaign to list.
func underWayPane(s screen, p ink, two bool, width, room int) []string {
	panel := s.campaigns
	if panel.current().ID == 0 {
		return nil
	}
	title, known := "Under way", !panel.workRead.IsZero()
	var notes []string
	if known {
		title += " · " + strconv.Itoa(panel.workTotal)
	}
	if err := panel.workErr; err != nil {
		notes = readFailed(p, "the work list", err, panel.workRead, s.Now)
	} else if known && panel.workTotal == 0 {
		notes = []string{p.apply(quiet, " No work is under way.")}
	} else if !known {
		notes = unreadNote(p, panel.cancel != nil)
	}
	return listPane(p, title, notes, underWayItems(panel.work, p, two), panel.workTotal, width, room, panel.selectedItem(listUnder))
}

// nextPane is absent when the answer has no dispatch order.
func nextPane(s screen, p ink, width, room int) []string {
	next := s.campaigns.current().Next
	if next == nil {
		return nil
	}
	var notes []string
	if len(next) == 0 {
		notes = []string{p.apply(quiet, " Nothing is queued.")}
	}
	return listPane(p, "Next · "+strconv.Itoa(len(next)), notes, nextItems(next, p), len(next), width, room, s.campaigns.selectedItem(listNext))
}

// deliveredPane shows the latest deliveries and how long ago each was.
func deliveredPane(s screen, p ink, width, room int) []string {
	done := s.campaigns.current().Delivered
	if done == nil {
		return nil
	}
	// The controller also sends an empty list when it cannot know the deliveries.
	var notes []string
	switch {
	case len(done) > 0:
	case s.campaigns.current().BacklogKnown:
		notes = []string{p.apply(quiet, " Nothing is delivered yet.")}
	default:
		notes = []string{p.apply(alert, " No known delivery: the backlog is unknown.")}
	}
	var items [][]string
	for _, d := range done {
		old := ""
		if !d.At.IsZero() {
			old = span(age(d.At, s.Now))
		}
		line := p.apply(quiet, fmt.Sprintf(" %6s", old)) + "  " + p.apply(ready, "✓") + " "
		if d.Number > 0 {
			line += p.apply(link, workID(d.Number)) + "  "
		}
		items = append(items, []string{line + plain(d.Title)})
	}
	return listPane(p, "Just delivered", notes, items, len(done), width, room, -1)
}

// versionPart is a leading version in a group name, such as "v47-" or "v4.7-".
var versionPart = regexp.MustCompile(`^v[0-9]+(\.[0-9]+)*-`)

// areaNames drops the leading version of a group name, when a name is left and
// no other group has it, in full or in short.
func areaNames(areas []factory.AreaCount) []string {
	full, short := make([]string, len(areas)), make([]string, len(areas))
	for i, a := range areas {
		full[i] = plain(a.Area)
		short[i] = versionPart.ReplaceAllString(full[i], "")
	}
	names := slices.Clone(full)
	for i, name := range short {
		taken := name == ""
		for j := range areas {
			taken = taken || j != i && (name == short[j] || name == full[j])
		}
		if !taken {
			names[i] = name
		}
	}
	return names
}

// notStartedPane is one line for each area: its count and a bar against the largest area.
func notStartedPane(s screen, p ink, width, room int) []string {
	row := s.campaigns.current()
	if len(row.NotStarted) == 0 {
		return nil
	}
	total, most, names := 0, 0, 0
	areas := areaNames(row.NotStarted)
	for i, a := range row.NotStarted {
		total, most = total+a.Count, max(most, a.Count)
		names = max(names, ansi.StringWidth(areas[i]))
	}
	names = min(names, width/2)
	digits := len(strconv.Itoa(most))
	cells := max(0, width-names-digits-8) // the frame, the margins and two gaps
	var items [][]string
	for i, a := range row.NotStarted {
		filled := 0
		if cells > 0 {
			filled = max(1, int(float64(a.Count)/float64(most)*float64(cells)))
		}
		items = append(items, []string{" " + pad(clip(areas[i], names), names) + "  " + fmt.Sprintf("%*d", digits, a.Count) +
			"  " + p.apply(quiet, strings.Repeat("█", filled))})
	}
	var notes []string
	if row.BacklogStale {
		notes = []string{p.apply(alert, " From an old backlog reading.")}
	}
	return listPane(p, "Not started · "+strconv.Itoa(total), notes, items, len(items), width, room, -1)
}

// stack draws the panes one under another. Each takes its room before the next.
func stack(width, room int, panes ...func(width, room int) []string) []string {
	var lines []string
	for _, pane := range panes {
		lines = append(lines, pane(width, room-len(lines))...)
	}
	return lines
}

// keptRows is the room that the focused list needs under the panes before it, to
// show its selected row. It is 0 until a selection key asks for a list.
func keptRows(panel *campaignPanel, wide bool) int {
	if !panel.sel.used {
		return 0
	}
	keep, failed := 4, error(nil) // the frame, one row and the count of the others
	switch panel.focused() {
	case listUnder:
		failed = panel.workErr
		if wide {
			keep++ // an item has two lines
		}
	case listNext:
	case listChain:
		failed = panel.chainErr
		keep++ // the count of issues
		if len(panel.chains) > 1 {
			keep++ // the repository
		}
	default:
		return 0 // Needs you is first, so it has its room
	}
	if failed != nil {
		keep += 2
	}
	return keep
}

// campaignLists is two columns from narrowWidth, with Under way and Just
// delivered on the left. Below it, or with nothing for one side, it is one stack.
// Next, the chain and Not started are the right side.
func campaignLists(s screen, p ink, width, room int) []string {
	row := s.campaigns.current()
	wide := width >= narrowWidth
	under := func(w, r int) []string { return underWayPane(s, p, wide, w, r) }
	chain := func(w, r int) []string { return chainPane(s, p, w, r) }
	oneColumn := !wide || (row.ID == 0 && row.Delivered == nil) ||
		(row.Next == nil && len(row.NotStarted) == 0 && chain(width, room) == nil)
	next := func(w, r int) []string { return nextPane(s, p, w, r) }
	// The panes before the focused list leave room for it.
	if keep := keptRows(s.campaigns, wide); keep > 0 {
		leave := func(pane func(int, int) []string) func(int, int) []string {
			return func(w, r int) []string { return pane(w, r-keep) }
		}
		switch list := s.campaigns.focused(); {
		case list == listNext && oneColumn:
			under = leave(under)
		case list == listChain:
			next = leave(next)
			if oneColumn {
				under = leave(under)
			}
		}
	}
	done := func(w, r int) []string { return deliveredPane(s, p, w, r) }
	todo := func(w, r int) []string { return notStartedPane(s, p, w, r) }
	if oneColumn {
		return stack(width, room, under, next, chain, done, todo)
	}
	leftWidth := width*3/5 - 1
	left := stack(leftWidth, room, under, done)
	right := stack(width-leftWidth-1, room, next, chain, todo)
	var lines []string
	for i := range max(len(left), len(right)) {
		l, r := "", ""
		if i < len(left) {
			l = left[i]
		}
		if i < len(right) {
			r = right[i]
		}
		lines = append(lines, strings.TrimRight(pad(l, leftWidth)+" "+r, " "))
	}
	return lines
}

// tabLine is one tab for each campaign. When they do not fit, the current one
// stays, with the neighbours that fit and a mark for the rest.
func tabLine(p ink, rows []factory.CampaignProgress, current, width int) string {
	tabs, needs := make([][]string, len(rows)), make([]int, len(rows))
	for i, row := range rows {
		needs[i] = -1
		parts := []string{strconv.Itoa(i+1) + " " + plain(row.Team.Name)}
		if name, _ := campaignTitle(plain(row.Selector)); name != "" {
			parts = append(parts, name)
		}
		if _, total := campaignGroups(row); row.BacklogKnown && total > 0 {
			parts = append(parts, strconv.Itoa(int(100*float64(row.Done)/float64(total)))+"%")
		}
		if row.NeedsUnknown || row.NeedsYou > 0 {
			needs[i] = len(parts) // the next part is the count
		}
		switch {
		case row.NeedsUnknown && row.NeedsYou == 0:
			parts = append(parts, "! ?")
		case row.NeedsUnknown:
			parts = append(parts, "! "+strconv.Itoa(row.NeedsYou)+"+")
		case row.NeedsYou > 0:
			parts = append(parts, "! "+strconv.Itoa(row.NeedsYou))
		}
		switch {
		case row.Err != nil && row.Status == "":
			parts = append(parts, "unavailable")
		case row.Err != nil:
			parts = append(parts, "old")
		}
		tabs[i] = parts
	}
	draw := func(from, to int) (string, int) {
		var line []string
		for i := from; i < to; i++ {
			if i == current {
				line = append(line, p.apply(focus, "▶"+strings.Join(tabs[i], "  ")))
				continue
			}
			parts := make([]string, len(tabs[i]))
			for j, part := range tabs[i] {
				style := quiet
				if j == needs[i] {
					style = alert
				}
				parts[j] = p.apply(style, part)
			}
			line = append(line, " "+strings.Join(parts, "  "))
		}
		text := strings.Join(line, "   ")
		if from > 0 {
			text = p.apply(quiet, "‹ ") + text
		}
		if to < len(tabs) {
			text += p.apply(quiet, " ›")
		}
		return text, ansi.StringWidth(text)
	}
	from, to := current, current+1
	for grown := true; grown; {
		grown = false
		if to < len(tabs) {
			if _, w := draw(from, to+1); w <= width {
				to, grown = to+1, true
			}
		}
		if from > 0 {
			if _, w := draw(from-1, to); w <= width {
				from, grown = from-1, true
			}
		}
	}
	text, _ := draw(from, to)
	return clip(text, width)
}

// pageFooter drops hints from the right when there is no room, and keeps Esc.
// A notice takes the place of the hints. In follow mode there are no panes.
func pageFooter(panel *campaignPanel, follow bool, width int) string {
	const back = "  Esc back"
	if panel.note != "" {
		if room := width - len(back); room > 0 {
			return clip(panel.note, room) + back
		}
		return "Esc back"
	}
	var hints []string
	lists := 0
	for list := range listCount {
		if len(panel.issueRows(list)) > 0 {
			lists++
		}
	}
	if lists > 0 {
		hints = append(hints, "↑/↓ select")
	}
	if lists > 1 {
		hints = append(hints, "Tab pane")
	}
	if lists > 0 && !follow {
		hints = append(hints, "Enter open")
	}
	if len(panel.rows) > 1 {
		hints = append(hints, "←/→ campaign")
	}
	if lists > 0 {
		hints = append(hints, "i issue")
		if !follow {
			hints = append(hints, "L agent")
		}
	}
	hints = append(hints, "r reload", "? help")
	for {
		text := strings.Join(append(hints[:len(hints):len(hints)], "Esc back"), "  ")
		if len(hints) == 0 || ansi.StringWidth(text) <= width {
			return text
		}
		hints = hints[:len(hints)-1]
	}
}

// campaignFreshness is the state and the age of the reading, long then short.
func campaignFreshness(s screen) (long, short string, style lipgloss.Style) {
	state, style := "● Live", ready
	row, at := s.campaigns.current(), s.campaigns.lastGood
	if row.Err != nil && !s.campaigns.readAt[row.Team.ID].IsZero() {
		at = s.campaigns.readAt[row.Team.ID]
	}
	if row.Status == "" {
		return "Not read", "Not read", alert // there is no reading to give an age
	}
	switch {
	case strings.HasPrefix(s.Status, "Frozen"):
		state, style = "Frozen", alert
	case s.campaigns.err != nil || row.Err != nil:
		state, style = "Cached", alert
	}
	read := span(age(at, s.Now))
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
	row := panel.current()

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

	lines := []string{top}
	if len(panel.rows) > 1 {
		lines = append(lines, tabLine(p, panel.rows, min(panel.offset, len(panel.rows)-1), w))
	}
	unread := row.Status == ""
	if !unread {
		lines = append(lines, second)
	}
	switch failure := cmp.Or(panel.err, row.Err); {
	case unread:
		lines = append(lines, p.apply(danger, clip("Unavailable · "+plain(teamLabel(row.Team)), w)), clip(plain(row.Err.Error()), w))
	case failure != nil:
		lines = append(lines, p.apply(danger, clip("Refresh failed: "+plain(failure.Error()), w)))
	}
	// A pane without room for one row is left out.
	keep := keptRows(panel, w >= narrowWidth)
	if room := h - len(lines) - 1 - keep; room >= 3 && !unread {
		lines = append(lines, needsPane(s, p, w, room)...)
	}
	if room := h - len(lines) - 1 - keep; room >= 3 && !unread {
		var body []string
		for _, line := range campaignProgressBody(row, p, max(1, w-4), panel.inRow()) {
			body = append(body, " "+line)
		}
		lines = append(lines, boxPane(p, "Progress", "", body, w, min(room, len(body)+2), false)...)
	}
	if !unread {
		lines = append(lines, campaignLists(s, p, w, h-len(lines)-1)...)
	}
	for len(lines) < h-1 {
		lines = append(lines, "")
	}
	lines = append(lines[:max(0, h-1)], commandBar(p, pageFooter(panel, s.Follow, w), w))
	return strings.Join(lines, "\n")
}
