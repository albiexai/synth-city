package tui

import (
	"context"
	"time"

	tea "charm.land/bubbletea/v2"
	"synth.local/client/internal/factory"
)

// Only an open progress panel reads team summaries. Keep the last snapshot on
// transport failure; these reads never change the workboard selection or filters.
type campaignPanel struct {
	team          int64
	name          string // the selected team's name, when the board knows it
	rows          []factory.CampaignProgress
	offset        int
	cancel        context.CancelFunc
	err           error
	lastGood, due time.Time
	// Under way on the pane page: the last good reading of one campaign's lists.
	work      []factory.Work // the active items, then the review items
	workTotal int
	workOf    int64 // the campaign that work belongs to
	workRead  time.Time
	workErr   error
	// Needs you on the pane page: the last good reading of one team's rows.
	needs        []factory.InboxRow
	needsPartial bool  // some observations of the team were unavailable
	needsOf      int64 // the team that the rows belong to
	needsRead    time.Time
	needsErr     error
}

// single says the panel shows one readable campaign, so it has the pane page.
// Several campaigns, and a team that cannot be read, stay in the list.
func (p *campaignPanel) single() bool { return len(p.rows) == 1 && p.rows[0].Err == nil }

type campaignResult struct {
	panel     *campaignPanel
	rows      []factory.CampaignProgress
	err       error
	work      []factory.Work
	workTotal int
	workErr   error
	needs     factory.Inbox
	needsErr  error
}

func (m *model) readCampaigns() tea.Cmd {
	p := m.campaigns
	if p.cancel != nil {
		return nil
	}
	ctx, cancel := context.WithCancel(m.ctx)
	p.cancel, p.due = cancel, time.Time{}
	client, team := m.client, p.team
	return func() tea.Msg {
		rows, err := client.Campaigns(ctx, team)
		msg := campaignResult{panel: p, rows: rows, err: err}
		// Only the pane page has Needs you and the work lists.
		if err == nil && len(rows) == 1 && rows[0].Err == nil {
			msg.needs, msg.needsErr = client.Inbox(ctx, rows[0].Team.ID)
			// Only the campaign's id selects its work.
			if rows[0].ID > 0 {
				msg.work, msg.workTotal, msg.workErr = underWay(ctx, client, rows[0].ID)
			}
		}
		return msg
	}
}

// underWay reads the first page of the campaign's active and review work. One
// failed read fails both, so the pane never shows half of its list as all of it.
func underWay(ctx context.Context, client reader, campaign int64) (items []factory.Work, total int, err error) {
	for _, category := range []string{"active", "review"} {
		page, err := client.List(ctx, factory.Query{Campaign: campaign, Category: category})
		if err != nil {
			return nil, 0, err
		}
		items, total = append(items, page.Items...), total+page.Total
	}
	return items, total, nil
}

func (m *model) receiveCampaigns(msg campaignResult, now time.Time) {
	p := m.campaigns
	if p != msg.panel {
		return
	}
	p.cancel()
	err := msg.err
	// The one-campaign page keeps its last reading when the summary read fails.
	if err == nil && p.single() && len(msg.rows) == 1 && msg.rows[0].Team.ID == p.rows[0].Team.ID {
		err = msg.rows[0].Err
	}
	p.cancel, p.err = nil, err
	if err == nil {
		// Retain the first visible team's position if the active roster changed.
		if p.offset < len(p.rows) {
			id := p.rows[p.offset].Team.ID
			for i := range msg.rows {
				if msg.rows[i].Team.ID == id {
					p.offset = i
					break
				}
			}
		}
		p.rows, p.lastGood = msg.rows, now
		p.offset = min(p.offset, max(0, len(p.rows)-1))
		if p.single() {
			// The rows of one campaign are never shown for another.
			if id := p.rows[0].ID; id != p.workOf {
				p.work, p.workTotal, p.workRead, p.workOf = nil, 0, time.Time{}, id
			}
			if p.workErr = msg.workErr; msg.workErr == nil {
				p.work, p.workTotal, p.workRead = msg.work, msg.workTotal, now
			}
			// The rows of one team are never shown for another.
			if team := p.rows[0].Team.ID; team != p.needsOf {
				p.needs, p.needsPartial, p.needsRead, p.needsOf = nil, false, time.Time{}, team
			}
			if p.needsErr = msg.needsErr; msg.needsErr == nil {
				p.needs, p.needsPartial, p.needsRead = msg.needs.Rows, len(msg.needs.Warnings) > 0, now
			}
		}
	}
	if !m.frozen {
		p.due = now.Add(max(30*time.Second, m.interval))
	}
}

func (m *model) closeCampaigns() {
	if p := m.campaigns; p != nil && p.cancel != nil {
		p.cancel()
	}
	m.campaigns = nil
}

func (m *model) campaignKey(key string) tea.Cmd {
	p := m.campaigns
	switch key {
	case "esc", "p":
		m.closeCampaigns()
	case "r":
		return m.readCampaigns()
	case "up", "k":
		p.offset = max(0, p.offset-1)
	case "down", "j":
		p.offset = min(max(0, len(p.rows)-1), p.offset+1)
	case "home", "g":
		p.offset = 0
	case "end", "G":
		p.offset = max(0, len(p.rows)-1)
	}
	return nil
}
