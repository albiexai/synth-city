package tui

import (
	"context"
	"errors"
	"fmt"
	"reflect"
	"strings"
	"testing"
	"time"

	"charm.land/lipgloss/v2"

	"synth.local/client/internal/factory"
)

// tabbed adds campaigns beside the one of the page, one for each further team.
func tabbed(s screen, count int) screen {
	first := s.campaigns.rows[0]
	first.Team.Name = "synth-city"
	s.campaigns.rows = []factory.CampaignProgress{first}
	for i := 1; i < count; i++ {
		row := factory.CampaignProgress{Team: factory.Team{ID: int64(i + 1), Name: fmt.Sprintf("team-%d", i+1)}, Status: "active",
			Selector: "milestone:v4.7", Done: 41, InScope: 100, BacklogKnown: true}
		switch i % 3 {
		case 2:
			row.Team.Name, row.Selector, row.Done, row.NeedsYou = "docs", "milestone:April", 80, 1
		case 0:
			row.BacklogKnown, row.InScope = false, 0
		}
		s.campaigns.rows = append(s.campaigns.rows, row)
	}
	return s
}

// With one campaign there is no tab line. When the tabs do not fit, the current one stays.
func TestCampaignPageTabs(t *testing.T) {
	for _, width := range []int{48, 80, 120} {
		for _, count := range []int{1, 3, 12} {
			s := tabbed(campaignPageScreen(t, width, 30), count)
			for current := range count {
				s.campaigns.offset = current
				lines := strings.Split(render(s), "\n")
				for _, line := range lines {
					if lipgloss.Width(line) > width {
						t.Fatalf("%d of %d at %d: overflow %q", current+1, count, width, line)
					}
				}
				name := plain(s.campaigns.rows[current].Team.Name)
				marked := fmt.Sprintf("▶%d %s", current+1, name)
				if count == 1 {
					if strings.Contains(strings.Join(lines, "\n"), "▶1 ") {
						t.Fatalf("one campaign has a tab line:\n%s", lines[1])
					}
					continue
				}
				if !strings.Contains(lines[1], marked) {
					t.Errorf("%d of %d at %d: the current tab is not shown: %q", current+1, count, width, lines[1])
				}
			}
		}
	}
	s := tabbed(campaignPageScreen(t, 120, 30), 4)
	tabs := strings.Split(render(s), "\n")[1]
	if want := "▶1 synth-city  v4.7  15%    2 team-2  v4.7  41%    3 docs  April  80%  ! 1    4 team-4  v4.7"; tabs != want {
		t.Errorf("tabs %q, want %q", tabs, want)
	}
	s.campaigns.rows[1].NeedsUnknown, s.campaigns.rows[2].NeedsUnknown = true, true
	assertText(t, render(s), []string{"2 team-2  v4.7  41%  ! ?", "3 docs  April  80%  ! 1+"}, nil)
	s = tabbed(campaignPageScreen(t, 48, 30), 12)
	for current, want := range map[int][2]bool{0: {false, true}, 5: {true, true}, 11: {true, false}} {
		s.campaigns.offset = current
		tabs := strings.Split(render(s), "\n")[1]
		if got := [2]bool{strings.HasPrefix(tabs, "‹"), strings.HasSuffix(tabs, "›")}; got != want {
			t.Errorf("tab %d: more tabs marked %v, want %v: %q", current+1, got, want, tabs)
		}
	}
	// The footer drops hints from the right and keeps Esc.
	s.campaigns.offset = 11  // a tab with no list to select; the loop above ends on a random tab
	s.campaigns.chains = nil // the page drops the chain with its tab
	for width, want := range map[int]string{48: "←/→ campaign  r reload  ? help  Esc back", 30: "←/→ campaign  Esc back", 12: "Esc back"} {
		s.Width = width
		lines := strings.Split(render(s), "\n")
		if got := strings.TrimSpace(lines[len(lines)-1]); got != want {
			t.Errorf("footer at %d is %q, want %q", width, got, want)
		}
	}
}

func TestCampaignPageChangesTheCampaignAndDropsTheLateAnswer(t *testing.T) {
	m, c := testModel(t, 0)
	m.width, m.height = 100, 30
	lists := &workLists{script: c, inbox: factory.Inbox{Rows: []factory.InboxRow{{IssueNumber: 5, Title: "Needs the first"}}},
		pages: map[string]factory.Page{"active": {Total: 1, Items: []factory.Work{{IssueNumber: 11, Title: "Of the first", Category: "active"}}}}}
	m.client = lists
	team := func(id int64) factory.CampaignProgress {
		return factory.CampaignProgress{Team: factory.Team{ID: id, Name: fmt.Sprintf("team-%d", id)}, ID: 10 * id, Status: "active", Done: int(id), BacklogKnown: true}
	}
	c.progress = []factory.CampaignProgress{team(1), team(2), team(3)}
	m.receiveCampaigns(m.key("p", epoch)().(campaignResult), epoch)
	assertText(t, m.view(), []string{"▶1 team-1", "Of the first", "Needs the first"}, nil)
	if m.key("left", epoch) != nil {
		t.Fatal("a read with no change of campaign")
	}
	second := m.key("right", epoch)
	// The rows of the first campaign are gone before the new ones arrive.
	assertText(t, m.view(), []string{"▶2 team-2", "of 2 issues", "╭ Needs you", "Reading…"}, []string{"Of the first", "Needs the first"})
	late := second().(campaignResult)
	ctx := c.lastCtx
	third := m.key("right", epoch)
	if third == nil || ctx.Err() != context.Canceled {
		t.Fatal("the read of the old campaign was not dropped for a new one")
	}
	lists.pages["active"], lists.inbox = factory.Page{Total: 1, Items: []factory.Work{{IssueNumber: 13, Title: "Of the third", Category: "active"}}}, factory.Inbox{}
	m.receiveCampaigns(late, epoch)
	if m.campaigns.cancel == nil {
		t.Fatal("a late answer ended the running read")
	}
	assertText(t, m.view(), []string{"▶3 team-3"}, []string{"Of the first", "Needs the first"})
	c.queries, lists.teams = nil, nil
	m.receiveCampaigns(third().(campaignResult), epoch)
	assertText(t, m.view(), []string{"▶3 team-3", "Of the third"}, []string{"Of the first"})
	// Only the shown campaign is read in detail.
	if !reflect.DeepEqual(lists.teams, []int64{3}) || len(c.queries) != 2 || c.queries[0].Campaign != 30 {
		t.Errorf("read %v and %+v", lists.teams, c.queries)
	}
}

func TestCampaignPageRefreshKeepsTheCampaignAndAnUnreadTeamItsTab(t *testing.T) {
	m, c := testModel(t, 0)
	m.width, m.height = 100, 30
	lists := &workLists{script: c, pages: map[string]factory.Page{"active": {Total: 1, Items: []factory.Work{{IssueNumber: 11, Title: "A row", Category: "active"}}}}}
	m.client = lists
	team := func(id int64) factory.CampaignProgress {
		return factory.CampaignProgress{Team: factory.Team{ID: id, Name: fmt.Sprintf("team-%d", id)}, ID: 10 * id, Status: "active", Done: int(id), BacklogKnown: true}
	}
	failed := factory.CampaignProgress{Team: team(2).Team, Err: errors.New("summary timed out")}
	now := epoch
	read := func(key string, rows ...factory.CampaignProgress) string {
		c.progress = rows
		m.receiveCampaigns(m.key(key, now)().(campaignResult), now)
		return renderCampaigns(screen{Width: 100, Height: 30, Now: now.Add(time.Minute), campaigns: m.campaigns}, false)
	}
	// A team that was never read keeps its tab and shows the error.
	read("p", team(1), failed)
	assertText(t, read("right", team(1), failed), []string{"▶2 team-2  unavailable", "Not read", "Unavailable · team-2", "summary timed out"}, []string{"Cached", "╭ Progress", "A row"})
	assertText(t, read("r", team(1), team(2)), []string{"▶2 team-2", "of 2 issues"}, []string{"Unavailable"})
	// A campaign added before it does not move the page, or the detailed read.
	lists.teams = nil
	assertText(t, read("r", team(3), team(1), team(2)), []string{"▶3 team-2", "of 2 issues"}, nil)
	if !reflect.DeepEqual(lists.teams, []int64{2}) {
		t.Errorf("read the details of %v", lists.teams)
	}
	// A failed read of the shown team keeps its last reading and says how old it is.
	now = epoch.Add(time.Minute)
	assertText(t, read("r", team(3), team(1), failed), []string{"▶3 team-2  100%  old", "Cached · read 2 min ago", "Refresh failed: summary timed out", "of 2 issues", "A row"}, []string{"Unavailable"})
	// A tab with an old reading whose summary now fails has no work list to show.
	read("left", team(3), team(1), failed)
	assertText(t, read("right", team(3), team(1), failed), []string{"▶3 team-2", "╭ Needs you", "Not read yet."}, []string{"No work is under way."})
	// With no campaign read at all, the list names only the keys that work.
	only := screen{Width: 100, Height: 30, Now: now, campaigns: &campaignPanel{rows: []factory.CampaignProgress{failed}}}
	assertText(t, render(only), []string{"Unavailable · team-2", "Esc/p back  r reload"}, []string{"scroll"})
	// When the campaign is gone, its neighbour shows, with none of its rows.
	lists.pages = nil
	assertText(t, read("r", team(3), team(1)), []string{"▶2 team-1", "of 1 issues", "No work is under way."}, []string{"A row", "Refresh failed"})
}
