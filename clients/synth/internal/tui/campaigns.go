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
}

// single says the panel shows one readable campaign, so it has the pane page.
// Several campaigns, and a team that cannot be read, stay in the list.
func (p *campaignPanel) single() bool { return len(p.rows) == 1 && p.rows[0].Err == nil }

type campaignResult struct {
	panel *campaignPanel
	rows  []factory.CampaignProgress
	err   error
}

func (m *model) readCampaigns() tea.Cmd {
	p := m.campaigns
	if p.cancel != nil {
		return nil
	}
	ctx, cancel := context.WithCancel(m.ctx)
	p.cancel, p.due = cancel, time.Time{}
	client, team := m.client, p.team
	return func() tea.Msg { rows, err := client.Campaigns(ctx, team); return campaignResult{p, rows, err} }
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
