package tui

import (
	"math"
	"strconv"
	"strings"
	"time"

	"charm.land/lipgloss/v2"
	"github.com/charmbracelet/x/ansi"

	"synth.local/client/internal/factory"
)

// Different fills keep the same legend legible with NO_COLOR.
var campaignFills = [...]string{"█", "▓", "░", "!"}

func campaignBar(row factory.CampaignProgress, p ink, width int) string {
	counts := [...]int{row.Done, row.UnderWay, row.ToDo, row.Attention}
	styles := [...]lipgloss.Style{ready, accent, heading, alert}
	var total float64
	for _, n := range counts {
		total += float64(n)
	}
	if total == 0 {
		return ""
	}
	label := "known only"
	if row.BacklogKnown {
		percent := int(math.Round(100 * float64(row.Done) / total))
		if row.UnderWay != 0 || row.ToDo != 0 || row.Attention != 0 {
			percent = min(percent, 99)
		}
		label = strconv.Itoa(percent) + "% done"
	}
	cells := min(48, width-len(label)-2)
	if cells < 4 {
		return ""
	}
	var bar strings.Builder
	var sum float64
	from := 0
	for i, n := range counts {
		sum += float64(n)
		to := int(math.Round(float64(cells) * (sum / total)))
		bar.WriteString(p.apply(styles[i], strings.Repeat(campaignFills[i], to-from)))
		from = to
	}
	return bar.String() + "  " + p.apply(quiet, label)
}

func campaignTiming(row factory.CampaignProgress) string {
	if row.StartedAt.IsZero() {
		if row.Status == "observed" {
			return "No recorded start"
		}
		return "Start time unavailable"
	}
	start := "Started " + row.StartedAt.UTC().Format("2006-01-02 15:04 UTC")
	if row.AsOf.IsZero() || row.AsOf.Before(row.StartedAt) {
		return start + " · elapsed unavailable"
	}
	hours := row.AsOf.Sub(row.StartedAt).Hours()
	return start + " · " + strconv.FormatFloat(hours, 'f', 1, 64) + " h elapsed"
}

// Estimate the end of the remaining work, not the administrative campaign close.
// Use the controller's snapshot clock so a disconnected view doesn't drift.
func campaignETA(row factory.CampaignProgress) string {
	const label = "Est. finish: "
	switch {
	case !row.BacklogKnown:
		return label + "backlog unknown"
	case row.BacklogStale:
		return label + "waiting for a fresh backlog"
	case row.UnderWay == 0 && row.ToDo == 0 && row.Attention == 0:
		if row.Done == 0 {
			return label + "no scoped items"
		}
		return label + "no work remaining"
	case row.Done == 0:
		return label + "waiting for a first completion"
	case row.StartedAt.IsZero() || !row.AsOf.After(row.StartedAt):
		return label + "campaign timing unavailable"
	}
	remaining := float64(row.UnderWay) + float64(row.ToDo) + float64(row.Attention)
	ns := float64(row.AsOf.Sub(row.StartedAt)) * remaining / float64(row.Done)
	if ns >= float64(math.MaxInt64) {
		return label + "outside forecast range"
	}
	left := time.Duration(ns)
	return label + row.AsOf.Add(left).Local().Format("2006-01-02 15:04 MST") +
		" · ~" + strconv.FormatFloat(left.Hours(), 'f', 1, 64) + " h left at average pace"
}

// Keep a number with its label when wrapping. In particular, never truncate a
// wide line of counts to fit a narrow terminal: that would drop the remainder.
func campaignLines(row factory.CampaignProgress, p ink, w int) []string {
	team := plain(teamLabel(row.Team))
	if row.Err != nil {
		return []string{p.apply(danger, clip("Unavailable · "+team, w)), clip(plain(row.Err.Error()), w)}
	}

	status := plain(row.Status)
	style := accent
	switch status {
	case "finishing":
		style = review
	case "observed":
		style = quiet
	}
	title := p.apply(style, status) + "  "
	name := plain(row.Name)
	lines := make([]string, 0, 5)
	if name != "" && name != plain(row.Team.Name) {
		if ansi.StringWidth(title)+ansi.StringWidth(name)+3+ansi.StringWidth(team) <= w {
			title += p.apply(heading, name) + p.apply(quiet, " · "+team)
		} else {
			lines = append(lines, clip(title+p.apply(quiet, team), w))
			title = p.apply(heading, clip(name, w))
		}
	} else {
		title += p.apply(heading, team)
	}
	lines = append(lines, ruledLabel(p, clip(title, w), w))
	if row.ParentIssue != "" {
		for part := range strings.SplitSeq(ansi.Wrap("Parent issue: "+row.ParentIssue, w, ""), "\n") {
			lines = append(lines, p.apply(link, part))
		}
	}

	var line string
	used := 0
	add := func(text string, style lipgloss.Style) {
		size := ansi.StringWidth(text)
		if used > 0 && used+2+size > w {
			lines = append(lines, line)
			line, used = "", 0
		}
		if used > 0 {
			line += "  "
			used += 2
		}
		line += p.apply(style, clip(text, w))
		used += size
	}
	bar := campaignBar(row, p, w)
	metric := func(i int, text string, style lipgloss.Style) {
		if bar != "" && w >= 32 {
			text = campaignFills[i] + " " + text
		}
		add(text, style)
	}
	if bar != "" && w >= 32 {
		lines = append(lines, bar)
	}
	metric(0, strconv.Itoa(row.Done)+" done", ready)
	metric(1, strconv.Itoa(row.UnderWay)+" under way", accent)
	todo := strconv.Itoa(row.ToDo)
	if !row.BacklogKnown {
		todo += "+"
	}
	metric(2, todo+" to do", heading)
	if row.Attention > 0 {
		label := " need attention"
		if row.Attention == 1 {
			label = " needs attention"
		}
		metric(3, strconv.Itoa(row.Attention)+label, alert)
	}
	switch {
	case !row.BacklogKnown:
		add("backlog unknown", alert)
		add("queued only", quiet)
	case row.BacklogStale:
		add("backlog stale", alert)
	default:
		add("backlog known", quiet)
	}
	lines = append(lines, line)
	if bar != "" && w < 32 {
		lines = append(lines, bar)
	}
	timing := campaignTiming(row)
	forecast := campaignETA(row)
	if len(timing)+len(forecast)+3 <= w {
		return append(lines, p.apply(quiet, timing)+"   "+p.apply(heading, forecast))
	}
	if len(timing) > w {
		timing = strings.Replace(timing, " · ", "\n", 1)
	}
	for part := range strings.SplitSeq(ansi.Wrap(timing, w, ""), "\n") {
		lines = append(lines, p.apply(quiet, clip(part, w)))
	}
	for part := range strings.SplitSeq(ansi.Wrap(forecast, w, ""), "\n") {
		lines = append(lines, p.apply(heading, clip(part, w)))
	}
	return lines
}

func renderCampaigns(s screen, p ink) string {
	if s.Width > 0 && s.Height > 0 && s.campaigns.paged() {
		return renderCampaignPage(s, p)
	}
	return renderCampaignRows(s, p)
}

// renderCampaignRows is the list by team. It remains for the states that have no page.
func renderCampaignRows(s screen, p ink) string {
	w, h := s.Width, s.Height
	if w < 1 || h < 1 {
		return ""
	}
	panel := s.campaigns
	scope := "All teams"
	if panel.team > 0 {
		scope = plain(s.TeamLabel)
		if scope == "" {
			scope = "Team " + workID(panel.team)
		}
	}
	first := min(max(0, panel.offset), max(0, len(panel.rows)-1))
	var row []string
	if len(panel.rows) > 0 {
		row = campaignLines(panel.rows[first], p, w)
	}
	var lines []string
	// Sacrifice chrome before cutting into the first campaign, including the
	// last one reachable via End. Other campaigns are shown only in full.
	spare := h - max(1, len(row))
	if spare > 0 {
		lines = append(lines, panelTitle(p, "Campaign progress", scope, w))
		spare--
	}
	footer := spare > 0
	if footer {
		spare--
	}
	rails := footer && spare >= 3 && frameRails(h, h-2)
	if rails {
		lines = append(lines, frameRule(p, "━", w))
		spare -= 2
	}
	if panel.err != nil {
		lines = append(lines, p.apply(danger, clip("Refresh failed: "+plain(panel.err.Error()), w)))
	} else if panel.cancel != nil && !panel.lastGood.IsZero() && spare > 0 {
		lines = append(lines, p.apply(quiet, clip("Refreshing…", w)))
	}
	limit := h
	if footer {
		limit--
	}
	if rails {
		limit--
	}
	if !panel.lastGood.IsZero() && limit-len(lines) > max(1, len(row)) {
		lines = append(lines, p.apply(quiet, clip("Last read "+panel.lastGood.Format("2006-01-02 15:04 MST"), w)))
	}
	end := first
	if len(row) == 0 {
		switch {
		case panel.err != nil:
			// An unreadable roster isn't an empty one.
		case panel.cancel != nil && panel.lastGood.IsZero():
			lines = append(lines, p.apply(quiet, clip("Reading campaigns…", w)))
		default:
			lines = append(lines, p.apply(quiet, clip("No active campaigns.", w)))
		}
	} else {
		for {
			room := limit - len(lines)
			if room <= 0 || (end != first && len(row) > room) {
				break
			}
			lines = append(lines, row[:min(room, len(row))]...)
			end++
			if end == len(panel.rows) || limit-len(lines) < 2 {
				break
			}
			row = campaignLines(panel.rows[end], p, w)
		}
	}
	for len(lines) < limit {
		lines = append(lines, "")
	}
	if footer {
		if rails {
			lines = append(lines, frameRule(p, "─", w))
		}
		position := ""
		if first > 0 || end < len(panel.rows) {
			position = strconv.Itoa(first + 1)
			if end > first+1 {
				position += "–" + strconv.Itoa(end)
			}
			position += "/" + strconv.Itoa(len(panel.rows)) + "  "
		}
		lines = append(lines, commandBar(p, position+"Esc/p back  r reload", w))
	}
	return strings.Join(lines, "\n")
}
