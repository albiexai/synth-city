package tui

import (
	"strings"
	"testing"
	"time"

	"synth.local/client/internal/factory"
)

func TestCampaignRetrospectiveGolden(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	now := time.Date(2026, 12, 14, 12, 0, 0, 0, time.UTC)
	timed, items, cost, five := 3, 4, 5.75, 5
	campaign := listed(3, "finished")
	recorded := &campaignRetro{campaign: campaign, readAt: now.Add(-2 * time.Minute),
		health: factory.CampaignHealth{Source: "frozen", AsOf: time.Date(2026, 12, 10, 17, 0, 0, 0, time.UTC), Timed: &timed, Items: &items, ValueUSD: &cost, CostCoverage: "partial"},
		pace: &factory.CampaignPace{AuthorLabel: "L1", SnapshotVersion: 2, Stale: true, CreatedAt: time.Date(2026, 12, 11, 7, 0, 0, 0, time.UTC),
			Findings: []factory.PaceFinding{{Title: "Queue", Reading: "The **queue** slowed the handoff.", Figures: []factory.PaceFigure{
				{Label: "Flow, queued: median", Value: "9.0", Unit: "minutes", Coverage: "partial", SampleCount: &five},
				{Label: "flow.merges", Value: "0", Unit: "count"}}}}}}
	// The controller says nothing was stored for either record.
	notRecorded := &campaignRetro{campaign: campaign, readAt: now.Add(-time.Minute),
		health: factory.CampaignHealth{Source: "unavailable", ItemTimeReason: "no_snapshot", CostCoverage: "unavailable"}}
	for name, retro := range map[string]*campaignRetro{"campaign_retro_recorded": recorded, "campaign_retro_not_recorded": notRecorded} {
		t.Run(name, func(t *testing.T) {
			panel := &campaignListPanel{readAt: now, items: []factory.Campaign{campaign}, retro: retro}
			assertGolden(t, name, render(screen{Width: 80, Height: 30, Now: now, campaignList: panel}))
		})
	}
}

func TestCampaignRetrospectiveOpensForFinishedCampaignsOnly(t *testing.T) {
	timed, items := 0, 0
	api := &script{
		listPages: []factory.CampaignPage{campaignPageOf(1, "", listed(7, "active")), campaignPageOf(0, "", listed(3, "finished"))},
		health:    factory.CampaignHealth{Source: "frozen", Timed: &timed, Items: &items, CostCoverage: "unavailable"},
	}
	m := openCampaigns(t, api)
	drive(m, m.openCampaignList())
	drive(m, m.key("]", epoch))
	// The first row is the running campaign: no retrospective, and a plain notice.
	if cmd := m.key("enter", epoch); cmd != nil || m.campaignList.retro != nil || m.campaignList.notice == "" {
		t.Fatalf("a running campaign opened a retrospective: %+v", m.campaignList)
	}
	m.key("down", epoch)
	cmd := m.key("enter", epoch)
	if cmd == nil || m.campaignList.retro == nil {
		t.Fatal("a finished campaign did not open")
	}
	m.receiveCampaignRetro(cmd().(campaignRetroResult), epoch)
	r := m.campaignList.retro
	if r.readAt.IsZero() || r.health.Timed == nil || *r.health.Timed != 0 || r.pace != nil {
		t.Fatalf("the record was not read as recorded: %+v", r)
	}
	// A recorded zero stays a zero; an explicit null pace summary says nothing was stored.
	if v := render(m.screen(epoch)); !strings.Contains(v, "0 of 0 items timed") || !strings.Contains(v, "Pace summary") || !strings.Contains(v, "Not recorded") {
		t.Fatalf("zero and absence were not told apart:\n%s", v)
	}
	m.key("esc", epoch)
	if m.campaignList == nil || m.campaignList.retro != nil || len(m.campaignList.items) != 2 {
		t.Fatal("Esc must return to the list with its window")
	}
	api.healthErr = &factory.HTTPError{Status: 401}
	m.receiveCampaignRetro((func() campaignRetroResult { c := m.key("enter", epoch); return c().(campaignRetroResult) })(), epoch)
	if v := render(m.screen(epoch)); !strings.Contains(v, "Sign-in required") {
		t.Fatalf("a 401 must show the sign-in notice:\n%s", v)
	}
}
