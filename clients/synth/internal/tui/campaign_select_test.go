package tui

import (
	"errors"
	"fmt"
	"strings"
	"testing"

	"charm.land/lipgloss/v2"

	"synth.local/client/internal/factory"
)

// chosen is the title of the focused pane and the text of its marked row.
func chosen(v string) string {
	pane, row := "", ""
	for line := range strings.SplitSeq(v, "\n") {
		if _, after, ok := strings.Cut(line, "▶ "); ok {
			pane, _, _ = strings.Cut(after, " ·")
			pane, _, _ = strings.Cut(pane, " ━") // a title without a count
		}
		if _, after, ok := strings.Cut(line, "┃>"); ok {
			row = after
		}
	}
	return pane + ": " + row
}

func wantChosen(t *testing.T, step, v, pane, row string) {
	t.Helper()
	if got := chosen(v); !strings.HasPrefix(got, pane+": ") || !strings.Contains(got, row) {
		t.Fatalf("%s: chosen %q, want %s with %q:\n%s", step, got, pane, row, v)
	}
}

func needRow(issue int64, title string) factory.InboxRow {
	return factory.InboxRow{IssueNumber: issue, Title: title, Key: title}
}

func activePage(issues ...int64) factory.Page {
	page := factory.Page{Total: len(issues)}
	for _, n := range issues {
		page.Items = append(page.Items, factory.Work{IssueNumber: n, Title: fmt.Sprintf("Build %d", n), Category: "active"})
	}
	return page
}

// selectablePage is an open campaign page with rows in the three lists. One Needs you row names no issue.
func selectablePage(t *testing.T) (*model, *workLists, func()) {
	t.Helper()
	m, c := testModel(t, 0)
	m.width, m.height = 80, 40
	lists := &workLists{script: c, pages: map[string]factory.Page{"active": activePage(11, 12)},
		inbox: factory.Inbox{Rows: []factory.InboxRow{needRow(5, "First need"), {SlotID: 2, Title: "Waiting for input"}, needRow(6, "Second need")}}}
	m.client = lists
	c.progress = []factory.CampaignProgress{{Team: factory.Team{ID: 1}, ID: 10, Status: "active", Done: 1, BacklogKnown: true,
		Next: []factory.QueuedIssue{{Position: 1, Number: 21, Title: "Waits 21"}, {Position: 2, Title: "No issue"}, {Position: 3, Number: 23, Title: "Waits 23"}}}}
	m.receiveCampaigns(m.key("p", epoch)().(campaignResult), epoch)
	return m, lists, func() { m.receiveCampaigns(m.key("r", epoch)().(campaignResult), epoch) }
}

func TestCampaignPageSelectionKeys(t *testing.T) {
	m, _, _ := selectablePage(t)
	wantChosen(t, "open", m.view(), "Needs you", "First need")
	assertText(t, m.view(), []string{"Waiting for input", "No issue", "↑/↓ select  Tab pane  Enter open  i issue  L agent  r reload  ? help  Esc back"}, nil)
	for i, step := range []struct{ key, pane, row string }{
		{"down", "Needs you", "Second need"}, // the row without an issue is skipped
		{"down", "Needs you", "Second need"},
		{"k", "Needs you", "First need"},
		{"up", "Needs you", "First need"},
		{"j", "Needs you", "Second need"},
		{"tab", "Under way", "Build 11"},
		{"down", "Under way", "Build 12"},
		{"tab", "Next", "Waits 21"},
		{"j", "Next", "Waits 23"},
		{"tab", "Needs you", "Second need"}, // each list keeps its row
		{"shift+tab", "Next", "Waits 23"},
		{"shift+tab", "Under way", "Build 12"},
	} {
		m.key(step.key, epoch)
		wantChosen(t, fmt.Sprintf("step %d %s", i, step.key), m.view(), step.pane, step.row)
	}
}

func TestCampaignPageRefreshKeepsThePaneAndTheIssue(t *testing.T) {
	m, lists, refresh := selectablePage(t)
	m.key("tab", epoch)
	m.key("down", epoch)
	read := func(step, pane, row string, issues ...int64) {
		t.Helper()
		lists.pages["active"] = activePage(issues...)
		refresh()
		wantChosen(t, step, m.view(), pane, row)
	}
	read("moved down", "Under way", "Build 12", 13, 14, 12)
	read("added after", "Under way", "Build 12", 13, 12, 15)
	read("left: the row at its place", "Under way", "Build 15", 13, 15)
	read("the new row is kept when it moves", "Under way", "Build 15", 15, 13)
	read("moved again", "Under way", "Build 15", 13, 15)
	read("the list is gone", "Needs you", "First need")
	read("the list is back", "Under way", "Build 15", 13, 15)
	// A choice made while the list is gone stays when it returns.
	read("gone again", "Needs you", "First need")
	m.key("down", epoch)
	read("back after a choice", "Needs you", "Second need", 13, 15)
	// A failed read keeps the rows and the selection.
	lists.err, lists.inboxErr = errors.New("offline"), errors.New("offline")
	refresh()
	wantChosen(t, "failed read", m.view(), "Needs you", "Second need")
	// Two rows of one issue stay apart. A row that changes its kind keeps the issue.
	lists.err, lists.inboxErr = nil, nil
	for _, step := range []struct {
		row  string
		rows []factory.InboxRow
	}{
		{"Also five", []factory.InboxRow{needRow(5, "First need"), needRow(5, "Also five")}},
		{"Also five", []factory.InboxRow{needRow(5, "New five"), needRow(5, "First need"), needRow(5, "Also five")}},
		{"Merge five", []factory.InboxRow{needRow(5, "Merge five"), needRow(8, "Other")}},
	} {
		lists.inbox.Rows = step.rows
		refresh()
		wantChosen(t, step.row, m.view(), "Needs you", step.row)
	}
}

// An issue number is unique only in one repository.
func TestCampaignPageTellsEqualIssueNumbersApart(t *testing.T) {
	m, lists, refresh := selectablePage(t)
	work := func(repo string, n int64, title string) factory.Work {
		return factory.Work{GitHubOwner: "acme", GitHubRepo: repo, IssueNumber: n, Title: title, Category: "active"}
	}
	a, b, c := work("one", 11, "First A"), work("two", 11, "Second A"), work("one", 12, "Third")
	read := func(want string, items ...factory.Work) {
		t.Helper()
		lists.pages["active"] = factory.Page{Total: len(items), Items: items}
		refresh()
		wantChosen(t, want, m.view(), "Under way", want)
	}
	press := func(pane, key, want string) {
		t.Helper()
		m.key(key, epoch)
		wantChosen(t, key+" to "+want, m.view(), pane, want)
	}
	m.key("tab", epoch)
	read("First A", a, b, c)
	press("Under way", "down", "Second A")
	press("Under way", "down", "Third")
	press("Under way", "up", "Second A")
	read("Second A", c, b, a)
	// The row left: the same number of another repository is not it.
	read("Third", a, c)
	// An item that both reads return is two equal rows. Movement passes them.
	press("Under way", "up", "First A")
	read("First A", a, work("one", 11, "First A again"), c)
	press("Under way", "down", "First A again")
	press("Under way", "down", "Third")

	queued := func(repo string, number int64, title string) factory.QueuedIssue {
		return factory.QueuedIssue{Repository: repo, Number: number, Title: title}
	}
	next := func(want string, rows ...factory.QueuedIssue) {
		t.Helper()
		lists.progress[0].Next = rows
		refresh()
		wantChosen(t, want, m.view(), "Next", want)
	}
	waitA, waitB := queued("acme/one", 31, "Waits A"), queued("acme/two", 31, "Waits B")
	waitC, waitD := queued("acme/one", 32, "Waits C"), queued("acme/one", 33, "Waits D")
	lists.progress[0].Next = []factory.QueuedIssue{waitA, waitB, waitC}
	refresh()
	m.key("tab", epoch) // to Next
	for _, step := range [][2]string{{"down", "Waits B"}, {"down", "Waits C"}, {"up", "Waits B"}} {
		press("Next", step[0], step[1])
	}
	next("Waits B", waitC, waitD, waitA, waitB)
	// The row left: the same number of another repository is not it.
	next("Waits D", waitC, waitA, waitD)

	// An answer can omit the repository. A number that two rows have then names
	// neither of them: the place stays.
	oldA, oldB := queued("", 31, "Old A"), queued("", 31, "Old B")
	oldC := queued("", 32, "Old C")
	next("Old C", oldA, oldB, oldC)
	press("Next", "up", "Old B")
	next("Old D", oldC, queued("", 33, "Old D"), oldA, oldB)

	// A Needs you row that changes its kind stays with the repository of its scope.
	need := func(scope int, kind, title string) factory.InboxRow {
		return factory.InboxRow{IssueNumber: 5, Title: title, Key: fmt.Sprintf("1/%d/0/5/0/%s", scope, kind)}
	}
	lists.inbox.Rows = []factory.InboxRow{need(1, "review", "Review one"), need(2, "review", "Review two")}
	refresh()
	m.key("tab", epoch) // to Needs you
	press("Needs you", "down", "Review two")
	lists.inbox.Rows = []factory.InboxRow{need(2, "merge", "Merge two"), need(1, "review", "Review one")}
	refresh()
	wantChosen(t, "another kind", m.view(), "Needs you", "Merge two")
}

func TestCampaignPageRefreshKeepsASelectionThatNoKeyMade(t *testing.T) {
	m, lists, refresh := selectablePage(t)
	needs := lists.inbox
	lists.inbox = factory.Inbox{Rows: []factory.InboxRow{needRow(7, "New need"), needRow(5, "First need")}}
	refresh()
	wantChosen(t, "a row added above", m.view(), "Needs you", "First need")
	// The pane of the first reading stays when a list before it gets rows.
	m.key("esc", epoch)
	lists.inbox = factory.Inbox{}
	m.receiveCampaigns(m.key("p", epoch)().(campaignResult), epoch)
	lists.inbox, lists.pages["active"] = needs, activePage(13, 11, 12)
	refresh()
	wantChosen(t, "Needs you arrives", m.view(), "Under way", "Build 11")
}

func TestCampaignPageSwitchStartsANewSelection(t *testing.T) {
	m, lists, refresh := selectablePage(t)
	for _, key := range []string{"tab", "down", "tab", "down"} {
		m.key(key, epoch)
	}
	other := factory.CampaignProgress{Team: factory.Team{ID: 2}, ID: 20, Status: "active", BacklogKnown: true,
		Next: []factory.QueuedIssue{{Position: 1, Number: 31, Title: "Waits 31"}, {Position: 2, Number: 32, Title: "Waits 32"}}}
	lists.progress = append(lists.progress, other)
	m.receiveCampaigns(m.key("r", epoch)().(campaignResult), epoch)
	lists.inbox = factory.Inbox{}
	read := m.key("right", epoch)
	// A key during the read is a choice of the new campaign, which the answer keeps.
	wantChosen(t, "reading", m.view(), "Next", "Waits 31")
	m.key("down", epoch)
	m.receiveCampaigns(read().(campaignResult), epoch)
	wantChosen(t, "read", m.view(), "Next", "Waits 32")
	m.receiveCampaigns(m.key("left", epoch)().(campaignResult), epoch)
	wantChosen(t, "back", m.view(), "Under way", "Build 11")
	// So does a new campaign of the team that a refresh finds.
	m.key("down", epoch)
	lists.progress[0].ID = 11
	refresh()
	wantChosen(t, "new campaign", m.view(), "Under way", "Build 11")
}

func chainOn(scope int64, repo string, numbers ...int64) factory.Chain {
	chain := factory.Chain{Scope: scope, Repository: repo}
	for _, n := range numbers {
		chain.Issues = append(chain.Issues, factory.ChainIssue{Number: n, Title: fmt.Sprintf("Link %d", n)})
	}
	return chain
}

func TestCampaignPageSelectsTheLongestChain(t *testing.T) {
	m, lists, refresh := selectablePage(t)
	read := func(step, pane, row string, numbers ...int64) {
		t.Helper()
		lists.chains = []factory.Chain{chainOn(3, "octo/app", numbers...)}
		refresh()
		wantChosen(t, step, m.view(), pane, row)
	}
	press := func(key, pane, row string) {
		t.Helper()
		m.key(key, epoch)
		wantChosen(t, key+" to "+row, m.view(), pane, row)
	}
	read("arrived", "Needs you", "First need", 61, 62, 63)
	press("shift+tab", "Longest chain left", "Link 61")
	press("down", "Longest chain left", "Link 62")
	read("moved", "Longest chain left", "Link 62", 60, 61, 62, 63)
	read("left: the row at its place", "Longest chain left", "Link 63", 60, 61, 63)
	read("a chain of one is no list", "Needs you", "First need", 63)
	read("the list is back", "Longest chain left", "Link 63", 60, 61, 63)
	press("tab", "Needs you", "First need")
	press("shift+tab", "Longest chain left", "Link 63")
}

// The chain that has the focus never changes to the chain of another repository.
func TestCampaignPageKeepsTheSelectedChainOfItsRepository(t *testing.T) {
	m, lists, refresh := selectablePage(t)
	need := func(scope int, title string) factory.InboxRow {
		return factory.InboxRow{IssueNumber: int64(scope), Title: title, Key: fmt.Sprintf("1/%d/0/%d/0/review", scope, scope)}
	}
	app, docs := chainOn(3, "octo/app", 61, 62), chainOn(4, "octo/docs", 71, 72)
	read := func(step, pane, row string, chains ...factory.Chain) {
		t.Helper()
		lists.chains = chains
		refresh()
		wantChosen(t, step, m.view(), pane, row)
	}
	press := func(key, pane, row string) {
		t.Helper()
		m.key(key, epoch)
		wantChosen(t, key+" to "+row, m.view(), pane, row)
	}
	lists.inbox.Rows = []factory.InboxRow{need(3, "App need"), need(4, "Docs need")}
	read("arrived", "Needs you", "App need", app, docs)
	press("down", "Needs you", "Docs need")
	press("shift+tab", "Longest chain left", "Link 71")
	press("down", "Longest chain left", "Link 72")
	lists.inbox.Rows = []factory.InboxRow{need(3, "App need")}
	read("the row of its repository left", "Longest chain left", "Link 72", app, docs)
	read("its chain left", "Needs you", "App need", app, chainOn(4, "octo/docs", 72))
	assertText(t, m.view(), []string{"Longest chain left", "in octo/app"}, []string{"Link 72"})
	read("its chain is back", "Longest chain left", "Link 72", app, docs)
	read("gone again", "Needs you", "App need", app, chainOn(4, "octo/docs", 72))
	press("shift+tab", "Longest chain left", "Link 61") // the chain that shows can be selected
}

func TestCampaignPageWithoutIssueRowsHasNoSelection(t *testing.T) {
	m, c := testModel(t, 0)
	m.width, m.height = 80, 30
	m.client = &workLists{script: c, inbox: factory.Inbox{Rows: []factory.InboxRow{{SlotID: 2, Title: "Waiting for input"}}}}
	c.progress = []factory.CampaignProgress{{Team: factory.Team{ID: 1}, ID: 10, Status: "active", BacklogKnown: true, Next: []factory.QueuedIssue{}}}
	m.receiveCampaigns(m.key("p", epoch)().(campaignResult), epoch)
	before := m.view()
	assertText(t, before, []string{"Waiting for input", "Nothing is queued.", "r reload  ? help  Esc back"}, []string{"▶", "┃", "select", "Tab pane"})
	for _, key := range []string{"tab", "shift+tab", "up", "down", "j", "k"} {
		m.key(key, epoch)
	}
	if m.view() != before {
		t.Errorf("a selection key changed a page with nothing to select:\n%s", m.view())
	}
}

func TestCampaignPageScrollsToTheSelectedRow(t *testing.T) {
	for _, width := range []int{48, 80, 120} {
		s := campaignPageScreen(t, width, 18)
		m, _ := testModel(t, 0)
		m.campaigns = s.campaigns
		m.campaigns.rows[0].Delivered, m.campaigns.rows[0].NotStarted = nil, nil
		m.campaigns.rows[0].ID = 0 // Next is the only list
		for step := range 10 {
			m.key("down", epoch)
			wantChosen(t, fmt.Sprintf("width %d, down %d", width, step+1), render(s), "Next", fmt.Sprintf("#%d", 2634+3*(step+1)))
		}
		assertText(t, render(s), []string{" more"}, []string{"#2634"})
		for range 10 {
			m.key("up", epoch)
		}
		wantChosen(t, "back at the top", render(s), "Next", "#2634")
	}
}

// A small terminal keeps the order of the panes until a selection key asks for one.
func TestCampaignPageKeepsTheSelectedRowOnASmallTerminal(t *testing.T) {
	for _, size := range [][2]int{{48, 20}, {80, 18}, {120, 17}} {
		s := needing(campaignPageScreen(t, size[0], size[1]))
		m, _ := testModel(t, 0)
		m.campaigns = s.campaigns
		assertText(t, render(s), []string{"╭ Progress"}, []string{"#2634"})
		m.key("shift+tab", epoch) // from Needs you to the chain
		m.key("shift+tab", epoch) // and to Next
		got := render(s)
		wantChosen(t, fmt.Sprint(size), got, "Next", "#2634")
		assertText(t, got, []string{"Needs you · 3", "╭ Progress"}, nil)
		lines := strings.Split(got, "\n")
		if len(lines) != size[1] || !strings.HasSuffix(lines[len(lines)-1], "Esc back") {
			t.Errorf("%v: %d lines, footer %q", size, len(lines), lines[len(lines)-1])
		}
		for _, line := range lines {
			if lipgloss.Width(line) > size[0] {
				t.Errorf("%v: overflow %q", size, line)
			}
		}
	}
}

// The selected row is on the screen at every height that has room for one pane row.
func TestCampaignPageShowsTheSelectedRowAtEveryHeight(t *testing.T) {
	for _, width := range []int{48, 80, 120} {
		for height := 6; height <= 30; height++ {
			s := needing(campaignPageScreen(t, width, height))
			if height%2 == 1 {
				s.campaigns.chainErr = errors.New("offline") // two more notes above the chain
			}
			m, _ := testModel(t, 0)
			m.campaigns = s.campaigns
			wantChosen(t, fmt.Sprintf("open %dx%d", width, height), render(s), "Needs you", "#2824")
			if height < 7 {
				continue
			}
			for _, step := range []struct {
				key, pane, row string
				presses        int
			}{{"tab", "Under way", "B1", 1}, {"tab", "Next", "#2634", 1}, {"tab", "Longest chain left", "#2632", 1}, {"down", "Longest chain left", "#2671", 7}} {
				for range step.presses {
					m.key(step.key, epoch)
				}
				wantChosen(t, fmt.Sprintf("%s %dx%d", step.pane, width, height), render(s), step.pane, step.row)
			}
		}
	}
}

func TestCampaignPageSelectionAndTabsShowHostileTextAsPlain(t *testing.T) {
	const bad = "\x1b[31mred\x1b]0;title\a\nnext\r"
	s := tabbed(needing(campaignPageScreen(t, 80, 30)), 3)
	s.campaigns.rows[1].Team.Name, s.campaigns.rows[1].Selector = bad, "milestone:"+bad
	s.campaigns.rows[2] = factory.CampaignProgress{Team: factory.Team{ID: 3, Name: bad}, Err: errors.New(bad)}
	s.campaigns.needs[0].Title = bad
	for _, width := range []int{48, 80} {
		s.Width = width
		for current := range 3 {
			s.campaigns.offset = current
			for _, line := range strings.Split(render(s), "\n") {
				if strings.ContainsAny(line, "\x1b\a\r") || lipgloss.Width(line) > width {
					t.Fatalf("tab %d at %d: %q", current+1, width, line)
				}
			}
		}
	}
	// The count of a tab that is not current has the tone of Needs you.
	withColour(t, true)
	s = tabbed(campaignPageScreen(t, 120, 30), 3)
	if got := tabLine(true, s.campaigns.rows, 0, 120); !strings.Contains(got, alert.Render("! 1")) {
		t.Errorf("tab count without the alert tone: %q", got)
	}
}
