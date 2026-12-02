package tui

import (
	"errors"
	"strings"
	"testing"
	"time"

	tea "github.com/charmbracelet/bubbletea"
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
	m.inspect.scroll = 3
	m.key("i", epoch)
	old := m.issue
	if s := m.View(); !strings.Contains(s, "owner/repo#7") || strings.Contains(s, "repo#91") || !strings.Contains(s, "Reading issue") {
		t.Fatal(s)
	}
	m.key("esc", epoch)
	m.key("i", epoch)
	m.receiveIssue(issueResult{old, githubissue.Issue{Body: "outdated"}, nil})
	if m.issue.cancel == nil {
		t.Fatal("late response replaced current issue")
	}
	body := "## Context\n\n" + strings.Repeat("Readable paragraph.\n\n", 25) + "```text\n    indented example\n```\n\nLast line."
	m.receiveIssue(issueResult{m.issue, githubissue.Issue{Title: "GitHub title", Body: body, State: "open", CommentCount: 19}, nil})
	if s := m.View(); !strings.Contains(s, "GitHub title") || !strings.Contains(s, "Context") || strings.Contains(s, "## Context") || strings.Contains(s, "Last line.") {
		t.Fatal(s)
	}
	m.key("end", epoch)
	if s := m.View(); !strings.Contains(s, "    indented example") || !strings.Contains(s, "Last line.") {
		t.Fatal(s)
	}
	m.width = 16
	m.issue.layout(16, 10)
	for _, line := range strings.Split(m.View(), "\n") {
		if ansi.StringWidth(line) > 16 {
			t.Fatalf("narrow reader overflow: %q", line)
		}
	}
	if !strings.Contains(m.View(), "c comments (19)") {
		t.Fatal("comment toggle is hidden in the narrow reader:", m.View())
	}
	m.key("esc", epoch)
	if m.inspect.id != 91 || m.inspect.scroll != 3 || m.issue != nil {
		t.Fatal("reader displaced inspection")
	}
}

func TestIssueReaderEmptyFailureAndRetry(t *testing.T) {
	m, _ := testModel(t, 0)
	m.width, m.height = 70, 12
	sendPage(m, epoch, factory.Work{ID: 2, IssueNumber: 1, GitHubOwner: "owner", GitHubRepo: "repo"})
	m.key("i", epoch)
	m.receiveIssue(issueResult{m.issue, githubissue.Issue{}, errors.New("Access unavailable")})
	if !strings.Contains(m.View(), "Access unavailable") {
		t.Fatal("failed read rendered as empty")
	}
	m.key("r", epoch)
	m.receiveIssue(issueResult{m.issue, githubissue.Issue{Title: "Title"}, nil})
	if !strings.Contains(m.View(), "No issue description.") {
		t.Fatal(m.View())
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
	m.key("i", epoch)
	doc := githubissue.Issue{Body: strings.Repeat("Paragraph.\n\n", 25) + "Description tail.", CommentCount: 12}
	m.receiveIssue(issueResult{m.issue, doc, nil})
	m.key("end", epoch)
	description := m.View()
	if !strings.Contains(description, "Description tail.") || m.issue.comments != nil {
		t.Fatal("description should scroll without reading comments:", description)
	}
	if m.key("c", epoch) == nil || !strings.Contains(m.View(), "Reading comments") {
		t.Fatal("opening comments should request the first page")
	}
	first := m.issue.comments
	if m.key("r", epoch) != nil || m.key("]", epoch) != nil || m.key("c", epoch) != nil || m.View() != description {
		t.Fatal("pending read prevented returning to the same description")
	}
	body := "## Plan\n\n**Ship** it.\n\n" + strings.Repeat("One more line.\n\n", 12) + "First comment tail."
	data := githubissue.CommentPage{HasNext: true, Comments: []githubissue.Comment{
		{Author: "alice", CreatedAt: time.Date(2026, 12, 1, 15, 23, 0, 0, time.FixedZone("local", 3600)), Body: body},
	}}
	m.Update(commentResult{first, data, nil})
	if m.View() != description || m.key("c", epoch) != nil {
		t.Fatal("finishing a background comment read displaced the description or fetched twice")
	}
	frame := m.View()
	for _, text := range []string{"Comments (12) · page 1", "alice · 2026-12-01 14:23 UTC", "Plan", "Ship it.", "] next", "c description"} {
		if !strings.Contains(frame, text) {
			t.Fatalf("missing %q:\n%s", text, frame)
		}
	}
	if strings.Contains(frame, "## Plan") || strings.Contains(frame, "**Ship**") {
		t.Fatal("raw comment Markdown:", frame)
	}
	m.key("pgdown", epoch)
	if m.View() == frame || m.key("[", epoch) != nil {
		t.Fatal("expected to scroll within the first comments page")
	}
	m.key("end", epoch)
	if !strings.Contains(m.View(), "First comment tail.") {
		t.Fatal(m.View())
	}
	sendPage(m, epoch.Add(time.Second), work)
	if m.key("c", epoch) != nil || m.View() != description || m.key("c", epoch) != nil || !strings.Contains(m.View(), "First comment tail.") {
		t.Fatal("poll or tab switch lost the reading position")
	}
	m.key("]", epoch)
	superseded := m.issue.comments
	if !strings.Contains(m.View(), "page 2") || m.key("[", epoch) == nil {
		t.Fatal("cannot return to the previous page while loading")
	}
	m.receiveComments(commentResult{superseded, githubissue.CommentPage{}, errors.New("stale failure")})
	if !strings.Contains(m.View(), "Reading comments") || strings.Contains(m.View(), "stale failure") {
		t.Fatal("late second page replaced the first:", m.View())
	}
	m.receiveComments(commentResult{m.issue.comments, githubissue.CommentPage{}, errors.New("access denied")})
	if !strings.Contains(m.View(), "access denied") || !strings.Contains(m.View(), "r to retry") {
		t.Fatal(m.View())
	}
	m.key("c", epoch)
	if m.View() != description {
		t.Fatal("comment error hid the description")
	}
	m.key("c", epoch)
	if m.key("r", epoch) == nil {
		t.Fatal("retry did not request the page")
	}
	m.receiveComments(commentResult{m.issue.comments, githubissue.CommentPage{}, nil})
	if !strings.Contains(m.View(), "No comments") || m.key("]", epoch) != nil {
		t.Fatal("empty page offered a next page or hid the result:", m.View())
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
	small := m.View()
	for _, line := range strings.Split(small, "\n") {
		if ansi.StringWidth(line) > 18 {
			t.Fatalf("narrow comment reader overflow: %q", line)
		}
	}
	if !strings.Contains(small, "c description") || !strings.Contains(small, "qrst") {
		t.Fatal("narrow reader clipped the toggle or code:", small)
	}
	m.Update(tea.WindowSizeMsg{Width: 65, Height: 16})
	if !strings.Contains(m.View(), "0123456789ABCDEFGHIJklmnopqrst") {
		t.Fatal("widened reader did not unwrap code:", m.View())
	}
}
