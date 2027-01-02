package tui

import (
	"fmt"
	"os"
	"strconv"
	"strings"
	"time"

	"charm.land/lipgloss/v2"
	"github.com/charmbracelet/x/ansi"

	"synth.local/client/internal/factory"
)

// Paint only trusted, single-line text. NO_COLOR keeps even emphasis escapes
// out of the frame: selection, focus and attention all have textual cues.
type ink bool

func (p ink) apply(style lipgloss.Style, text string) string {
	if !p || text == "" {
		return text
	}
	return style.Render(text)
}

func (p ink) selection(text string, width int) string {
	text = clip(text, width)
	if !p {
		return text
	}
	return p.apply(focus, pad(text, width))
}

func clip(text string, width int) string {
	if width <= 0 {
		return ""
	}
	return ansi.Truncate(text, width, "…")
}

func pad(text string, width int) string {
	return text + strings.Repeat(" ", max(0, width-ansi.StringWidth(text)))
}

func plain(text string) string { return strings.TrimSpace(factory.Plain(text)) }

func workID(id int64) string { return "#" + strconv.FormatInt(id, 10) }

// section is the second heading level: a part of a screen.
func section(p ink, label string, width int) string {
	return panelHeading(p, sectionStyle, label, width)
}

// screenTitle is the first heading level: the name of a whole screen, ruled to its width.
func screenTitle(p ink, label string, width int) string {
	return panelHeading(p, titleStyle, label, width)
}

func panelHeading(p ink, style lipgloss.Style, label string, width int) string {
	return ruledLabel(p, p.apply(style, clip(label, width)), width)
}

func ruledLabel(p ink, label string, width int) string {
	rule := width - ansi.StringWidth(label) - 2
	if rule < 2 {
		return label
	}
	return label + "  " + frameRule(p, "─", rule)
}

func frameRule(p ink, glyph string, width int) string {
	return p.apply(rail, strings.Repeat(glyph, width))
}

func panelTitle(p ink, title, scope string, width int) string {
	return clip(p.apply(accent, title)+p.apply(quiet, " · "+scope), width)
}

func frameRails(height, available int) bool {
	return height >= 18 && available >= 14
}

// The header and feed reserve their rows before allocating the panes. A new
// feed entry never moves the row the operator is reading out of view.
type frame struct {
	header     []string
	body, feed int
	rails      bool
}

func compose(s screen, p ink) frame {
	w, h := s.Width, s.Height
	status := plain(s.Status)
	if status == "" && s.Loading {
		status = "Reading…"
	}
	statusInk := quiet
	switch {
	case strings.HasPrefix(status, "Disconnected"), strings.HasPrefix(status, "Board disconnected"), strings.HasPrefix(status, "Frozen · Disconnected"):
		statusInk = danger
	case strings.HasPrefix(status, "Frozen"), strings.HasPrefix(status, "Cached"):
		statusInk = alert
	case strings.HasPrefix(status, "Live"):
		statusInk = ready
	}
	var f frame
	const brand = "SYNTH CITY"
	stacked := w < 52 && h >= 5
	titleWidth := w
	if !stacked && status != "" {
		titleWidth = max(len(brand), w-min(ansi.StringWidth(status)+2, w/2))
	}
	title := p.apply(accent, clip(brand, w))
	if room := titleWidth - len(brand) - 3; s.Host != "" && room > 0 {
		title += p.apply(quiet, " · "+clip(s.Host, room))
		if left := room - ansi.StringWidth(clip(s.Host, room)) - 3; s.Account != "" && left > 0 {
			title += p.apply(quiet, " · "+clip(s.Account, left))
		}
	}
	if stacked {
		f.header = append(f.header, title)
		if status != "" {
			f.header = append(f.header, p.apply(statusInk, clip(status, w)))
		}
	} else if status != "" {
		status = clip(status, w-ansi.StringWidth(title)-2)
		f.header = append(f.header, pad(title, w-ansi.StringWidth(status))+p.apply(statusInk, status))
	} else {
		f.header = append(f.header, title)
	}
	if warning := s.Versions.Warning(); warning != "" {
		lines := wrapText(p, "", warning, w, danger)
		f.header = append(f.header, lines[:min(len(lines), max(0, h-len(f.header)-2))]...)
	}
	if s.SignInNeeded && !s.Help && h-len(f.header) >= 4 {
		f.header = append(f.header, p.apply(alert, clip(signInNeededText, w)))
	}
	if s.TeamLabel != "" && !s.Help && h-len(f.header) >= 3 {
		f.header = append(f.header, p.apply(heading, clip("Team: "+plain(s.TeamLabel), w)))
		if s.BoardScope != "" && h-len(f.header) >= 3 {
			f.header = append(f.header, p.apply(accent, clip(plain(s.BoardScope), w)))
		}
	}
	if !s.Help && !s.Follow && s.Counts != nil && h >= 7 && h-len(f.header) >= 3 {
		parts := []string{p.apply(heading, strconv.Itoa(s.Total)+" total")}
		for _, key := range factory.BoardCategories() {
			if n, ok := s.Counts[key]; ok {
				part := strconv.Itoa(n) + " " + categoryLabel(key)
				style := categoryStyle(key)
				if n == 0 {
					style = quiet
				}
				part = p.apply(style, part)
				parts = append(parts, part)
			}
		}
		var line string
		for _, part := range parts {
			if line != "" && ansi.StringWidth(line)+2+ansi.StringWidth(part) > w {
				f.header = append(f.header, line)
				line = ""
				if len(f.header) >= min(4, h-5) {
					break
				}
			}
			if line != "" {
				line += "  "
			}
			line += part
		}
		if line != "" {
			f.header = append(f.header, line)
		}
	}
	if !s.Help && s.Note != "" && h-len(f.header) >= 4 {
		f.header = append(f.header, p.apply(alert, clip(plain(s.Note), w)))
	}
	remaining := h - len(f.header) - 1 // key strip
	// Reserve both frame rules together; the list takes priority on short terminals.
	f.rails = frameRails(h, remaining)
	if f.rails {
		f.header = append(f.header, frameRule(p, "━", w))
		remaining -= 2
	}
	// The panes need the room: the changes strip waits for a terminal of 30 rows.
	if remaining >= 8 && !s.Help && !s.FeedHidden && (h >= 30 || len(s.Panes.visible()) == 0) {
		f.feed = min(5, max(2, remaining/4))
	}
	f.body = max(0, remaining-f.feed)
	return f
}

func render(s screen) string {
	if s.Width < 1 || s.Height < 1 {
		return ""
	}
	_, noColor := os.LookupEnv("NO_COLOR")
	p := ink(!noColor)
	if s.QuitAsk {
		return renderQuit(s.Width, s.Height, p)
	}
	if s.signIn != nil {
		return renderSignIn(s, p)
	}
	if s.supervisor != nil {
		return renderSupervisor(s, p)
	}
	if s.agents != nil {
		return renderAgents(s, p)
	}
	if s.issue != nil {
		return renderIssue(s, p)
	}
	if s.campaignList != nil {
		return renderCampaignList(s, p)
	}
	if s.teams != nil {
		return renderTeams(s, p)
	}
	if s.picker != nil {
		return renderPicker(s, p)
	}
	if s.overview != nil {
		return renderOverview(s, p)
	}
	if s.campaigns != nil && !s.Help {
		return renderCampaigns(s, p)
	}
	if s.inbox != nil {
		return renderInbox(s, p)
	}
	if s.search != nil {
		return renderSearch(s, p)
	}
	f := compose(s, p)
	lines := f.header
	var body []string
	switch {
	case s.Help:
		body = helpWindow(helpRows(s, p), s.HelpScroll, f.body, p, s.Width)
	case s.Follow || s.Inspect:
		body, _ = detailRows(s, p, s.Width, f.body)
	case len(s.Panes.visible()) > 0:
		body = paneRows(s, p, s.Width, f.body)
	default:
		body = listRows(s, p, s.Width, f.body)
	}
	lines = append(lines, body[:min(len(body), f.body)]...)
	footerStart := s.Height - 1
	if f.rails {
		footerStart--
	}
	for len(lines) < footerStart-f.feed {
		lines = append(lines, "")
	}
	if f.feed > 0 {
		lines = append(lines, panelHeading(p, changes.Bold(true), "Observed changes   v hide", s.Width))
		if len(s.Events) == 0 {
			lines = append(lines, p.apply(quiet, "No changes observed yet."))
		} else {
			for i, event := range s.Events[:min(len(s.Events), f.feed-1)] {
				text := clip(plain(event), s.Width-2)
				if i == 0 {
					lines = append(lines, p.apply(changes, "› ")+text)
				} else {
					lines = append(lines, "  "+p.apply(quiet, text))
				}
			}
		}
	}
	for len(lines) < footerStart {
		lines = append(lines, "")
	}
	if f.rails {
		lines = append(lines, frameRule(p, "─", s.Width))
	}
	if len(lines) < s.Height {
		lines = append(lines, keyStrip(s, p))
	}
	for i, line := range lines {
		lines[i] = strings.TrimRight(clip(line, s.Width), " ")
	}
	return strings.Join(lines, "\n")
}

func listRows(s screen, p ink, width, height int) []string {
	if height < 1 {
		return nil
	}
	label := "All work"
	if c := plain(s.Category); c != "" && c != "all" {
		label = "Work · " + categoryLabel(c)
	}
	order := s.Sort
	if order == "" {
		order = "updated"
	}
	label += " · " + order + " (s)"
	if s.HasPrev {
		label += "   [ prev"
	}
	if s.HasNext {
		label += "   ] next"
	}
	if len(s.Items) == 0 {
		message := "No work matches this view."
		if s.Counts == nil {
			message = "No work snapshot yet."
			if s.Loading {
				message = "Reading work…"
			}
		}
		if s.SortUnsupported {
			message = "Update controller for sorting; press s for updated order."
		}
		if height == 1 {
			return []string{p.apply(quiet, message)}
		}
		return []string{section(p, label, width), p.apply(quiet, message)}
	}
	selected := 0
	for i := range s.Items {
		if s.Items[i].ID == s.Selected {
			selected = i
			break
		}
	}
	n := height
	if height >= 2 {
		n--
	}
	if height >= 5 && width >= 28 {
		n--
	}
	start := min(max(0, selected-n/2), max(0, len(s.Items)-n))
	stop := min(start+n, len(s.Items))
	if len(s.Items) > n {
		label += "   " + strconv.Itoa(start+1) + "–" + strconv.Itoa(stop) + "/" + strconv.Itoa(len(s.Items))
	}
	var rows []string
	if height >= 2 {
		rows = append(rows, section(p, label, width))
	}
	headers := height >= 5 && width >= 28
	idWidth, issueWidth := len("WORK"), len("GITHUB")
	for _, work := range s.Items[start:stop] {
		idWidth = max(idWidth, len(workID(work.ID)))
		if work.IssueNumber > 0 {
			// The compact form, with no header row, writes GH before the number.
			prefix := 0
			if !headers && width >= 28 {
				prefix = len("GH")
			}
			issueWidth = max(issueWidth, prefix+len(workID(work.IssueNumber)))
		}
	}
	// Don't let a long integer squeeze the title out of a small terminal.
	idWidth = min(idWidth, max(3, width/4))
	issueWidth = min(issueWidth, max(6, width/4))
	row := func(mark, id, issue, category, priority, title string, colored bool) string {
		line := mark + pad(clip(id, idWidth), idWidth) + "  "
		if s.Sort == "priority" {
			line += pad(priority, 5) + " "
		}
		if s.Sort == "status" && width < 40 {
			line += category + "  "
		}
		if colored && issue != "—" {
			issue = p.apply(link, issue)
		}
		if width >= 28 {
			line += pad(clip(issue, issueWidth), issueWidth) + "  "
		} else if issue != "—" {
			line += "GH" + issue + "  "
		}
		if width >= 40 {
			cell := pad(clip(category, 9), 9)
			if colored {
				cell = p.apply(categoryStyle(category), cell)
			}
			line += cell + "  "
		}
		return line + clip(title, width-ansi.StringWidth(line))
	}
	if headers {
		rows = append(rows, p.apply(quiet, row("  ", "WORK", "GITHUB", "STATE", "PRIO", "TITLE", false)))
	}
	for _, work := range s.Items[start:stop] {
		selected := work.ID == s.Selected
		mark := "  "
		if selected {
			if s.Inspect {
				mark = "· "
			} else {
				mark = "> "
			}
		}
		issue := "—"
		if work.IssueNumber > 0 {
			issue = workID(work.IssueNumber)
			if !headers && width >= 28 {
				issue = "GH" + issue
			}
		}
		priority := "—"
		if s.Sort == "priority" && work.Priority != 0 {
			priority = strconv.Itoa(work.Priority)
		}
		text := row(mark, workID(work.ID), issue, categoryLabel(plain(work.Category)), priority, plain(work.Title), !selected)
		if selected && !s.Inspect {
			text = p.selection(text, width)
		}
		rows = append(rows, text)
	}
	return rows
}

// detailRows is the follow-mode details screen: a title row, then the facts.
func detailRows(s screen, p ink, width, height int) ([]string, int) {
	if height < 1 || width < 1 {
		return nil, 0
	}
	label := "Details"
	if s.Follow {
		label = "Following"
	}
	if s.Selected != 0 {
		label += " " + workID(s.Selected)
	}
	rows := []string{p.selection(label+" · focused", width)}
	if height == 1 {
		return rows, 0
	}
	facts, limit := detailFacts(s, p, width, height-1)
	return append(rows, facts...), limit
}

// detailWindow is the Details pane's content in w by h cells, and how far it can scroll.
// When the facts do not fit, the last row is a marker, so a hidden row never goes
// without a sign: ▼ more below, ▲ more above, or both.
func detailWindow(s screen, p ink, w, h int) ([]string, int) {
	rows, limit := detailFacts(s, p, w, h)
	if limit == 0 || h < 2 {
		return rows, limit
	}
	rows, limit = detailFacts(s, p, w, h-1) // one row goes to the marker
	return append(rows, p.apply(quiet, clip(moreMarker(s.DetailScroll, limit), w))), limit
}

// moreMarker is the sign on the last row of a pane whose text does not fit: ▼ more
// below, ▲ more above, or both. offset is how far the text is scrolled, and limit how far it can go.
func moreMarker(offset, limit int) string {
	offset = min(max(offset, 0), limit)
	switch {
	case offset > 0 && offset < limit:
		return "▲▼ more above and below"
	case offset > 0:
		return "▲ more above"
	}
	return "▼ more below"
}

// detailFacts is the body of the details: the item's facts, or why there are none.
// It is the Details pane's content, and follow mode's under its title.
func detailFacts(s screen, p ink, width, height int) ([]string, int) {
	if height < 1 || width < 1 {
		return nil, 0
	}
	if s.DetailNote != "" { // a pinned item that has not been read: say so, and show no empty facts
		style := quiet
		if s.DetailFail {
			style = stateStyle(meaningFailed)
		}
		return field(p, "", s.DetailNote, style, width), 0
	}
	work := s.Detail
	if work == nil || work.ID != s.Selected {
		work = nil
		for i := range s.Items {
			if s.Items[i].ID == s.Selected {
				work = &s.Items[i]
				break
			}
		}
	}
	if work == nil {
		message := "Select work to see its details."
		if s.Selected != 0 {
			message = "No detail snapshot yet."
			if s.Loading {
				message = "Reading details…"
			}
		}
		return []string{p.apply(quiet, message)}, 0
	}
	var facts []string
	add := func(key, value string, style lipgloss.Style) {
		facts = append(facts, field(p, key, value, style, width)...)
	}
	if s.DetailErr != "" {
		add("", s.DetailErr, stateStyle(meaningFailed))
	}
	add("", work.Title, heading)
	if ref := work.GitHubRef(); ref != "" {
		add("GitHub", ref, link)
	}
	if work.PR > 0 {
		// The address is clipped, not wrapped. y and P use the full address.
		valueWidth := width - labelWidth
		if width < 30 || width < labelWidth+8 {
			valueWidth = width - len("PR ")
		}
		add("PR", clip(fmt.Sprintf("#%d %s", work.PR, pullURL(*work)), max(1, valueWidth)), link)
	}
	add("State", categoryLabel(work.Category), categoryStyle(work.Category))
	if work.RawCategory != "" {
		add("Category", work.RawCategory, quiet) // what a newer controller sent
	}
	if work.Priority != 0 {
		add("Priority", strconv.Itoa(work.Priority), heading)
	}
	text := lipgloss.NewStyle()
	waitInk := text
	if work.Category == "attention" {
		waitInk = alert
	}
	add("Waiting", work.Waiting, waitInk)
	add("Actor", work.Actor, text)
	add("Owner", work.Owner, text)
	add("Status", work.Status, text)
	add("Team", work.Team, text)
	add("Repo", work.Repository, text)
	add("Session", work.Session, text)
	add("", observedLabel(s.DetailAt, s.Now), quiet)
	limit := max(0, len(facts)-height)
	offset := min(max(s.DetailScroll, 0), limit)
	return facts[offset:min(offset+height, len(facts))], limit
}

// observedLabel says how old the last observation of an item is. A missing
// observation is unknown, never "just now".
func observedLabel(at, now time.Time) string {
	if at.IsZero() {
		return "observed unknown"
	}
	d := max(time.Duration(0), now.Sub(at))
	switch {
	case d >= 24*time.Hour:
		return fmt.Sprintf("observed %d d ago", d/(24*time.Hour))
	case d >= time.Hour:
		return fmt.Sprintf("observed %d h ago", d/time.Hour)
	case d >= time.Minute:
		return fmt.Sprintf("observed %d min ago", d/time.Minute)
	}
	return "observed just now"
}

// maxDetailScroll uses the same wrapping and chrome budgets as the display so
// moving back up always takes effect immediately, even after reaching the end.
func maxDetailScroll(s screen) int {
	if s.Width < 1 || s.Height < 1 {
		return 0
	}
	f := compose(s, false)
	_, limit := detailRows(s, false, s.Width, f.body)
	return limit
}

// Keep the shortcuts on one continuous surface, even where individual keys are bold.
// Monochrome retains the group spacing and doesn't emit padding or style escapes.
// categoryLabel is how the board names a category. Deferred is "Deferred", as the
// issue asks. The other categories keep the wire name the board has always shown.
func categoryLabel(category string) string {
	if category == "deferred" {
		return "Deferred"
	}
	return category
}

func commandBar(p ink, hints string, width int) string {
	hints = clip(hints, width)
	if !p {
		return hints
	}
	var b strings.Builder
	first := true
	for hint := range strings.SplitSeq(hints, "  ") {
		if !first {
			b.WriteString(p.apply(command, "  "))
		}
		first = false
		key, rest, ok := strings.Cut(hint, " ")
		b.WriteString(p.apply(keyStyle.Background(barBackground), key))
		if ok {
			b.WriteString(p.apply(command, " ") + p.apply(descStyle.Background(barBackground), rest))
		}
	}
	b.WriteString(p.apply(command, strings.Repeat(" ", max(0, width-ansi.StringWidth(hints)))))
	return b.String()
}

func keyStrip(s screen, p ink) string {
	end := "q quit?" // it asks first; the help says so, and a longer text would push other keys off the strip
	showHelp := !s.Help && s.Width >= len("? help  ")+len(end)
	endWidth := len(end)
	if showHelp {
		endWidth += len("? help  ")
	}
	var hints []string
	// issueKeys: the Issue pane has focus and shows an issue, so it takes the reading keys.
	issueKeys := s.Panes.focus == int(paneIssue) && s.Panes.open[paneIssue] && s.IssuePane != nil && !s.IssuePane.noRef && !s.IssuePane.unread
	// prKeys: the PR pane has focus and has a pull request, so it takes o and r. prFiles: it also has files to scroll.
	prKeys := s.Panes.focus == int(panePR) && s.Panes.open[panePR] && s.PRPane != nil && !s.PRPane.noPR && !s.PRPane.unread
	prFiles := prKeys && s.PRPane.ready()
	// The Agent pane has focus. It takes r (and scrolling) when it has found its agent, or has an error to retry.
	ag := s.AgentPane
	agentFocus := s.Panes.focus == int(paneAgent) && s.Panes.open[paneAgent] && ag != nil
	agentKeys := agentFocus && !ag.noOwner && !ag.unread
	agentTakesR := agentKeys // r looks for the agent again, and reads its output
	issueHint := "i issue"
	if s.Panes.open[paneIssue] {
		issueHint = "i hide issue"
	}
	prHint, agentHint := "D PR", "L agent"
	if s.Panes.open[panePR] {
		prHint = "D hide PR"
	}
	if s.Panes.open[paneAgent] {
		agentHint = "L hide agent"
	}
	hasPR := s.Detail != nil && s.Detail.PR > 0
	feedHint := "v hide changes"
	if s.FeedHidden {
		feedHint = "v show changes"
	}
	switch {
	case s.Help:
		hints = []string{"? close", "Esc back"}
		if _, limit := helpLayout(len(helpRows(s, false)), compose(s, false).body); limit > 0 { // the help is cut off: it scrolls
			hints = []string{"↑/↓ scroll", "PgUp/PgDn page", "? close", "Esc back"}
		}
	case s.Follow:
		hints = []string{"i issue", "m agents", feedHint, "p campaigns", "o browser", "y copy URL"}
		if hasPR {
			hints = append(hints, "P open PR")
		}
		hints = append(hints, "j/k scroll")
	case s.Inspect:
		hints = []string{"d hide", "i issue", "m agents", feedHint, "p campaigns", "Esc back", "j/k scroll", "o browser", "y copy URL"}
		if hasPR {
			hints = append(hints, "P open PR")
		}
		hints = append(hints, "a attention")
	case s.Panes.focus != focusList && s.Panes.open[s.Panes.focus]:
		// A pane has focus: its keys first, then the keys that always work.
		hints = []string{"↑/↓ scroll", "PgUp/PgDn page", "Tab next", "Shift+↑/↓ item"}
		if issueKeys {
			c := "c comments"
			if v := s.IssuePane; v != nil && v.showComments {
				c = "c description"
			}
			hints = []string{"↑/↓ scroll", "PgUp/PgDn page", c, "r reload", "Tab next", "Shift+↑/↓ item"}
		} else if prKeys {
			hints = []string{"Tab next", "Shift+↑/↓ item"}
			if prFiles {
				hints = []string{"↑/↓ scroll", "PgUp/PgDn page"}
				if s.PRPane.file < len(s.PRPane.files.Files)-1 {
					hints = append(hints, ". next file")
				}
				if s.PRPane.file > 0 {
					hints = append(hints, ", previous file")
				}
				hints = append(hints, "Tab next", "Shift+↑/↓ item")
			}
			if s.PRPane.cancel == nil { // r does nothing while a read is running
				hints = append(hints, "r reload")
			}
			hints = append(hints, "o open files")
		} else if agentFocus {
			hints = nil
			if agentKeys && ag.found && ag.has && ag.err == nil {
				hints = []string{"↑/↓ scroll", "PgUp/PgDn page"}
			}
			hints = append(hints, "Tab next", "Shift+↑/↓ item")
			if agentKeys && ag.cancelFind == nil && ag.cancelTail == nil {
				hints = append(hints, "r refresh") // r looks for the agent again, then reads its output
			}
			hints = append(hints, "m choose agent")
		} else if s.Panes.focus == int(paneIssue) || s.Panes.focus == int(panePR) { // nothing to read: the pane takes no reading keys
			hints = []string{"Tab next", "Shift+↑/↓ item"}
		}
		if s.Height >= 20 {
			if s.Panes.full {
				hints = append(hints, "f back")
			} else {
				hints = append(hints, "f full screen")
			}
		}
		if s.Panes.open[paneDetails] {
			hints = append(hints, "d hide details")
		}
		hints = append(hints, issueHint, "Esc back")
	default:
		details := "Enter details"
		if s.Panes.open[paneDetails] {
			details = "d hide details"
		}
		hints = []string{details, "n needs you", issueHint, prHint, agentHint, "/ find", "m agents", "S Supervisor", feedHint}
		if s.BoardScope != "" {
			hints = append([]string{"w scope"}, hints...)
		}
		if len(s.Panes.visible()) > 0 {
			hints = append([]string{"Tab pane"}, hints...)
			if s.Panes.full && s.Height >= 20 { // under 20 rows f does nothing
				hints = append([]string{"f back"}, hints...)
			}
		}
		hints = append(hints, "p campaigns", "o browser", "y copy URL", "t team", "T teams", "C campaigns", "j/k move", "a attention", "c category")
		if s.HasPrev || s.HasNext {
			hints = append(hints, "[ ] pages")
		}
	}
	if !s.Help {
		freeze := "Space freeze"
		if s.Frozen {
			freeze = "Space resume"
		}
		if !issueKeys && !prKeys && !agentTakesR { // the Issue, PR and Agent panes take r for their own reload
			hints = append(hints, "r refresh")
		}
		if s.Panes.focus == focusList || !s.Panes.open[s.Panes.focus] { // a focused pane drops Space
			hints = append(hints, freeze)
		}
	}
	var strip strings.Builder
	used := endWidth
	for _, hint := range hints {
		if used+len(hint)+2 > s.Width {
			continue
		}
		strip.WriteString(hint)
		strip.WriteString("  ")
		used += len(hint) + 2
	}
	if showHelp {
		strip.WriteString("? help  ")
	}
	strip.WriteString(end)
	return commandBar(p, strip.String(), s.Width)
}

// helpLayout says how many help rows show in h rows, and how far the help can scroll. When the help
// is longer than the body, the last row is a marker, so a cut-off help always says so.
func helpLayout(total, h int) (text, limit int) {
	if total <= h || h < 2 {
		return min(total, h), 0
	}
	return h - 1, total - (h - 1)
}

// helpWindow is the part of the help that shows, with a marker on the last row when it is cut off.
func helpWindow(rows []string, offset, h int, p ink, w int) []string {
	text, limit := helpLayout(len(rows), h)
	if limit == 0 {
		return rows[:text]
	}
	offset = min(max(offset, 0), limit)
	return append(append([]string{}, rows[offset:offset+text]...), p.apply(quiet, clip(moreMarker(offset, limit), w)))
}

func helpRows(s screen, p ink) []string {
	var rows []string
	if v := s.Versions; v.TUI != "" {
		rows = wrapText(p, "", fmt.Sprintf("TUI %s · Controller %s · Controller support: %s", v.TUI, v.Controller, v.Supported()), s.Width, heading)
	}
	rows = append(rows, section(p, "Keyboard", s.Width))
	bind := func(keys, action string) { rows = append(rows, p.apply(keyStyle, pad(keys, 12))+action) }
	bind("i", "Read GitHub issue · c for comments")
	bind("m", "Choose a live agent terminal to attach")
	bind("H", "Open the Overview: counts and active campaigns (read-only)")
	bind("p", "View campaign progress · ↑/↓ Tab select · ←/→ campaign")
	bind("p, Tab", "Needs you · Under way · Next · Longest chain")
	bind("p, then", "Enter details · i issue · D PR · L agent · o browser")
	bind("v", "Hide / show observed changes")
	bind("o", "Open GitHub issue in browser")
	bind("y", "Copy GitHub issue URL to clipboard")
	bind("P", "Open the pull request in browser")
	if !s.Follow {
		bind("F", "Open Factories to add, switch or remove")
		bind("n", "Open Needs you for the current team filter")
		bind("S", "Open the team's Supervisor")
		bind("S, P", "Review setup proposal · PgDn pages · A approve on final page · D decline")
		bind("I", "Sign in with GitHub")
		bind("O", "Sign out")
		bind("s", "Sort board: updated → status → priority")
		bind("/", "Search workboard by GitHub issue number")
		bind("↑/↓  j/k", "Select work · scroll in detail")
		bind("Enter", "Open details for the selected item")
		bind("d", "Show / hide the Details pane")
		bind("Esc", "Back to previous view")
		bind("a", "Jump to latest attention")
		bind("t", "Filter board by team")
		bind("w", "Switch this team between its campaign and all time")
		bind("T", "Browse teams, members and campaigns (read-only)")
		bind("C", "List campaigns, live then finished (read-only)")
		bind("c", "Cycle board category")
		bind("[ / ]", "Previous / next page")
	} else {
		bind("↑/↓  j/k", "Scroll detail")
	}
	if !s.Follow {
		rows = append(rows, section(p, "Panes", s.Width))
		bind("d  Enter", "Show / hide the Details pane")
		bind("i", "Show / hide the Issue pane")
		bind("D", "Show / hide the PR pane")
		bind("L", "Show / hide the Agent pane")
		bind("Tab", "Move focus: list, then the open panes")
		bind("Shift+Tab", "Move focus the other way")
		bind("Shift+↑/↓", "Select another item from any pane")
		bind("f", "Fill the screen with the focused pane; f or Esc returns")
		bind("Esc", "Close the focused pane; with none focused, the first open one")
		bind("Details", "↑/↓ j/k PgUp/PgDn Home/End g/G scroll")
		bind("Issue", "c comments · [ ] pages · r reload · scroll keys, Space")
		bind("PR", ". next file · , previous file · o open files · r reload · scroll")
		bind("Agent", "r look for the agent again and read it · m choose agent · scroll")
		bind("List keys", "/ c s t w [ ] and Space act on the board only when the list has focus")
	}
	bind("r", "Refresh now")
	bind("Space", "Freeze / resume polling")
	bind("?", "Show / hide help")
	bind("q / Ctrl-C", "Quit: q asks first, Ctrl-C quits at once")
	return rows
}
