package tui

import (
	"context"
	"errors"

	tea "github.com/charmbracelet/bubbletea"

	"synth.local/client/internal/factory"
	"synth.local/client/internal/observe"
)

// Discover the current campaign on every scoped board read. A team can
// finish one campaign and start another while the board stays open.
func readBoard(ctx context.Context, client reader, q factory.Query, allTime bool) result {
	if err := ctx.Err(); err != nil {
		return result{err: err}
	}
	var campaign factory.Campaign
	if q.Team != 0 && !allTime {
		live, err := client.CampaignList(ctx, factory.CampaignQuery{Team: q.Team})
		if err != nil {
			return result{err: err}
		}
		if live.NextCursor != "" || live.Total-live.Finished != len(live.Items) || len(live.Items) > 1 {
			return result{err: errors.New("cannot identify one live campaign")}
		}
		if len(live.Items) == 1 {
			campaign = live.Items[0]
			if campaign.ID <= 0 || campaign.TeamID != q.Team || campaign.Selector == "" ||
				(campaign.Status != "active" && campaign.Status != "finishing") {
				return result{err: errors.New("unconfirmed team campaign")}
			}
		}
	}
	if err := ctx.Err(); err != nil {
		return result{err: err}
	}
	if q.Campaign != campaign.ID {
		q.Campaign, q.Cursor = campaign.ID, ""
	}
	page, err := client.List(ctx, q)
	if err == nil && campaign.ID != 0 && page.CampaignSelector != campaign.Selector {
		return result{err: errors.New("campaign changed during read")}
	}
	page.Raw = nil // Machine output is not part of the TUI snapshot.
	return result{page: page, campaign: campaign.ID, err: err}
}

func (m *model) clearBoardHistory() {
	m.query.Cursor = ""
	m.pages, m.events, m.attention = nil, observe.Feed{}, sample{}
	m.lastPanel, m.selected = nil, sample{}
	m.note = ""
	m.closeSearch()
}

func (m *model) switchScope(allTime bool) tea.Cmd {
	m.allTime, m.query.Campaign = allTime, 0
	m.clearBoardHistory()
	return m.changePage("", sample{})
}

func (m *model) boardScope() string {
	switch {
	case m.allTime:
		return "All time"
	case m.page.Counts == nil && m.reads[board].err != nil:
		return "Campaign scope unavailable"
	case m.page.Counts == nil:
		return "Checking campaign…"
	case m.query.Campaign == 0:
		return "All time · No active campaign"
	default:
		name, _ := campaignTitle(m.page.CampaignSelector)
		return "This campaign · " + name
	}
}
