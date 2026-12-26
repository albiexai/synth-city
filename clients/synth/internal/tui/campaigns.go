package tui

import (
	"context"
	"slices"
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
	offset        int // the campaign that the page shows
	ticket        uint64
	readAt        map[int64]time.Time // when each team's summary was read last
	cancel        context.CancelFunc
	err           error
	lastGood, due time.Time
	// Under way on the pane page: the last good reading of one campaign's lists.
	work      []factory.Work // the active items, then the review items
	workTotal int
	workOf    int64 // the campaign that work belongs to
	workRead  time.Time
	workErr   error
	// The longest chains of the campaign that work belongs to, one for each repository.
	chains    []factory.Chain
	chainRead time.Time
	chainErr  error
	// Needs you on the pane page: the last good reading of one team's rows.
	needs        []factory.InboxRow
	needsPartial bool  // some observations of the team were unavailable
	needsOf      int64 // the team that the rows belong to
	needsRead    time.Time
	needsErr     error
	sel          campaignSelection
	open         *campaignOpen // the read that a key asked for
	note         string        // why the last key opened nothing
}

// stop drops the reads that are running. Their late answers are ignored.
func (p *campaignPanel) stop() {
	if p.cancel != nil {
		p.cancel()
		p.cancel = nil
		p.ticket++
	}
	p.dropOpen()
}

// paged says the panel draws the pane page: one campaign with a reading, or
// several, each with its tab. One team that was never read has no page.
func (p *campaignPanel) paged() bool {
	return len(p.rows) > 1 || len(p.rows) == 1 && p.rows[0].Status != ""
}

func (p *campaignPanel) current() factory.CampaignProgress {
	return p.rows[min(p.offset, len(p.rows)-1)]
}

// tabOf is the place of the team's campaign, or the old place when it is gone.
func tabOf(rows []factory.CampaignProgress, team int64, old int) int {
	if i := slices.IndexFunc(rows, func(r factory.CampaignProgress) bool { return r.Team.ID == team }); i >= 0 {
		return i
	}
	return max(0, min(old, len(rows)-1))
}

type campaignResult struct {
	panel     *campaignPanel
	ticket    uint64
	detailed  bool // Needs you and the work of the shown campaign were read
	rows      []factory.CampaignProgress
	err       error
	work      []factory.Work
	workTotal int
	workErr   error
	needs     factory.Inbox
	needsErr  error
	chains    []factory.Chain
	chainErr  error
}

func (m *model) readCampaigns() tea.Cmd {
	p := m.campaigns
	if p.cancel != nil {
		return nil
	}
	ctx, cancel := context.WithCancel(m.ctx)
	p.cancel, p.due = cancel, time.Time{}
	p.ticket++
	client, team, ticket, tab := m.client, p.team, p.ticket, p.offset
	shown := int64(0)
	if len(p.rows) > 0 {
		shown = p.current().Team.ID
	}
	return func() tea.Msg {
		rows, err := client.Campaigns(ctx, team)
		msg := campaignResult{panel: p, ticket: ticket, rows: rows, err: err}
		if err != nil || len(rows) == 0 {
			return msg
		}
		// Only the shown campaign has Needs you and the work lists.
		if row := rows[tabOf(rows, shown, tab)]; row.Err == nil {
			msg.detailed = true
			msg.needs, msg.needsErr = client.Inbox(ctx, row.Team.ID)
			// Only the campaign's id selects its work.
			if row.ID > 0 {
				msg.work, msg.workTotal, msg.workErr = underWay(ctx, client, row.ID)
				msg.chains, msg.chainErr = client.CampaignChains(ctx, row.ID)
			}
		}
		return msg
	}
}

// showCampaign moves to another tab. The running read is for the old campaign, so
// it is dropped, and none of the old campaign's rows stay.
func (m *model) showCampaign(step int) tea.Cmd {
	p := m.campaigns
	next := max(0, min(len(p.rows)-1, p.offset+step))
	if next == p.offset {
		return nil
	}
	p.stop()
	p.offset, p.sel = next, campaignSelection{}
	p.work, p.workTotal, p.workOf, p.workRead, p.workErr = nil, 0, 0, time.Time{}, nil
	p.chains, p.chainRead, p.chainErr = nil, time.Time{}, nil
	p.needs, p.needsPartial, p.needsOf, p.needsRead, p.needsErr = nil, false, 0, time.Time{}, nil
	return m.readCampaigns()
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
	if p != msg.panel || msg.ticket != p.ticket {
		return
	}
	p.cancel()
	p.cancel, p.err = nil, msg.err
	if msg.err == nil {
		if p.readAt == nil {
			p.readAt = map[int64]time.Time{}
		}
		// A team whose read fails keeps its last reading, with the error.
		for i, row := range msg.rows {
			if row.Err == nil {
				p.readAt[row.Team.ID] = now
			} else if j := slices.IndexFunc(p.rows, func(r factory.CampaignProgress) bool { return r.Team.ID == row.Team.ID }); j >= 0 && p.rows[j].Status != "" {
				msg.rows[i], msg.rows[i].Err = p.rows[j], row.Err
			}
		}
		if len(p.rows) > 0 {
			p.offset = tabOf(msg.rows, p.current().Team.ID, p.offset)
		}
		p.rows, p.lastGood = msg.rows, now
		if p.paged() {
			row := p.current()
			// The rows of one campaign or team are never shown for another.
			if row.ID != p.workOf {
				p.work, p.workTotal, p.workRead, p.workOf = nil, 0, time.Time{}, row.ID
				p.chains, p.chainRead = nil, time.Time{}
			}
			if row.Team.ID != p.needsOf {
				p.needs, p.needsPartial, p.needsRead, p.needsOf = nil, false, time.Time{}, row.Team.ID
			}
			if msg.detailed {
				if p.workErr = msg.workErr; msg.workErr == nil {
					p.work, p.workTotal, p.workRead = msg.work, msg.workTotal, now
				}
				if p.chainErr = msg.chainErr; msg.chainErr == nil {
					p.chains, p.chainRead = msg.chains, now
				}
				if p.needsErr = msg.needsErr; msg.needsErr == nil {
					p.needs, p.needsPartial, p.needsRead = msg.needs.Rows, len(msg.needs.Warnings) > 0, now
				}
				p.settle()
			}
		}
	}
	if !m.frozen {
		p.due = now.Add(max(30*time.Second, m.interval))
	}
}

func (m *model) closeCampaigns() {
	if p := m.campaigns; p != nil {
		p.stop()
	}
	m.campaigns = nil
}

func (m *model) campaignKey(key string, now time.Time) tea.Cmd {
	if m.help {
		if key == "?" {
			m.help, m.helpScroll = false, 0
			return nil
		}
		return m.helpKey(key, now)
	}
	m.campaigns.dropOpen()
	switch key {
	case "?":
		m.help, m.helpScroll = true, 0
	case "enter", "i", "D", "L", "o":
		return m.openRow(key, now)
	case "esc", "p":
		m.closeCampaigns()
	case "r":
		return m.readCampaigns()
	case "left":
		return m.showCampaign(-1)
	case "right":
		return m.showCampaign(1)
	case "tab", "shift+tab", "up", "down", "j", "k":
		m.campaigns.selectKey(key)
	}
	return nil
}
