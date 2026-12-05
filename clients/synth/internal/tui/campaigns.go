package tui

import (
	"context"
	"time"

	tea "github.com/charmbracelet/bubbletea"
	"synth.local/client/internal/factory"
)

// Only an open progress panel reads team summaries. Keep the last snapshot on
// transport failure; these reads never change the workboard selection or filters.
type campaignPanel struct {
	team          int64
	rows          []factory.CampaignProgress
	offset        int
	cancel        context.CancelFunc
	err           error
	lastGood, due time.Time
}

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
	p.cancel, p.err = nil, msg.err
	if msg.err == nil {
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
