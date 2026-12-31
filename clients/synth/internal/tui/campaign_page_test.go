package tui

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"

	"charm.land/lipgloss/v2"
	"github.com/charmbracelet/x/ansi"

	"synth.local/client/internal/factory"
)

// campaignPageScreen is one campaign, read four seconds ago. Times are UTC, so goldens hold.
func campaignPageScreen(t *testing.T, w, h int) screen {
	t.Helper()
	local := time.Local
	time.Local = time.UTC
	t.Cleanup(func() { time.Local = local })
	start := time.Date(2026, 12, 23, 23, 49, 0, 0, time.UTC)
	now := start.Add(9*time.Hour + 30*time.Minute)
	row := factory.CampaignProgress{Team: factory.Team{ID: 1, Name: "release-team"}, Status: "active", Selector: "milestone:v4.7",
		Done: 27, UnderWay: 5, Queued: 11, ToDo: 143, InScope: 175, Closed: 17, BacklogKnown: true, StartedAt: start, AsOf: now,
		SinceStart: 27, SinceStartKnown: true}
	row.ID = 7
	for i, title := range []string{"[SI-A5b] Browser Mail follows the session", "[SI-A13a] Vite marks a browser on another computer",
		"[CV-R3] Screen classifier for chat", "fix(dispatch): keep the workspace when the tmux launch times out",
		"[DP-D4b2] Read and store pull outcomes", "Show Mail recovery guidance in the compact team row", "Plans: leave out finished plans",
		"[DP-D7c2] Show failed unstarted reservations", "[SI-C0b2] Test the least caller", "[DP-D9] One reader", "[SI-B2] Upgrade notes"} {
		row.Next = append(row.Next, factory.QueuedIssue{Position: int64(i + 1), Number: int64(2634 + 3*i), Title: title})
	}
	item := func(owner, reason string, issue, pr int64, title string) factory.Work {
		return factory.Work{Owner: owner + " builder", Reason: reason, IssueNumber: issue, PR: pr, Title: title, Category: "active"}
	}
	for _, d := range []struct {
		age   time.Duration
		title string
	}{{39 * time.Minute, "[DP-D7c] Release an unstarted reservation in one step"}, {49 * time.Minute, "PostgreSQL: starting a campaign fails, because an old row is locked"},
		{time.Hour, "[DP-C2a] One job reads campaigns, and today's page shows them"}, {time.Hour, "[DP-D15a] One projection that knows its reader"},
		{time.Hour, "[SI-A3] The locality rule on every request"}, {2 * time.Hour, "[CV-R11] Hide Supervisor conversations from Sessions"},
		{2 * time.Hour, "Mail: a lost reply to the first registration leaves a member unbound"}, {3 * time.Hour, "[SI-A2] Session method and remembered sessions"}} {
		row.Delivered = append(row.Delivered, factory.Delivery{Number: int64(2696 - 7*len(row.Delivered)), Title: d.title, At: now.Add(-d.age)})
	}
	row.PerHour = []int{1, 1, 2, 2, 0, 3, 4, 4, 3, 2, 3, 2}
	chain := factory.Chain{Scope: 3, Repository: "octo/app"}
	for i, title := range []string{"[SI-A4a] The one-time code: issue and redeem", "[SI-A6] Sign out everywhere",
		"[SI-A4b] The command: `synth-city login`", "[SI-A14] Product and helper scripts", "[SI-B1] Upgrade a copy, and go back",
		"[SI-C10] E2E: signed-in journeys"} {
		chain.Issues = append(chain.Issues, factory.ChainIssue{Number: []int64{2632, 2635, 2638, 2647, 2650, 2664}[i], Title: title, UnderWay: i == 0})
	}
	for i := range int64(11) {
		chain.Issues = append(chain.Issues, factory.ChainIssue{Number: 2670 + i, Title: "Later work"})
	}
	row.NotStarted = []factory.AreaCount{{Area: "v47-core", Count: 72}, {Area: "v47-general", Count: 37}, {Area: "Other", Count: 23}}
	work := []factory.Work{
		item("B1", "changes_requested", 2633, 2858, "[SI-A5a] Terminals follow the session"),
		item("B3", "checks_running", 2632, 2863, "[SI-A4a] The one-time code: issue and redeem"),
		item("B4", "work_assigned", 2680, 0, "[DP-C3a] One partition and one membership rule"),
		item("B2", "checks_running", 2695, 2853, "[DP-D7b] Decide what existing items had started"),
		item("B5", "independent_acceptance_required", 2797, 2861, "CI: use the test selection in the backend workflow, with a fuller name"),
	}
	return screen{Width: w, Height: h, Host: "main factory", Now: now, campaigns: &campaignPanel{rows: []factory.CampaignProgress{row},
		lastGood: now.Add(-4 * time.Second), work: work, workTotal: 5, workOf: 7, workRead: now.Add(-4 * time.Second), needsRead: now.Add(-4 * time.Second),
		chains: []factory.Chain{chain}, chainRead: now.Add(-4 * time.Second)}}
}

// needing adds rows for Needs you, with the counts of the approved picture.
func needing(s screen) screen {
	row := &s.campaigns.rows[0]
	row.Attention, row.ToDo = 2, 141
	row.NotStarted[2].Count = 21
	s.campaigns.needsRead = s.campaigns.lastGood
	s.campaigns.needs = []factory.InboxRow{
		{IssueNumber: 2824, Title: "Inspect stopped attempt"},
		{IssueNumber: 2830, Title: "Review pull request", Detail: "Requested · PR #2858"},
		{SlotID: 2, Title: "Waiting for input", Detail: "Slot #2 · Question"},
	}
	return s
}

// assertText reports the wanted texts that v does not have, and the unwanted ones that it has.
func assertText(t *testing.T, v string, want, avoid []string) {
	t.Helper()
	for _, text := range want {
		if !strings.Contains(v, text) {
			t.Errorf("missing %q:\n%s", text, v)
		}
	}
	for _, text := range avoid {
		if strings.Contains(v, text) {
			t.Errorf("unexpected %q:\n%s", text, v)
		}
	}
}

// workLists is a factory that has one page of work for each category, and rows for Needs you.
type workLists struct {
	*script
	pages    map[string]factory.Page
	err      error
	inbox    factory.Inbox
	inboxErr error
	teams    []int64 // the teams whose Needs you was read
}

func (l *workLists) Inbox(_ context.Context, team int64) (factory.Inbox, error) {
	l.teams = append(l.teams, team)
	return l.inbox, l.inboxErr
}

func (l *workLists) List(_ context.Context, q factory.Query) (factory.Page, error) {
	l.queries = append(l.queries, q)
	return l.pages[q.Category], l.err
}

func TestCampaignPageReadsTheActiveAndReviewListsOfTheCampaign(t *testing.T) {
	m, c := testModel(t, 0)
	work := func(n int64, title string) factory.Page {
		return factory.Page{Total: 1, Items: []factory.Work{{IssueNumber: n, Title: title, Category: "active"}}}
	}
	lists := &workLists{script: c, pages: map[string]factory.Page{"active": work(11, "Built now"), "review": work(12, "In review")}}
	m.client = lists
	row := factory.CampaignProgress{Team: factory.Team{ID: 1}, ID: 7, Status: "active", Done: 27, BacklogKnown: true,
		Next: []factory.QueuedIssue{{Position: 1, Number: 13, Title: "Waits"}}}
	now := epoch
	read := func(key string) string {
		c.progress = []factory.CampaignProgress{row}
		m.receiveCampaigns(m.key(key, now)().(campaignResult), now)
		return renderCampaigns(screen{Width: 120, Height: 30, Now: now.Add(time.Minute), campaigns: m.campaigns}, false)
	}
	has := func(v string, want, avoid []string) {
		t.Helper()
		for _, text := range want {
			if !strings.Contains(v, text) {
				t.Errorf("missing %q:\n%s", text, v)
			}
		}
		for _, text := range avoid {
			if strings.Contains(v, text) {
				t.Errorf("unexpected %q:\n%s", text, v)
			}
		}
	}
	has(read("p"), []string{"Under way · 2", "#11  Built now", "#12  In review", "Next · 1", "#13  Waits"}, []string{"Could not read"})
	if want := []factory.Query{{Campaign: 7, Category: "active"}, {Campaign: 7, Category: "review"}}; !reflect.DeepEqual(c.queries, want) {
		t.Errorf("queries %+v", c.queries)
	}
	// A failed list keeps the summary, the other pane and its own old rows.
	now, lists.err = epoch.Add(time.Minute), errors.New("list timed out")
	has(read("r"), []string{"Could not read the work list · read 2 min ago", "list timed out", "Built now", "#13  Waits", "of 27 issues", "● Live"}, nil)
	// The rows of one campaign are never shown for another.
	row.ID = 8
	has(read("r"), []string{"Could not read the work list", "list timed out"}, []string{"Built now", "Under way ·", "read 2 min ago"})
	// An older answer names neither, so neither pane is there and nothing is read for it.
	row.ID, row.Next, lists.err, c.queries = 0, nil, nil, nil
	has(read("r"), []string{"of 27 issues"}, []string{"Under way ·", "╭ Under way", "Next"})
	if len(c.queries) != 0 {
		t.Errorf("read without a campaign id: %+v", c.queries)
	}
	// Empty lists are known to be empty.
	row.ID, row.Next, lists.pages = 9, []factory.QueuedIssue{}, nil
	has(read("r"), []string{"Under way · 0", "No work is under way.", "Next · 0", "Nothing is queued."}, nil)
}

// Needs you is there when something needs the reader, or when that cannot be known.
func TestCampaignPageShowsNeedsYouOnlyWhenSomethingNeedsTheReader(t *testing.T) {
	m, c := testModel(t, 0)
	lists := &workLists{script: c}
	m.client = lists
	row := factory.CampaignProgress{Team: factory.Team{ID: 4}, Status: "active", Done: 27, BacklogKnown: true}
	now := epoch
	read := func(key string) string {
		c.progress = []factory.CampaignProgress{row}
		m.receiveCampaigns(m.key(key, now)().(campaignResult), now)
		return renderCampaigns(screen{Width: 100, Height: 30, Now: now.Add(time.Minute), campaigns: m.campaigns}, false)
	}
	assertText(t, read("p"), []string{"of 27 issues"}, []string{"Needs you"})
	lists.inbox.Rows = []factory.InboxRow{{IssueNumber: 2824, Title: "Inspect stopped attempt"}, {SlotID: 2, Title: "Waiting for input", Detail: "Slot #2 · Question"}}
	assertText(t, read("r"), []string{"Needs you · 2", "! #2824  Inspect stopped attempt", "! Waiting for input · Slot #2 · Question"},
		[]string{"observations", "stopped attempt ·"})
	// A failed read keeps the other panes and the old rows, and says how old they are.
	now, lists.inboxErr = epoch.Add(time.Minute), errors.New("inbox timed out")
	assertText(t, read("r"), []string{"Could not read what needs you · read 2 min ago", "inbox timed out", "#2824", "of 27 issues", "● Live"}, nil)
	// The rows of one team are never shown for another.
	row.Team.ID = 5
	assertText(t, read("r"), []string{"Needs you", "Could not read what needs you", "inbox timed out"}, []string{"#2824", "Needs you ·", "read 2 min ago"})
	// An incomplete reading with no rows cannot say that nothing needs the reader.
	lists.inboxErr, lists.inbox = nil, factory.Inbox{Warnings: []string{"team: some observations unavailable"}}
	assertText(t, read("r"), []string{"Needs you", "Some observations are unavailable."}, []string{"#2824", "Could not read"})
	lists.inbox = factory.Inbox{}
	assertText(t, read("r"), nil, []string{"Needs you"})
	if want := []int64{4, 4, 4, 5, 5, 5}; !reflect.DeepEqual(lists.teams, want) {
		t.Errorf("read Needs you for %v, want %v", lists.teams, want)
	}
}

func TestCampaignPageShowsTheLatestDeliveriesAndWhatIsNotStarted(t *testing.T) {
	s := campaignPageScreen(t, 120, 36)
	s.campaigns.rows[0].Delivered[1].At = time.Time{} // no merge time
	s.campaigns.chains = nil                          // the chain would take the room of Not started
	v := render(s)
	assertText(t, v, []string{"Just delivered", " 39 min  ✓ #2696  [DP-D7c]", "         ✓ #2689  PostgreSQL", "    1 h  ✓ #2682  [DP-C2a]", "[SI-A2] Session",
		"Not started · 132", "core     72  ██", "general  37  ██", "Other    23  ██"}, []string{"old backlog", "0 s"})
	var bars []int
	for line := range strings.SplitSeq(v, "\n") {
		if strings.Contains(line, "core ") || strings.Contains(line, "general ") || strings.Contains(line, "Other ") {
			bars = append(bars, strings.Count(line, "█")) // no other pane on these lines has one
		}
	}
	if len(bars) != 3 || bars[0] <= bars[1] || bars[1] <= bars[2] {
		t.Errorf("bars do not follow the counts: %v\n%s", bars, v)
	}
	s.campaigns.rows[0].BacklogStale = true
	assertText(t, render(s), []string{"From an old backlog reading."}, nil)
	// A list that does not fit says how many are left out. An older answer has no number.
	cut := campaignPageScreen(t, 120, 30)
	cut.campaigns.rows[0].Delivered[0] = factory.Delivery{Title: "No\x1b[2J number"}
	assertText(t, render(cut), []string{"✓ No number", "more"}, []string{"#0 ", "\x1b[2J", "[SI-A2]"})
	// An answer without these fields has no pane. An empty list is known to be empty.
	s.campaigns.rows[0].Delivered, s.campaigns.rows[0].NotStarted = nil, nil
	assertText(t, render(s), []string{"┏ ▶ Under way"}, []string{"Just delivered", "Not started"})
	s.campaigns.rows[0].Delivered = []factory.Delivery{}
	assertText(t, render(s), []string{"Just delivered", "Nothing is delivered yet."}, []string{"Not started"})
	// The controller also sends an empty list when it cannot know the deliveries.
	s.campaigns.rows[0].BacklogKnown = false
	assertText(t, render(s), []string{"Just delivered", "No known delivery: the backlog is unknown."}, []string{"Nothing is delivered yet."})
}

// short has three deliveries, no chart and no chain, so that each pane can have room.
func short(s screen) screen {
	s.campaigns.rows[0].Delivered, s.campaigns.rows[0].PerHour = s.campaigns.rows[0].Delivered[:3], nil
	s.campaigns.chains = nil
	return s
}

// Needs you comes first, then Progress, Under way, Next, Just delivered and Not started.
func TestCampaignPageGivesRoomInTheOrderOfImportance(t *testing.T) {
	for _, tc := range []struct {
		w, h        int
		want, avoid []string
	}{
		{80, 7, []string{"Needs you · 3", "#2824", "+ 2 more"}, []string{"Progress"}},
		{80, 10, []string{"Needs you · 3", "Slot #2"}, []string{"Progress"}},
		{80, 24, []string{"Needs you", "Progress", "Under way"}, []string{"╭ Next", "Just delivered"}},
		{80, 25, []string{"+ 11 more"}, []string{"Just delivered", "Not started ·"}},
		{80, 39, []string{"Next · 11", "Just delivered"}, []string{"Not started ·"}},
		{80, 44, []string{"Just delivered", "Not started ·"}, nil},
		{120, 22, []string{"Under way", "Next · 11"}, []string{"Just delivered"}},
	} {
		assertText(t, render(needing(short(campaignPageScreen(t, tc.w, tc.h)))), tc.want, tc.avoid)
	}
	// Below Needs you, Progress and the pane titles keep their order.
	v := render(needing(short(campaignPageScreen(t, 80, 50))))
	at := -1
	for _, title := range []string{"┏ ▶ Needs you", "╭ Progress", "╭ Under way", "╭ Next", "╭ Just delivered", "╭ Not started"} {
		next := strings.Index(v, title)
		if next <= at {
			t.Fatalf("%q is out of order:\n%s", title, v)
		}
		at = next
	}
	// A cut list of two-line items keeps each item whole.
	assertText(t, render(campaignPageScreen(t, 120, 17)), []string{"#2632", "Checks running", "+ 3 more"}, []string{"#2680"})
}

func TestCampaignPageShowsAFailedCheckInTheAlertColour(t *testing.T) {
	withColour(t, true)
	for _, tc := range []struct {
		w    int
		text string
	}{{120, "A check failed · PR #2863"}, {80, "checks  "}} {
		s := campaignPageScreen(t, tc.w, 30)
		s.campaigns.work, s.campaigns.workTotal = s.campaigns.work[:2], 2
		s.campaigns.work[1].Reason = "checks_failing" // the first row is selected, so it has no tones
		if v := render(s); !strings.Contains(v, alert.Render(tc.text)) {
			t.Errorf("%d columns: a failed check is not an alert:\n%q", tc.w, v)
		}
	}
}

// The word for an item comes from the controller's reason code. A code with no word keeps the controller's sentence.
func TestCampaignPageWordsOnlyWhatTheControllerStates(t *testing.T) {
	for reason, want := range map[string][2]string{
		"changes_requested":           {"changes", "Changes asked in review"},
		"checks_running":              {"checks", "Checks running"},
		"checks_failing":              {"checks", "A check failed"},
		"required_check_unsuccessful": {"checks", "Checks not passed yet"},
		"work_assigned":               {"building", "Building"},
		"pr_draft":                    {"draft", "The PR is a draft"},
		"verifier_acceptance_missing": {"review", "Waiting for review"},
		"owner_ack_required":          {"active", "Said by the controller"},
	} {
		s := campaignPageScreen(t, 120, 30)
		s.campaigns.work = []factory.Work{{Owner: "B7 builder", IssueNumber: 5, Title: "Item", Category: "active", Reason: reason, Waiting: "Said by the controller"}}
		s.campaigns.workTotal = 1
		if v := render(s); !strings.Contains(v, "B7  #5  Item") || !strings.Contains(v, want[1]+" · no PR yet") {
			t.Errorf("%s wide:\n%s", reason, v)
		}
		s.Width = 80
		if v := render(s); !strings.Contains(v, fmt.Sprintf("B7  %-8s  Item", want[0])) {
			t.Errorf("%s narrow:\n%s", reason, v)
		}
	}
}

// Progress comes first, then Under way, then Next. A cut list counts what it left out.
func TestCampaignPageCutsListsAndKeepsTheOrderOfImportance(t *testing.T) {
	for _, tc := range []struct {
		w, h, total int
		want, avoid []string
	}{
		{80, 24, 5, []string{"Under way · 5", "Next · 11", "+ 6 more"}, nil},
		{80, 24, 60, []string{"Under way · 60", "+ 55 more"}, nil},
		{80, 13, 5, []string{"Under way · 5", "+ 4 more"}, []string{"Next"}},
		{80, 11, 5, []string{"Progress"}, []string{"Under way", "Next"}}, // two rows are too few for a pane
		{120, 16, 5, []string{"#2633", "Changes asked in review", "#2632", "Checks running", "+ 3 more", "+ 7 more"}, []string{"#2680"}},
	} {
		s := short(campaignPageScreen(t, tc.w, tc.h))
		s.campaigns.workTotal = tc.total
		v := render(s)
		for _, text := range tc.want {
			if !strings.Contains(v, text) {
				t.Errorf("%dx%d: missing %q:\n%s", tc.w, tc.h, text, v)
			}
		}
		for _, text := range tc.avoid {
			if strings.Contains(v, text) {
				t.Errorf("%dx%d: unexpected %q:\n%s", tc.w, tc.h, text, v)
			}
		}
	}
}

func TestCampaignPageShowsTheFrozenStateAndTheTeamNameAndWakesForItsAge(t *testing.T) {
	m, c := testModel(t, 0)
	m.teamName, m.width, m.height = "clients team", 120, 30
	c.progress = []factory.CampaignProgress{{Team: factory.Team{ID: 42, Name: "Team #42"}, Status: "active"}}
	m.receiveCampaigns(m.key("p", epoch)().(campaignResult), epoch)
	if v := m.view(); !strings.Contains(v, "clients team") {
		t.Errorf("no team name:\n%s", v)
	}
	if m.schedule(epoch); m.wakeAt.IsZero() || m.wakeAt.After(epoch.Add(time.Second)) {
		t.Errorf("wakes at %v, not when the age changes", m.wakeAt.Sub(epoch))
	}
	m.frozen = true
	if v := m.view(); !strings.Contains(v, "Frozen · read") || strings.Contains(v, "● Live") {
		t.Errorf("not shown as frozen:\n%s", v)
	}
}

func TestCampaignPageNeverShowsAnotherTeamsPageForATeamItCannotRead(t *testing.T) {
	m, c := testModel(t, 0)
	m.width, m.height = 120, 30
	c.progress = []factory.CampaignProgress{{Team: factory.Team{ID: 1, Name: "first-team"}, Status: "active", Done: 27, BacklogKnown: true}}
	m.receiveCampaigns(m.key("p", epoch)().(campaignResult), epoch)
	c.progress = []factory.CampaignProgress{{Team: factory.Team{ID: 2, Name: "second-team"}, Err: errors.New("summary timed out")}}
	m.receiveCampaigns(m.key("r", epoch)().(campaignResult), epoch)
	if v := m.view(); !strings.Contains(v, "second-team") || !strings.Contains(v, "summary timed out") || strings.Contains(v, "of 27 issues") {
		t.Errorf("the team that cannot be read is not in the list:\n%s", v)
	}
}

func TestCampaignPageGoldens(t *testing.T) {
	for _, size := range [][2]int{{120, 36}, {80, 24}, {48, 24}} {
		for name, s := range map[string]screen{
			fmt.Sprintf("campaign_page_tabs_%d", size[0]):        tabbed(campaignPageScreen(t, size[0], size[1]), 3),
			fmt.Sprintf("campaign_page_%d", size[0]):             campaignPageScreen(t, size[0], size[1]),
			fmt.Sprintf("campaign_page_needs_%d", size[0]):       needing(campaignPageScreen(t, size[0], size[1])),
			fmt.Sprintf("campaign_page_unseparated_%d", size[0]): unseparated(campaignPageScreen(t, size[0], size[1])),
		} {
			t.Run(name, func(t *testing.T) { assertGolden(t, name, render(s)) })
			for _, mode := range []string{"dark", "light"} {
				t.Run(name+"_"+mode, func(t *testing.T) {
					withColour(t, mode == "dark")
					assertColourGolden(t, name+"_"+mode, render(s))
				})
			}
		}
	}
}

// unseparated is the answer of a controller that cannot separate the deliveries
// before the start.
func unseparated(s screen) screen {
	s.campaigns.rows[0].SinceStart, s.campaigns.rows[0].SinceStartKnown = 0, false
	return s
}

// The pace counts the deliveries since the start. The page still shows all done.
func TestCampaignPageFinishDayCountsDeliveriesSinceStart(t *testing.T) {
	for since, want := range map[int]string{
		27: "At this pace: Sat 26 Dec",
		9:  "At this pace: Wed 30 Dec",
		5:  "At this pace: Tue 5 Jan",
		4:  "No date yet: fewer than 5 deliveries",
	} {
		s := campaignPageScreen(t, 100, 20)
		s.campaigns.rows[0].SinceStart = since
		if v := render(s); !strings.Contains(v, want) || !strings.Contains(v, "27 of 175 issues") {
			t.Errorf("%d since the start: want %q and 27 of 175:\n%s", since, want, v)
		}
	}
}

func TestCampaignPageShowsTheDeliveriesOfEachHour(t *testing.T) {
	for _, tc := range []struct {
		counts  []int
		atLeast bool
		want    string
	}{
		{[]int{0, 1, 4, 8}, false, "▁▂▅█   about 3 an hour"},
		{[]int{0, 0, 1}, false, "▁▁█   less than 1 an hour"},
		{[]int{0, 0}, false, "▁▁   none in the last 2 full hours"},
		{[]int{0}, false, "▁   none in the last full hour"},
		{[]int{2, 3}, true, "▆█   at least 2 an hour"},
		{[]int{0, 1}, true, "▁█   some delivery times are unknown"},
	} {
		s := campaignPageScreen(t, 120, 36)
		s.campaigns.rows[0].PerHour, s.campaigns.rows[0].PerHourAtLeast = tc.counts, tc.atLeast
		assertText(t, render(s), []string{"Delivered per hour  " + tc.want, "17 closed without delivery"}, nil)
	}
	// The counts end at the last full hour, so a newer delivery can stand beside "none".
	fresh := campaignPageScreen(t, 120, 36)
	fresh.campaigns.rows[0].PerHour = make([]int, 12)
	fresh.campaigns.rows[0].Delivered = []factory.Delivery{{Number: 5, Title: "Fresh", At: fresh.Now.Add(-5 * time.Minute)}}
	assertText(t, render(fresh), []string{"none in the last 12 full hours", "5 min  ✓ #5  Fresh"}, nil)
	// A narrow pane has the short name, so that the line stays whole.
	assertText(t, render(campaignPageScreen(t, 48, 40)), []string{"Per hour  ▃▃▅▅▁▇██▇▅▇▅   about 2 an hour"}, []string{"Delivered per"})
	// A 4.6 answer has no counts: the line has only the closed count.
	s := campaignPageScreen(t, 120, 36)
	s.campaigns.rows[0].PerHour = nil
	assertText(t, render(s), []string{"│ 17 closed without delivery, not counted"}, []string{"per hour", "an hour", "▁", "another factory"})
	s.campaigns.rows[0].Elsewhere = 24
	assertText(t, render(s), []string{"17 closed without delivery, not counted", "24 with another factory, not counted"}, nil)
}

func TestCampaignPageShowsTheLongestChain(t *testing.T) {
	v := render(campaignPageScreen(t, 120, 40))
	assertText(t, v, []string{"At this pace: Sat 26 Dec · 17 in a row", "Longest chain left", " 17 issues, one after another",
		"● #2632  [SI-A4a]", "│ #2635  [SI-A6]", "│ #2664  [SI-C10]", "+ 11 more", "Not started"}, []string{"#2670", "At least", "octo/app"})
	s := campaignPageScreen(t, 120, 40)
	s.campaigns.chains[0].Incomplete = true
	assertText(t, render(s), []string{"· at least 17 in a row", "At least 17 issues, one after another"}, nil)
	// A chain of one is no chain.
	s.campaigns.chains[0].Issues = s.campaigns.chains[0].Issues[:1]
	assertText(t, render(s), []string{"At this pace: Sat 26 Dec "}, []string{"in a row", "Longest chain"})
	// Without a date the chain forecasts nothing.
	s = campaignPageScreen(t, 120, 40)
	s.campaigns.rows[0].SinceStart = 4
	assertText(t, render(s), []string{"No date yet", "Longest chain left"}, []string{"in a row"})
	// Without Next and Not started the chain alone is the right column.
	s = campaignPageScreen(t, 120, 40)
	s.campaigns.rows[0].Next, s.campaigns.rows[0].NotStarted = nil, nil
	for line := range strings.SplitSeq(render(s), "\n") {
		if strings.Contains(line, "Longest chain") && !strings.Contains(line, "Under way") {
			t.Errorf("the chain is not beside the other column: %q", line)
		}
	}
	// In one column the chain comes after Next and before Just delivered.
	v = render(campaignPageScreen(t, 80, 60))
	next, chain, done := strings.Index(v, "╭ Next"), strings.Index(v, "╭ Longest chain left"), strings.Index(v, "╭ Just delivered")
	if next < 0 || chain < next || done < chain {
		t.Errorf("Next %d, chain %d, Just delivered %d:\n%s", next, chain, done, v)
	}
}

// With two repositories the pane follows the selected issue and names its repository.
func TestCampaignPageShowsTheChainOfTheSelectedRepository(t *testing.T) {
	s := campaignPageScreen(t, 120, 50)
	s.campaigns.chains = append(s.campaigns.chains, factory.Chain{Scope: 4, Repository: "octo/docs",
		Issues: []factory.ChainIssue{{Number: 90, Title: "Guide\x1b[2J one"}, {Number: 91, Title: "Guide two"}}})
	s.campaigns.work[0].GitHubOwner, s.campaigns.work[0].GitHubRepo = "Octo", "App"
	s.campaigns.work[1].GitHubOwner, s.campaigns.work[1].GitHubRepo = "octo", "docs"
	assertText(t, render(s), []string{"· 17 in a row", "17 issues, one after another", "in octo/app"}, []string{"#90", "octo/docs"})
	s.campaigns.selectKey("down")
	assertText(t, render(s), []string{"· 2 in a row", "2 issues, one after another", "in octo/docs", "#90  Guide one"}, []string{"● #2632", "in octo/app", "\x1b[2J"})
	// A Needs you row names the scope of its repository.
	needs := needing(s)
	needs.campaigns.sel = campaignSelection{}
	needs.campaigns.needs[0].Key = "work/4/2824"
	assertText(t, render(needs), []string{"in octo/docs"}, []string{"in octo/app"})
	// No issue of either repository is selected.
	s.campaigns.sel, s.campaigns.needs = campaignSelection{}, nil
	s.campaigns.work[0].GitHubRepo = "other"
	assertText(t, render(s), []string{"Longest chain left", "2 repositories: select an issue of one."}, []string{"in a row", "#90"})
}

// A failed read keeps the last chain and says so. A controller without the API
// has no chain and no message.
func TestCampaignPageKeepsTheChainOfAFailedRead(t *testing.T) {
	m, c := testModel(t, 0)
	m.client = &workLists{script: c}
	row := factory.CampaignProgress{Team: factory.Team{ID: 1}, ID: 7, Status: "active", Done: 27, BacklogKnown: true,
		InScope: 40, StartedAt: epoch.Add(-time.Hour), AsOf: epoch, SinceStart: 27, SinceStartKnown: true}
	now := epoch
	read := func(key string) string {
		c.progress = []factory.CampaignProgress{row}
		m.receiveCampaigns(m.key(key, now)().(campaignResult), now)
		return renderCampaigns(screen{Width: 120, Height: 30, Now: now.Add(time.Minute), campaigns: m.campaigns}, false)
	}
	c.chains = []factory.Chain{{Scope: 3, Repository: "octo/app", Issues: []factory.ChainIssue{{Number: 61, Title: "First"}, {Number: 62, Title: "Second"}}}}
	assertText(t, read("p"), []string{"2 issues, one after another", "2 in a row", "#62  Second"}, []string{"Could not read"})
	c.chains, c.chainErr = nil, errors.New("offline\x1b[2J")
	assertText(t, read("r"), []string{"Could not read the chain · read 1 min ago", "offline", "#62  Second"}, []string{"in a row", "\x1b[2J"})
	// The chain of one campaign is never shown for another.
	row.ID = 8
	assertText(t, read("r"), []string{"Could not read the chain"}, []string{"#62"})
	c.chainErr = nil
	assertText(t, read("r"), nil, []string{"Longest chain", "Could not read", "in a row"})
}

func TestCampaignPageDropsTheChainWithItsTab(t *testing.T) {
	m, _ := testModel(t, 0)
	s := tabbed(campaignPageScreen(t, 120, 40), 3)
	m.campaigns = s.campaigns
	m.showCampaign(1)
	if p := m.campaigns; p.offset != 1 || p.chains != nil || !p.chainRead.IsZero() {
		t.Errorf("tab %d keeps %d chains, read %v", p.offset, len(p.chains), p.chainRead)
	}
}

// The approved picture has no held items, so their line has its own golden.
func TestCampaignPageNamesTheItemsOutsideTheOtherGroups(t *testing.T) {
	s := campaignPageScreen(t, 48, 24)
	s.campaigns.rows[0].InScope += 3
	assertGolden(t, "campaign_page_held_48", render(s))
}

const unseparatedText = "No date: deliveries before the start are not separated"

func TestCampaignPageSaysWhyThereIsNoFinishDay(t *testing.T) {
	if v := render(campaignPageScreen(t, 100, 20)); !strings.Contains(v, "At this pace: Sat 26 Dec") {
		t.Fatalf("no finish day:\n%s", v)
	}
	nothingLeft := func(r *factory.CampaignProgress) { r.UnderWay, r.Queued, r.ToDo, r.InScope = 0, 0, 0, r.Done }
	for _, tc := range []struct {
		change func(*factory.CampaignProgress)
		want   string
	}{
		{func(r *factory.CampaignProgress) { r.SinceStart = 4 }, "No date yet: fewer than 5 deliveries"},
		{func(r *factory.CampaignProgress) { r.SinceStart = 0 }, "No date yet: fewer than 5 deliveries"},
		{func(r *factory.CampaignProgress) { r.SinceStartKnown = false }, unseparatedText},
		// Without the count, the total of done issues cannot stand in for it.
		{func(r *factory.CampaignProgress) { r.Done, r.SinceStartKnown = 4, false }, unseparatedText},
		{func(r *factory.CampaignProgress) { r.BacklogKnown, r.SinceStartKnown = false, false }, "No date: the backlog is unknown"},
		{func(r *factory.CampaignProgress) { r.BacklogStale, r.SinceStartKnown = true, false }, "No date: the backlog reading is old"},
		{func(r *factory.CampaignProgress) { nothingLeft(r); r.SinceStartKnown = false }, "No work remaining"},
		// A controller with no start also sends no count: the start is the reason.
		{func(r *factory.CampaignProgress) { r.StartedAt, r.SinceStartKnown = time.Time{}, false }, "No date: the start time is unknown"},
		{func(r *factory.CampaignProgress) { nothingLeft(r); r.BacklogKnown = false }, "No date: the backlog is unknown"},
		{func(r *factory.CampaignProgress) { r.BacklogStale = true }, "No date: the backlog reading is old"},
		{func(r *factory.CampaignProgress) { r.StartedAt = time.Time{} }, "No date: the start time is unknown"},
		{func(r *factory.CampaignProgress) { nothingLeft(r); r.Done, r.InScope = 0, 0 }, "No date: no issues in scope"},
		{nothingLeft, "No work remaining"},
		// Items that are in scope and in no group are still unfinished.
		{func(r *factory.CampaignProgress) { nothingLeft(r); r.InScope += 3; r.StartedAt = time.Time{} }, "No date: the start time is unknown"},
	} {
		s := campaignPageScreen(t, 100, 20)
		tc.change(&s.campaigns.rows[0])
		v := render(s)
		if !strings.Contains(v, tc.want) || strings.Contains(v, "At this pace") {
			t.Errorf("want %q and no day:\n%s", tc.want, v)
		}
		if tc.want != "No work remaining" && strings.Contains(v, "No work remaining") {
			t.Errorf("claimed no work remaining:\n%s", v)
		}
	}
}

func TestCampaignPageGroupsAddUpAndMissingFieldsStayHidden(t *testing.T) {
	for _, tc := range []struct {
		name        string
		change      func(*factory.CampaignProgress)
		want, avoid []string
	}{
		{"all groups", func(r *factory.CampaignProgress) { r.Attention, r.InScope = 2, 180 },
			// 27 + 5 + 2 + 11 + 132 + 3 = 180.
			[]string{"of 180 issues", "█ 27 delivered", "▓ 5 under way", "! 2 need attention", "▒ 11 queued", "░ 132 not started", "· 3 on hold, split or waiting", "17 closed without delivery, not counted"}, nil},
		{"older answer", func(r *factory.CampaignProgress) { r.Selector, r.InScope, r.Closed = "", 0, 0 },
			[]string{"of 175 issues", "active"}, []string{"closed without", "Milestone", "v4.7", "on hold", "need attention"}},
		{"unknown backlog", func(r *factory.CampaignProgress) { r.BacklogKnown, r.ToDo, r.InScope = false, 11, 0 },
			[]string{"27 done", "▒ 11 queued", "backlog unknown"}, []string{"%", "not started", "of 43"}},
		{"old backlog", func(r *factory.CampaignProgress) { r.BacklogStale = true },
			[]string{"15%", "backlog reading is old"}, nil},
	} {
		s := campaignPageScreen(t, 120, 20)
		tc.change(&s.campaigns.rows[0])
		v := render(s)
		for _, text := range tc.want {
			if !strings.Contains(v, text) {
				t.Errorf("%s: missing %q:\n%s", tc.name, text, v)
			}
		}
		for _, text := range tc.avoid {
			if strings.Contains(v, text) {
				t.Errorf("%s: unexpected %q:\n%s", tc.name, text, v)
			}
		}
	}
}

func TestCampaignPageFitsEverySizeAndNeutralizesText(t *testing.T) {
	hostile := "\x1b[2J\n\u202e" + strings.Repeat("界", 60)
	s := campaignPageScreen(t, 0, 0)
	s.Host, s.campaigns.name = hostile, hostile
	s.campaigns.team = 1
	s.campaigns.err = errors.New(hostile)
	s.campaigns.rows[0].Selector = "milestone:" + hostile
	s.campaigns.workErr = errors.New(hostile)
	s.campaigns.work[0].Title, s.campaigns.work[0].Owner, s.campaigns.work[0].Reason, s.campaigns.work[0].Waiting = hostile, hostile, "", hostile
	s.campaigns.rows[0].Next[0].Title = hostile
	s.campaigns.needs = []factory.InboxRow{{IssueNumber: 1, Title: hostile, Detail: hostile}}
	s.campaigns.needsErr = errors.New(hostile)
	s.campaigns.rows[0].Delivered[0].Title = hostile
	s.campaigns.rows[0].NotStarted[0].Area = hostile
	for w := 20; w <= 200; w++ {
		for h := 5; h <= 60; h++ {
			s.Width, s.Height = w, h
			v := render(s)
			if strings.ContainsAny(v, "\x1b\u202e") || strings.Count(v, "\n") >= h {
				t.Fatalf("invalid frame at %dx%d: %q", w, h, v)
			}
			for line := range strings.SplitSeq(v, "\n") {
				if lipgloss.Width(line) > w {
					t.Fatalf("line overflow at %dx%d: %q", w, h, line)
				}
			}
		}
	}
}

func TestCampaignPageKeepsTheLastReadingWhenTheSummaryReadFails(t *testing.T) {
	m, c := testModel(t, 0)
	good := factory.CampaignProgress{Team: factory.Team{ID: 1, Name: "release-team"}, Status: "active", Done: 27, BacklogKnown: true}
	c.progress = []factory.CampaignProgress{good}
	m.receiveCampaigns(m.key("p", epoch)().(campaignResult), epoch)
	c.progress = []factory.CampaignProgress{{Team: good.Team, Err: errors.New("summary timed out")}}
	m.receiveCampaigns(m.key("r", epoch)().(campaignResult), epoch.Add(time.Minute))
	v := renderCampaigns(screen{Width: 100, Height: 20, Now: epoch.Add(2 * time.Minute), campaigns: m.campaigns}, false)
	for _, want := range []string{"Cached · read 2 min ago", "Refresh failed: summary timed out", "of 27 issues"} {
		if !strings.Contains(v, want) {
			t.Errorf("missing %q:\n%s", want, v)
		}
	}
}

// A null total says the controller cannot count it. An older answer has no total.
func TestCampaignPageShowsNoTotalThatTheControllerCannotCount(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	for total, known := range map[string]bool{`"in_scope_count":null,`: false, "": true} {
		server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Path != "/api/v1/agent-teams/presets/1/summary" {
				http.NotFound(w, r)
				return
			}
			io.WriteString(w, `{"preset_id":1,"campaign":{"campaign_status":"active",`+total+`"done_count":27,"under_way_count":0,"attention_count":0,"queued_count":0,"not_started_count":0,"backlog_state":"available"}}`)
		}))
		defer server.Close()
		c, err := factory.New(server.URL)
		if err != nil {
			t.Fatal(err)
		}
		rows, err := c.Campaigns(t.Context(), 1)
		if err != nil || len(rows) != 1 || rows[0].Err != nil {
			t.Fatalf("Campaigns: %+v, %v", rows, err)
		}
		v := render(screen{Width: 100, Height: 20, Now: epoch, campaigns: &campaignPanel{rows: rows, lastGood: epoch}})
		for _, claim := range []string{"100%", "No work remaining"} {
			if strings.Contains(v, claim) != known {
				t.Errorf("total %q: %q shown is not %v:\n%s", total, claim, known, v)
			}
		}
	}
}

// The campaign count can have attention items while the reader's own Inbox is empty.
func TestCampaignPageWordsAttentionAsTheStateOfTheItems(t *testing.T) {
	for _, tc := range []struct {
		count int
		want  string
	}{{1, "! 1 needs attention"}, {3, "! 3 need attention"}} {
		s := campaignPageScreen(t, 48, 60)
		s.campaigns.rows[0].Attention = tc.count
		assertText(t, render(s), []string{tc.want}, []string{"need you", "needs you", "Needs you"})
	}
}

func TestCampaignPageDropsAVersionFromAGroupNameThatStaysUnique(t *testing.T) {
	s := campaignPageScreen(t, 48, 60)
	s.campaigns.chains = nil
	s.campaigns.rows[0].NotStarted = []factory.AreaCount{
		{Area: "v47-core", Count: 90}, {Area: "v47-api", Count: 80}, {Area: "v48-api", Count: 70},
		{Area: "v47-docs", Count: 60}, {Area: "docs", Count: 50}, {Area: "v47-", Count: 40},
		{Area: "v4.7-web", Count: 30}, {Area: "v1-v2-db", Count: 20}, {Area: "v2-db", Count: 10},
		{Area: "preview-v47-x", Count: 9},
	}
	_, pane, _ := strings.Cut(ansi.Strip(render(s)), "Not started · ")
	var got []string
	for _, line := range strings.Split(pane, "\n") {
		if f := strings.Fields(strings.Trim(line, "│┃ ")); len(f) == 3 && strings.HasPrefix(f[2], "█") {
			got = append(got, f[0]+" "+f[1])
		}
	}
	want := []string{"core 90", "v47-api 80", "v48-api 70", "v47-docs 60", "docs 50", "v47- 40",
		"web 30", "v1-v2-db 20", "db 10", "preview-v47-x 9"}
	if !slices.Equal(got, want) {
		t.Fatalf("got %q, want %q:\n%s", got, want, pane)
	}
}
