package tui

import (
	"context"
	"errors"
	"strings"
	"testing"

	tea "github.com/charmbracelet/bubbletea"
	"synth.local/client/internal/factory"
)

func TestIssueSearchInspectsSelectedRepoAndRestoresBoard(t *testing.T) {
	m, c := testModel(t, 0)
	m.width, m.height = 90, 16
	m.query.Cursor = "page-two"
	m.query.Category = "active"
	sendPage(m, epoch, row(37, "active"))
	m.key("/", epoch)
	m.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune("#37"), Paste: true})
	a := factory.Work{ID: 91, IssueNumber: 37, GitHubOwner: "A", GitHubRepo: "docs", Title: "First title"}
	b := a
	b.ID, b.GitHubOwner, b.Title = 92, "B", "Other title"
	c.searchMatches = []factory.Work{a, b}
	result := m.key("enter", epoch)().(searchResult)
	m.receiveSearch(result, epoch)
	if c.searchNumber != 37 || c.searchQuery != (factory.Query{Team: 42, Category: "active"}) {
		t.Fatal(c.searchNumber, c.searchQuery)
	}
	if v := m.View(); !strings.Contains(v, "A/docs#37 · work #91") || !strings.Contains(v, "B/docs#37 · work #92") {
		t.Fatal(v)
	}
	m.key("down", epoch)
	m.key("enter", epoch)
	if m.inspect.id != 92 || !strings.Contains(m.View(), "Details #92") {
		t.Fatal(m.View())
	}
	m.key("esc", epoch)
	if v := m.View(); !strings.Contains(v, "> B/docs#37") {
		t.Fatal(v)
	}
	m.key("esc", epoch)
	if m.search != nil || m.selected.work.ID != 37 || m.query.Cursor != "page-two" || m.inspect != nil {
		t.Fatal("lost board position")
	}
}

func TestIssueSearchValidationFailureEmptyAndLateResults(t *testing.T) {
	m, c := testModel(t, 0)
	m.width, m.height = 60, 12
	m.key("/", epoch)
	for _, bad := range []string{"0", "#", "-2", "12345678901234567890"} {
		m.key("/", epoch)
		m.search.typeText(bad)
		if m.key("enter", epoch) != nil || !strings.Contains(m.View(), "positive GitHub issue number") {
			t.Fatal(bad, m.View())
		}
	}
	m.key("/", epoch)
	m.key("123", epoch)
	msg := m.key("enter", epoch)().(searchResult)
	msg.err = errors.New("offline")
	m.receiveSearch(msg, epoch)
	if v := m.View(); !strings.Contains(v, "Search failed") || strings.Contains(v, "No matching") {
		t.Fatal(v)
	}
	msg = m.key("enter", epoch)().(searchResult)
	m.receiveSearch(msg, epoch)
	if !strings.Contains(m.View(), "No matching work items") {
		t.Fatal(m.View())
	}
	m.key("/", epoch)
	m.key("42", epoch)
	late := m.key("enter", epoch)().(searchResult)
	ctx := c.lastCtx
	m.key("esc", epoch)
	if ctx.Err() != context.Canceled {
		t.Fatal("search not cancelled")
	}
	m.key("/", epoch)
	m.receiveSearch(late, epoch)
	if m.search.finished || m.search.input != "" {
		t.Fatal("late response replaced new search")
	}
}
