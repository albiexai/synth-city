package tui

import (
	"errors"
	"strings"
	"testing"
	"time"

	tea "charm.land/bubbletea/v2"
	"github.com/charmbracelet/x/ansi"
	"synth.local/client/internal/factory"
	"synth.local/client/internal/githubissue"
)

func TestIssueReaderReturnsToSelectionAndDropsLateRead(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	m, _ := testModel(t, 0)
	m.width, m.height = 50, 10
	work := factory.Work{ID: 91, IssueNumber: 7, GitHubOwner: "owner", GitHubRepo: "repo", Title: "Factory title"}
	sendPage(m, epoch, work)
	m.key("enter", epoch)
	m.readIssue(work) // follow mode keeps the full-screen reader; the board shows the Issue pane
	old := m.issue
	if s := m.view(); !strings.Contains(s, "owner/repo#7") || strings.Contains(s, "repo#91") || !strings.Contains(s, "Reading issue") {
		t.Fatal(s)
	}
	m.key("esc", epoch)
	m.readIssue(work)
	m.receiveIssue(issueResult{old, githubissue.Issue{Body: "outdated"}, nil})
	if m.issue.cancel == nil {
		t.Fatal("late response replaced current issue")
	}
	body := "## Context\n\n" + strings.Repeat("Readable paragraph.\n\n", 25) + "```text\n    indented example\n```\n\nLast line."
	m.receiveIssue(issueResult{m.issue, githubissue.Issue{Title: "GitHub title", Body: body, State: "open", CommentCount: 19}, nil})
	if s := m.view(); !strings.Contains(s, "GitHub title") || !strings.Contains(s, "Context") || strings.Contains(s, "## Context") || strings.Contains(s, "Last line.") {
		t.Fatal(s)
	}
	m.key("end", epoch)
	if s := m.view(); !strings.Contains(s, "    indented example") || !strings.Contains(s, "Last line.") {
		t.Fatal(s)
	}
	m.width = 16
	m.issue.layout(16, 10)
	for _, line := range strings.Split(m.view(), "\n") {
		if ansi.StringWidth(line) > 16 {
			t.Fatalf("narrow reader overflow: %q", line)
		}
	}
	if !strings.Contains(m.view(), "c comments (19)") {
		t.Fatal("comment toggle is hidden in the narrow reader:", m.view())
	}
	m.key("esc", epoch)
	if !m.panes.open[paneDetails] || m.selected.work.ID != 91 || m.issue != nil {
		t.Fatal("reader displaced inspection")
	}
}

func TestIssueReaderEmptyFailureAndRetry(t *testing.T) {
	m, _ := testModel(t, 0)
	m.width, m.height = 70, 12
	sendPage(m, epoch, factory.Work{ID: 2, IssueNumber: 1, GitHubOwner: "owner", GitHubRepo: "repo"})
	m.readIssue(m.shown())
	m.receiveIssue(issueResult{m.issue, githubissue.Issue{}, errors.New("Access unavailable")})
	if !strings.Contains(m.view(), "Access unavailable") {
		t.Fatal("failed read rendered as empty")
	}
	m.key("r", epoch)
	m.receiveIssue(issueResult{m.issue, githubissue.Issue{Title: "Title"}, nil})
	if !strings.Contains(m.view(), "No issue description.") {
		t.Fatal(m.view())
	}
	m.key("esc", epoch)
	sendPage(m, epoch, factory.Work{ID: 2})
	if cmd := m.key("i", epoch); cmd != nil || m.issue != nil {
		t.Fatal("tried to fetch missing GitHub reference")
	}
}

func TestCommentPagesKeepDescriptionAndIgnoreSupersededReads(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	m, _ := testModel(t, 0)
	m.width, m.height = 65, 9
	work := factory.Work{ID: 2, GitHubOwner: "owner", GitHubRepo: "repo", IssueNumber: 7}
	sendPage(m, epoch, work)
	m.readIssue(work)
	doc := githubissue.Issue{Body: strings.Repeat("Paragraph.\n\n", 25) + "Description tail.", CommentCount: 12}
	m.receiveIssue(issueResult{m.issue, doc, nil})
	m.key("end", epoch)
	description := m.view()
	if !strings.Contains(description, "Description tail.") || m.issue.comments != nil {
		t.Fatal("description should scroll without reading comments:", description)
	}
	if m.key("c", epoch) == nil || !strings.Contains(m.view(), "Reading comments") {
		t.Fatal("opening comments should request the first page")
	}
	first := m.issue.comments
	if m.key("r", epoch) != nil || m.key("]", epoch) != nil || m.key("c", epoch) != nil || m.view() != description {
		t.Fatal("pending read prevented returning to the same description")
	}
	body := "## Plan\n\n**Ship** it.\n\n" + strings.Repeat("One more line.\n\n", 12) + "First comment tail."
	data := githubissue.CommentPage{HasNext: true, Comments: []githubissue.Comment{
		{Author: "alice", CreatedAt: time.Date(2026, 12, 1, 15, 23, 0, 0, time.FixedZone("local", 3600)), Body: body},
	}}
	m.Update(commentResult{first, data, nil})
	if m.view() != description || m.key("c", epoch) != nil {
		t.Fatal("finishing a background comment read displaced the description or fetched twice")
	}
	frame := m.view()
	for _, text := range []string{"Comments (12) · page 1", "alice · 2026-12-01 14:23 UTC", "Plan", "Ship it.", "] next", "c description"} {
		if !strings.Contains(frame, text) {
			t.Fatalf("missing %q:\n%s", text, frame)
		}
	}
	if strings.Contains(frame, "## Plan") || strings.Contains(frame, "**Ship**") {
		t.Fatal("raw comment Markdown:", frame)
	}
	m.key("pgdown", epoch)
	if m.view() == frame || m.key("[", epoch) != nil {
		t.Fatal("expected to scroll within the first comments page")
	}
	m.key("end", epoch)
	if !strings.Contains(m.view(), "First comment tail.") {
		t.Fatal(m.view())
	}
	sendPage(m, epoch.Add(time.Second), work)
	if m.key("c", epoch) != nil || m.view() != description || m.key("c", epoch) != nil || !strings.Contains(m.view(), "First comment tail.") {
		t.Fatal("poll or tab switch lost the reading position")
	}
	m.key("]", epoch)
	superseded := m.issue.comments
	if !strings.Contains(m.view(), "page 2") || m.key("[", epoch) == nil {
		t.Fatal("cannot return to the previous page while loading")
	}
	m.receiveComments(commentResult{superseded, githubissue.CommentPage{}, errors.New("stale failure")})
	if !strings.Contains(m.view(), "Reading comments") || strings.Contains(m.view(), "stale failure") {
		t.Fatal("late second page replaced the first:", m.view())
	}
	m.receiveComments(commentResult{m.issue.comments, githubissue.CommentPage{}, errors.New("access denied")})
	if !strings.Contains(m.view(), "access denied") || !strings.Contains(m.view(), "r to retry") {
		t.Fatal(m.view())
	}
	m.key("c", epoch)
	if m.view() != description {
		t.Fatal("comment error hid the description")
	}
	m.key("c", epoch)
	if m.key("r", epoch) == nil {
		t.Fatal("retry did not request the page")
	}
	m.receiveComments(commentResult{m.issue.comments, githubissue.CommentPage{}, nil})
	if !strings.Contains(m.view(), "No comments") || m.key("]", epoch) != nil {
		t.Fatal("empty page offered a next page or hid the result:", m.view())
	}
	m.key("r", epoch)
	late := m.issue.comments
	m.key("esc", epoch)
	m.receiveComments(commentResult{late, data, nil})
	if m.issue != nil || m.selected.work.ID != work.ID {
		t.Fatal("closed comment reader displaced the board selection")
	}
}

func TestCommentReaderReflowsCodeAfterResize(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	m, _ := testModel(t, 0)
	m.width, m.height = 65, 16
	m.readIssue(factory.Work{GitHubOwner: "owner", GitHubRepo: "repo", IssueNumber: 7})
	m.key("c", epoch) // The description need not finish first.
	data := githubissue.CommentPage{Comments: []githubissue.Comment{
		{Author: "alice", CreatedAt: epoch, Body: "```\n0123456789ABCDEFGHIJklmnopqrst\n```"},
	}}
	m.receiveComments(commentResult{m.issue.comments, data, nil})
	m.Update(tea.WindowSizeMsg{Width: 18, Height: 16})
	small := m.view()
	for _, line := range strings.Split(small, "\n") {
		if ansi.StringWidth(line) > 18 {
			t.Fatalf("narrow comment reader overflow: %q", line)
		}
	}
	if !strings.Contains(small, "c description") || !strings.Contains(small, "qrst") {
		t.Fatal("narrow reader clipped the toggle or code:", small)
	}
	m.Update(tea.WindowSizeMsg{Width: 65, Height: 16})
	if !strings.Contains(m.view(), "0123456789ABCDEFGHIJklmnopqrst") {
		t.Fatal("widened reader did not unwrap code:", m.view())
	}
}
