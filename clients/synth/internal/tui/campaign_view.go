package tui

import "strings"

func renderCampaigns(s screen, p ink) string {
	if s.Width > 0 && s.Height > 0 && s.campaigns.paged() {
		return renderCampaignPage(s, p)
	}
	return renderCampaignState(s, p)
}

// renderCampaignState draws the states that have no page: the first read, a
// failed read, no campaign, and one team that was never read.
func renderCampaignState(s screen, p ink) string {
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
	var row []string
	if len(panel.rows) > 0 {
		unread := panel.rows[0]
		row = []string{
			p.apply(danger, clip("Unavailable · "+plain(teamLabel(unread.Team)), w)),
			clip(plain(unread.Err.Error()), w),
		}
	}
	var lines []string
	// Sacrifice chrome before cutting into the unread team.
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
	switch {
	case len(row) > 0:
		lines = append(lines, row[:min(limit-len(lines), len(row))]...)
	case panel.err != nil:
		// An unreadable roster isn't an empty one.
	case panel.cancel != nil && panel.lastGood.IsZero():
		lines = append(lines, p.apply(quiet, clip("Reading campaigns…", w)))
	default:
		lines = append(lines, p.apply(quiet, clip("No active campaigns.", w)))
	}
	for len(lines) < limit {
		lines = append(lines, "")
	}
	if footer {
		if rails {
			lines = append(lines, frameRule(p, "─", w))
		}
		lines = append(lines, commandBar(p, "Esc/p back  r reload", w))
	}
	return strings.Join(lines, "\n")
}
