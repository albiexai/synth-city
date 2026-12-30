package tui

import (
	"context"
	"errors"
	"testing"
	"time"

	"synth.local/client/internal/factory"
)

func TestCampaignPanelScopeAndRefresh(t *testing.T) {
	m, c := testModel(t, 0)
	sendPage(m, epoch, row(9, "active"))
	m.key("enter", epoch)
	team := func(id int64) factory.CampaignProgress { return factory.CampaignProgress{Team: factory.Team{ID: id}} }
	c.progress = []factory.CampaignProgress{team(1), team(2)}
	msg := m.key("p", epoch)().(campaignResult)
	if c.progressTeam != m.query.Team || m.key("r", epoch) != nil {
		t.Fatal("wrong team scope or overlapping progress requests")
	}
	m.receiveCampaigns(msg, epoch)
	m.receiveCampaigns(m.key("right", epoch)().(campaignResult), epoch)
	p := m.campaigns
	// The panel polls while open, not on every workboard tick.
	if p.due.Before(epoch.Add(30 * time.Second)) {
		t.Fatal("expensive summary read scheduled too early")
	}
	c.progress = []factory.CampaignProgress{team(2)}
	m.receiveCampaigns(m.key("r", epoch)().(campaignResult), epoch)
	if p.offset != 0 || p.rows[p.offset].Team.ID != 2 {
		t.Fatal("lost the visible campaign on refresh")
	}
	failure := m.key("r", epoch)().(campaignResult)
	failure.err = errors.New("offline")
	m.receiveCampaigns(failure, epoch)
	if len(p.rows) != 1 || p.err == nil || p.lastGood != epoch {
		t.Fatal("failed refresh replaced successful snapshot")
	}
	inFlight := m.key("r", epoch)().(campaignResult)
	ctx := c.lastCtx
	m.key("esc", epoch)
	if ctx.Err() != context.Canceled || !m.panes.open[paneDetails] || m.selected.work.ID != 9 || m.campaigns != nil {
		t.Fatal("closing campaign progress did not return to inspection")
	}
	m.key("p", epoch)
	m.receiveCampaigns(inFlight, epoch)
	if m.campaigns.cancel == nil || m.campaigns.rows != nil {
		t.Fatal("late response replaced reopened panel")
	}
}
