package tui

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	tea "charm.land/bubbletea/v2"
	"github.com/charmbracelet/x/ansi"

	"synth.local/client/internal/factory"
)

// openScript adds the reads that opening a row can ask for.
type openScript struct {
	*workLists
	details           map[int64]factory.Work
	repos             []factory.SupervisorRepository
	showErr, reposErr error
}

func (o *openScript) Show(ctx context.Context, id int64) (factory.Detail, error) {
	o.lastCtx = ctx
	return factory.Detail{Work: o.details[id]}, o.showErr
}

func (o *openScript) SupervisorRepositories(context.Context, int64) ([]factory.SupervisorRepository, error) {
	return o.repos, o.reposErr
}

func openWorkOf(id, issue, pr, slot int64, repo string) factory.Work {
	return factory.Work{ID: id, TeamID: 1, OwnerSlotID: slot, GitHubOwner: "acme", GitHubRepo: repo, IssueNumber: issue, PR: pr, Category: "active", Title: "Item"}
}

// openPage is a campaign page whose rows have, and lack, each target. It returns
// the URLs that the browser got.
func openPage(t *testing.T, follow int64) (*model, *openScript, func() string) {
	t.Helper()
	if runtime.GOOS != "linux" && runtime.GOOS != "darwin" {
		t.Skip("uses a POSIX desktop opener fixture")
	}
	dir, name := t.TempDir(), "xdg-open"
	if runtime.GOOS == "darwin" {
		name = "open"
	}
	log := filepath.Join(dir, "urls")
	t.Setenv("URL_LOG", log)
	t.Setenv("PATH", dir)
	if err := os.WriteFile(filepath.Join(dir, name), []byte("#!/bin/sh\nprintf '%s\\n' \"$1\" >>\"$URL_LOG\"\n"), 0700); err != nil {
		t.Fatal(err)
	}
	m, c := testModel(t, follow)
	m.width, m.height, m.github = 80, 40, &fakeGitHub{}
	build, bare := openWorkOf(111, 11, 91, 2, "app"), openWorkOf(112, 12, 0, 0, "app")
	build.Title, bare.Title = "Build 11", "Build 12"
	o := &openScript{
		workLists: &workLists{script: c, pages: map[string]factory.Page{"active": {Total: 2, Items: []factory.Work{build, bare}}},
			inbox: factory.Inbox{Rows: []factory.InboxRow{
				{TeamID: 1, WorkID: 105, IssueNumber: 5, Title: "First need", Key: "1/7/105/5/0/review_pr"},
				{TeamID: 1, IssueNumber: 6, Title: "Decide six", Key: "1/7/0/6/0/pilot_decision"},
			}}},
		details: map[int64]factory.Work{105: openWorkOf(105, 5, 55, 3, "web")},
		repos:   []factory.SupervisorRepository{{ID: 7, Name: "acme/docs"}},
	}
	m.client = o
	c.searchMatches = []factory.Work{openWorkOf(131, 21, 0, 0, "other"), openWorkOf(121, 21, 61, 4, "app"), openWorkOf(141, 21, 0, 0, "app")}
	c.searchMatches[2].TeamID = 2 // another team's item for the same issue
	c.chains = []factory.Chain{chainOn(7, "acme/app", 22, 21)}
	c.progress = []factory.CampaignProgress{{Team: factory.Team{ID: 1}, ID: 10, Status: "active", Done: 1, BacklogKnown: true, Next: []factory.QueuedIssue{
		{Number: 21, Repository: "acme/app", Title: "Waits 21"},
		{Number: 22, Repository: "acme/app", Title: "Waits 22"},
		{Number: 23, Title: "Waits 23"},
	}}}
	m.receiveCampaigns(m.key("p", epoch)().(campaignResult), epoch)
	return m, o, func() string {
		data, _ := os.ReadFile(log)
		_ = os.Remove(log)
		return string(data)
	}
}

// pressOpen presses keys, and delivers what a key read or ran.
func pressOpen(m *model, keys ...string) {
	for _, key := range keys {
		for cmd := m.key(key, epoch); cmd != nil; {
			msg := cmd()
			cmd = nil
			switch msg := msg.(type) {
			case campaignFound:
				cmd = m.receiveFound(msg, epoch)
			case issueLinkNotice:
				m.Update(msg)
			}
		}
	}
}

// The keys that move from the first row to the row of each list.
var openRows = map[string][]string{
	"need": nil, "undecided": {"down"},
	"build": {"tab"}, "bare": {"tab", "down"},
	"queued": {"tab", "tab"}, "unworked": {"tab", "tab", "down"}, "unnamed": {"tab", "tab", "down", "down"},
	"chain": {"tab", "tab", "tab", "down"},
}

func TestCampaignPageOpensTheSelectedRowAndComesBack(t *testing.T) {
	const site = "https://github.com/acme/"
	for _, tc := range []struct {
		row       string
		work      int64
		issue, pr string
	}{
		{"need", 105, "web/issues/5", "web"},
		{"build", 111, "app/issues/11", "app"},
		{"queued", 121, "app/issues/21", "app"},
		{"chain", 121, "app/issues/21", "app"},
	} {
		for _, key := range []string{"enter", "D", "L", "i", "o"} {
			t.Run(tc.row+" "+key, func(t *testing.T) {
				m, _, urls := openPage(t, 0)
				pressOpen(m, openRows[tc.row]...)
				before, panes, selected := chosen(m.view()), m.panes, m.selected
				pressOpen(m, key)
				switch key {
				case "o":
					if got := urls(); got != site+tc.issue+"\n" {
						t.Fatalf("browser got %q", got)
					}
				case "i":
					if m.issue == nil || !strings.HasSuffix(tc.issue, fmt.Sprintf("%s/issues/%d", m.issue.work.GitHubRepo, m.issue.work.IssueNumber)) {
						t.Fatalf("no reader for %s:\n%s", tc.issue, m.view())
					}
					pressOpen(m, "esc")
				default:
					pane := map[string]paneKind{"enter": paneDetails, "D": panePR, "L": paneAgent}[key]
					if m.campaigns != nil || m.selected.work.ID != tc.work || !m.panes.open[pane] || m.panes.focus != int(pane) {
						t.Fatalf("work %d, panes %+v:\n%s", m.selected.work.ID, m.panes, m.view())
					}
					pressOpen(m, "esc")
				}
				if m.campaigns == nil || m.issue != nil || chosen(m.view()) != before {
					t.Fatalf("came back to %q, want %q:\n%s", chosen(m.view()), before, m.view())
				}
				if m.panes != panes || m.selected != selected {
					t.Fatalf("board not restored: %+v %+v", m.panes, m.selected.work)
				}
			})
		}
	}
}

func TestCampaignPageSaysWhichTargetIsMissing(t *testing.T) {
	const noItem, noRepo = "No work item for this issue", "The repository of this issue is not known"
	for _, tc := range []struct {
		row, keys, note string
		change          func(*openScript)
	}{
		{"bare", "D", "No pull request for this item", nil},
		{"bare", "L", "No agent for this item", nil},
		{"unworked", "enter D L", noItem, nil},
		{"undecided", "enter D L", noItem, nil},
		{"unnamed", "enter D L i o", noRepo, nil},
		{"undecided", "i o", noRepo, func(o *openScript) { o.repos[0].ID = 8 }},
		{"undecided", "i o", noRepo, func(o *openScript) { o.repos[0].Name = "docs" }},
		{"undecided", "i o", "Read failed: sign in first", func(o *openScript) { o.reposErr = errors.New("sign in first") }},
		{"need", "enter D L i o", "Read failed: go ne", func(o *openScript) { o.showErr = errors.New("go\x1b[2J\u202ene") }},
		{"need", "enter D L i o", "The work item does not match this row", func(o *openScript) { o.details[105] = openWorkOf(105, 9, 55, 3, "web") }},
		{"need", "o", "The work item does not match this row", func(o *openScript) { w := o.details[105]; w.TeamID = 2; o.details[105] = w }},
		{"queued", "enter D L", "Several work items match · use / on the board", func(o *openScript) { o.searchMatches[0].GitHubRepo = "APP" }},
	} {
		for _, key := range strings.Fields(tc.keys) {
			t.Run(tc.row+" "+key+" "+tc.note, func(t *testing.T) {
				m, o, urls := openPage(t, 0)
				if tc.change != nil {
					tc.change(o)
				}
				pressOpen(m, openRows[tc.row]...)
				before := chosen(m.view())
				pressOpen(m, key)
				if got := urls(); m.campaigns == nil || m.issue != nil || got != "" || chosen(m.view()) != before {
					t.Fatalf("the page did not stay, browser %q:\n%s", got, m.view())
				}
				assertText(t, m.view(), []string{tc.note + "  Esc back"}, []string{"r reload"})
				pressOpen(m, "r")
				assertText(t, m.view(), []string{"r reload"}, []string{tc.note})
			})
		}
	}
	// A browser that does not start says so on the page.
	m, _, _ := openPage(t, 0)
	t.Setenv("PATH", t.TempDir())
	pressOpen(m, "tab", "o")
	assertText(t, m.view(), []string{"Browser unavailable: https://github.com/acme/app/issues/11  Esc back"}, nil)
	// An issue without a work item still opens as an issue.
	m, _, urls := openPage(t, 0)
	pressOpen(m, "down", "o")
	pressOpen(m, "tab", "tab", "down", "o")
	if got := urls(); got != "https://github.com/acme/docs/issues/6\nhttps://github.com/acme/app/issues/22\n" {
		t.Fatalf("browser got %q", got)
	}
}

func TestCampaignPageDropsTheAnswerOfASupersededKey(t *testing.T) {
	for _, then := range [][]string{nil, {"down"}, {"r"}, {"?"}, {"esc"}, {"esc", "p"}} {
		m, o, _ := openPage(t, 0)
		late := m.key("enter", epoch)
		for _, key := range then {
			m.key(key, epoch)
		}
		panel := m.campaigns
		m.Update(late())
		if opened := m.campaigns != panel && m.panes.open[paneDetails]; opened != (then == nil) || o.lastCtx.Err() == nil {
			t.Fatalf("after %v: opened %t:\n%s", then, opened, m.view())
		}
	}
}

func TestCampaignPageReturnsFromAChangedBoard(t *testing.T) {
	m, _, _ := openPage(t, 0)
	pressOpen(m, "esc", "L", "tab", "f") // the board had an Agent pane that filled the screen
	board := m.panes
	m.receiveCampaigns(m.key("p", epoch)().(campaignResult), epoch)
	// Closing Details returns, as Esc does, and puts the board back.
	for _, closing := range []string{"d", "enter"} {
		pressOpen(m, "tab", "D", closing)
		if m.campaigns == nil || m.panes != board || len(m.returns) != 0 {
			t.Fatalf("%s: panes %+v, want %+v:\n%s", closing, m.panes, board, m.view())
		}
		wantChosen(t, closing, m.view(), "Under way", "Build 11")
		pressOpen(m, "shift+tab")
	}
	// A refresh that was running when the page was left is not applied later.
	late := m.key("r", epoch)
	pressOpen(m, "tab", "enter", "esc")
	m.Update(late())
	wantChosen(t, "late refresh", m.view(), "Under way", "Build 11")
	if m.campaigns.due.IsZero() {
		t.Fatal("the page does not read again")
	}
	// Nor does one that answers during the visit stop the next read.
	late = m.key("r", epoch)
	pressOpen(m, "enter")
	m.Update(late())
	pressOpen(m, "esc")
	again := m.key("r", epoch)
	if again == nil {
		t.Fatal("the page cannot read again")
	}
	m.receiveCampaigns(again().(campaignResult), epoch) // the next read is now scheduled
	// A board that was frozen during the visit does not let the page read.
	// shift+tab moves the focus from Details to the list, where space freezes.
	pressOpen(m, "enter", "shift+tab", " ", "esc")
	if !m.frozen || m.campaigns == nil || !m.campaigns.due.IsZero() {
		t.Fatalf("frozen %t, with a read due:\n%s", m.frozen, m.view())
	}
	pressOpen(m, "enter", "shift+tab", " ", "esc")
	if m.frozen || m.campaigns.due.IsZero() {
		t.Fatal("the page does not read again")
	}
	pressOpen(m, "shift+tab")
	// A new list on the board ends the way back.
	pressOpen(m, "enter", "tab", "tab", "c", "esc")
	if m.campaigns != nil {
		t.Fatalf("the page came back:\n%s", m.view())
	}
	// So does a new page.
	m.receiveCampaigns(m.key("p", epoch)().(campaignResult), epoch)
	pressOpen(m, "enter", "p", "esc", "esc")
	if m.campaigns != nil {
		t.Fatalf("the old page came back:\n%s", m.view())
	}
}

func TestCampaignPageKeepsTheWayBackToNeedsYouAndFind(t *testing.T) {
	needs := func(m *model) { m.receiveInbox(m.key("n", epoch)().(inboxResult), epoch) }
	find := func(m *model) {
		m.key("/", epoch)
		m.Update(tea.PasteMsg{Content: "21"})
		m.receiveSearch(m.key("enter", epoch)().(searchResult), epoch)
	}
	for _, tc := range []struct {
		panel, title string
		open         func(*model)
		visit        []string // keys on the page before it is left
	}{
		{"Needs you", "Needs you", needs, nil},
		{"find", "Find GitHub issue", find, nil},
		{"Needs you, after a row of the page", "Needs you", needs, []string{"tab", "enter", "esc"}},
	} {
		t.Run(tc.panel, func(t *testing.T) {
			m, _, _ := openPage(t, 0)
			pressOpen(m, "esc")
			tc.open(m)
			m.key("enter", epoch)
			if !m.overlayHidden {
				t.Fatalf("Enter did not jump:\n%s", m.view())
			}
			m.receiveCampaigns(m.key("p", epoch)().(campaignResult), epoch)
			pressOpen(m, tc.visit...)
			pressOpen(m, "esc")
			if m.campaigns != nil || !m.overlayHidden {
				t.Fatalf("Esc did not leave the page for the jumped item:\n%s", m.view())
			}
			pressOpen(m, "esc")
			if m.overlayHidden {
				t.Fatalf("the panel stayed out of sight:\n%s", m.view())
			}
			assertText(t, m.view(), []string{tc.title}, nil)
		})
	}
}

func TestCampaignPageInFollowModeHasNoPanes(t *testing.T) {
	m, _, urls := openPage(t, 111)
	for _, key := range []string{"enter", "D", "L"} {
		pressOpen(m, key)
		assertText(t, m.view(), []string{"Not available in follow mode  Esc back"}, nil)
	}
	pressOpen(m, "o", "i")
	if m.issue == nil || urls() == "" {
		t.Fatalf("i and o:\n%s", m.view())
	}
	pressOpen(m, "esc")
	assertText(t, m.view(), []string{"↑/↓ select  Tab pane  i issue  r reload  ? help  Esc back"}, []string{"Enter open", "L agent"})
}

func TestCampaignPageHelpAndNarrowFooter(t *testing.T) {
	m, _, _ := openPage(t, 0)
	const all = "↑/↓ select  Tab pane  Enter open  i issue  L agent  r reload  ? help  Esc back"
	for width := 8; width <= len(all); width++ {
		m.width = width
		lines := strings.Split(ansi.Strip(m.view()), "\n")
		footer := strings.TrimSpace(lines[len(lines)-1])
		kept, ok := strings.CutSuffix(footer, "Esc back")
		if !ok || !strings.HasPrefix(all, kept) || ansi.StringWidth(footer) > width {
			t.Fatalf("width %d: footer %q", width, footer)
		}
	}
	// A long notice is cut, not Esc.
	pressOpen(m, "tab", "down", "D")
	m.width = 24
	assertText(t, m.view(), []string{"No pull reque…  Esc back"}, nil)
	m.width = 80
	before := chosen(m.view())
	pressOpen(m, "?")
	assertText(t, m.view(), []string{"Enter details · i issue · D PR · L agent · o browser", "Esc back"}, []string{"Waits 21"})
	pressOpen(m, "down", "esc")
	if m.campaigns == nil || chosen(m.view()) != before {
		t.Fatalf("help did not return:\n%s", m.view())
	}
}
