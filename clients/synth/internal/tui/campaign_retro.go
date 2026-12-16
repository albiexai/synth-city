package tui

import (
	"context"
	"fmt"
	"strconv"
	"strings"
	"time"

	tea "charm.land/bubbletea/v2"
	"charm.land/lipgloss/v2"

	"synth.local/client/internal/factory"
)

// The retrospective of a finished campaign. "Not recorded" is shown only where
// the controller establishes that nothing was stored. A failed or unclear read
// is "unavailable", never an empty or zero record.

type campaignRetro struct {
	campaign factory.Campaign
	health   factory.CampaignHealth
	pace     *factory.CampaignPace // nil: the controller stored no pace summary
	readAt   time.Time             // zero until both reads succeed
	cancel   context.CancelFunc
	err      error
	blocked  string
	scroll   int
}

type campaignRetroResult struct {
	retro  *campaignRetro
	health factory.CampaignHealth
	pace   *factory.CampaignPace
	err    error
}

func (m *model) openCampaignRetro(c factory.Campaign) tea.Cmd {
	p := m.campaignList
	if c.Status != "finished" {
		p.notice = factory.ErrNotFinished.Error()
		return nil
	}
	p.retro = &campaignRetro{campaign: c}
	return m.readCampaignRetro()
}

func (m *model) readCampaignRetro() tea.Cmd {
	r := m.campaignList.retro
	if r.cancel != nil || r.blocked != "" {
		return nil
	}
	ctx, cancel := context.WithCancel(m.ctx)
	r.cancel = cancel
	client := m.client
	return func() tea.Msg {
		// The two reads run one after the other, and one result replaces the whole record.
		health, err := client.CampaignHealth(ctx, r.campaign)
		if err != nil {
			return campaignRetroResult{retro: r, err: err}
		}
		pace, err := client.CampaignPace(ctx, r.campaign)
		return campaignRetroResult{r, health, pace, err}
	}
}

func (m *model) receiveCampaignRetro(msg campaignRetroResult, now time.Time) {
	p := m.campaignList
	if p == nil || p.retro != msg.retro {
		return
	}
	r := msg.retro
	r.cancel()
	r.cancel = nil
	if blocked := campaignRefusal(msg.err); blocked != "" {
		r.blocked, r.readAt = blocked, time.Time{}
	} else if msg.err != nil {
		r.err = msg.err // A failed reload keeps the old record, marked stale.
	} else {
		r.health, r.pace, r.readAt, r.err = msg.health, msg.pace, now, nil
	}
}

func (m *model) campaignRetroKey(key string) tea.Cmd {
	r := m.campaignList.retro
	switch key {
	case "esc":
		if r.cancel != nil {
			r.cancel()
		}
		m.campaignList.retro = nil
	case "r":
		return m.readCampaignRetro()
	case "down", "j", "pgdown", "ctrl+d":
		r.scroll += 5
	case "up", "k", "pgup", "ctrl+u":
		r.scroll = max(0, r.scroll-5)
	}
	return nil
}

func renderCampaignRetro(s screen, p ink) string {
	w, h := s.Width, s.Height
	r := s.campaignList.retro
	lines := append([]string{screenTitle(p, "Retrospective", w)}, retroLines(s, p)[min(r.scroll, 1<<20):]...)
	hints := []string{"Esc back", "↑/↓ scroll", "r reload"}
	for len(lines) < h-1 {
		lines = append(lines, "")
	}
	return strings.Join(append(lines[:min(h-1, len(lines))], commandBar(p, strings.Join(hints, "  "), w)), "\n")
}

func retroLines(s screen, p ink) []string {
	r, w := s.campaignList.retro, s.Width
	var lines []string
	add := func(style lipgloss.Style, text string) { lines = append(lines, wrapText(p, "", text, w, style)...) }
	addField := func(label, value string, tone lipgloss.Style) {
		lines = append(lines, fieldIn(p, wideLabelWidth, label, value, tone, w)...)
	}
	name, tag := campaignTitle(r.campaign.Selector)
	if tag != "" {
		name += "  [" + tag + "]"
	}
	add(itemStyle, name)
	add(quiet, orElse(r.campaign.TeamName, "Retired team")+" · Campaign #"+strconv.FormatInt(r.campaign.ID, 10))
	switch {
	case r.blocked != "":
		return append(lines, wrapText(p, "", r.blocked, w, danger)...)
	case r.readAt.IsZero() && r.cancel != nil:
		return append(lines, wrapText(p, "", "Reading retrospective…", w, quiet)...)
	case r.readAt.IsZero():
		return append(lines, wrapText(p, "", "Retrospective unavailable · The stored records could not be read.", w, danger)...)
	}
	if r.err != nil {
		add(danger, "Stale · refresh failed")
	}
	add(quiet, observedLabel(r.readAt, s.Now))
	h := r.health
	// The controller says a snapshot was never recorded only with the reason no_snapshot.
	noSnapshot := h.Source == "unavailable" && h.ItemTimeReason == "no_snapshot"
	if noSnapshot && r.pace == nil {
		add(quiet, "Not recorded · No final snapshot or pace summary was stored for this campaign.")
		return lines
	}
	add(sectionStyle, "Final snapshot")
	switch {
	case noSnapshot:
		add(quiet, "Not recorded")
	case h.Source == "unavailable":
		add(quiet, "Unavailable")
	default:
		if !h.AsOf.IsZero() {
			add(quiet, "As of "+h.AsOf.UTC().Format("2006-01-02 15:04 UTC"))
		}
		switch {
		case h.Timed != nil && h.Items != nil:
			add(quiet, fmt.Sprintf("%d of %d items timed", *h.Timed, *h.Items))
			if *h.Items > 0 {
				lines = append(lines, bar(p, *h.Timed, *h.Items, min(20, max(4, w-4))))
			}
		case h.ItemTimeReason == "snapshot_without_item_time" || h.ItemTimeReason == "no_snapshot":
			addField("Item timing", "not recorded", quiet)
		default: // item_time_invalid, a reason this client does not know, or none.
			addField("Item timing", "unavailable", quiet)
		}
		if h.ValueUSD == nil {
			addField("Cost", "unavailable", quiet)
		} else {
			amount := fmt.Sprintf("$%.2f", *h.ValueUSD)
			if *h.ValueUSD > 0 && *h.ValueUSD < 0.01 {
				amount = "under $0.01"
			}
			if h.CostCoverage == "partial" {
				amount += " (partial coverage)"
			}
			addField("Recorded cost", amount, noTone)
		}
	}
	add(sectionStyle, "Pace summary")
	if r.pace == nil {
		add(quiet, "Not recorded")
		return lines
	}
	add(quiet, r.pace.AuthorLabel+" · "+r.pace.CreatedAt.UTC().Format("2006-01-02 15:04 UTC"))
	version := fmt.Sprintf("Snapshot v%d", r.pace.SnapshotVersion)
	if r.pace.Stale {
		version += " · a newer snapshot exists"
	}
	add(quiet, version)
	for _, f := range r.pace.Findings {
		add(itemStyle, f.Title)
		add(quiet, f.Reading)
		for _, fig := range f.Figures {
			text := fmt.Sprintf("%s: %s %s", fig.Label, fig.Value, fig.Unit)
			if fig.Coverage != "" {
				text += " · " + fig.Coverage + " coverage"
			}
			if fig.SampleCount != nil {
				text += fmt.Sprintf(" · n=%d", *fig.SampleCount)
			}
			add(quiet, text)
		}
	}
	return lines
}
