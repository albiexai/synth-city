package tui

import (
	"context"
	"fmt"
	"strconv"
	"strings"
	"time"

	tea "github.com/charmbracelet/bubbletea"
	"synth.local/client/internal/factory"
)

// Search results are a snapshot. Board polling and the original selection stay
// independent; inspecting a match does not switch pages or discard the results.
type issueSearch struct {
	input, problem string
	matches        []factory.Work
	finished       bool
	row            int
	cancel         context.CancelFunc
	readAt         time.Time
}

type searchResult struct {
	search  *issueSearch
	matches []factory.Work
	err     error
}

func (m *model) closeSearch() {
	if s := m.search; s != nil && s.cancel != nil {
		s.cancel()
	}
	m.search = nil
}

func (s *issueSearch) typeText(text string) {
	if s.cancel != nil {
		return
	}
	if s.finished || len(s.matches) > 0 {
		*s = issueSearch{}
	}
	text = strings.TrimSpace(text)
	if text == "" {
		return
	}
	if len(s.input)+len(text) > 20 || strings.Trim(text, "0123456789#") != "" {
		s.input = ""
		s.problem = "Enter a positive GitHub issue number, such as #1574."
		return
	}
	s.input += text
	s.problem = ""
}

func (m *model) searchKey(key string) tea.Cmd {
	s := m.search
	if key == "esc" {
		m.closeSearch()
		return nil
	}
	if s.cancel != nil && key != "up" && key != "down" && key != "j" && key != "k" && !(key == "enter" && len(s.matches) > 0) {
		return nil
	}
	switch key {
	case "enter":
		if len(s.matches) > 0 {
			w := s.matches[s.row]
			return m.open(inspection{id: w.ID, sample: sample{work: w, at: s.readAt}})
		}
		digits := strings.TrimPrefix(s.input, "#")
		n, err := strconv.ParseInt(digits, 10, 64)
		if err != nil || n < 1 {
			s.problem = "Enter a positive GitHub issue number, such as #1574."
			return nil
		}
		ctx, cancel := context.WithCancel(m.ctx)
		s.cancel, s.problem, s.finished = cancel, "", false
		// Matches already visible on this page need not wait for a remote scan.
		s.readAt = m.reads[board].lastGood
		for _, w := range m.page.Items {
			if w.IssueNumber == n {
				s.matches = append(s.matches, w)
			}
		}
		client, q := m.client, m.query
		q.Cursor = ""
		return func() tea.Msg { matches, err := client.SearchIssue(ctx, q, n); return searchResult{s, matches, err} }
	case "up", "k":
		s.row = max(0, s.row-1)
	case "down", "j":
		s.row = min(max(0, len(s.matches)-1), s.row+1)
	case "/", "ctrl+u":
		*s = issueSearch{}
	case "backspace", "ctrl+h":
		text := s.input
		if len(text) > 0 {
			text = text[:len(text)-1]
		}
		*s = issueSearch{input: text}
	default:
		if len(key) == 1 || strings.Trim(key, "0123456789#") == "" {
			s.typeText(key)
		}
	}
	return nil
}

func (m *model) receiveSearch(msg searchResult, now time.Time) {
	s := m.search
	if s != msg.search {
		return
	}
	s.cancel()
	s.cancel = nil
	if msg.err != nil {
		s.problem = "Search failed: " + plain(msg.err.Error())
		if len(s.matches) > 0 {
			s.problem = "Showing cached matches only: " + plain(msg.err.Error())
		}
		return
	}
	var selected int64
	if len(s.matches) > 0 {
		selected = s.matches[s.row].ID
	}
	s.matches, s.finished, s.readAt, s.row = msg.matches, true, now, 0
	for i, w := range s.matches {
		if w.ID == selected {
			s.row = i
			break
		}
	}
}

func renderSearch(sc screen, p ink) string {
	s, w, h := sc.search, sc.Width, sc.Height
	scope := sc.TeamLabel
	if scope == "" {
		scope = "All teams"
	}
	if sc.BoardScope != "" {
		scope += " · " + sc.BoardScope
	}
	if sc.Category != "" && sc.Category != "all" {
		scope += " · " + sc.Category
	}
	lines := []string{panelHeading(p, link.Bold(true), "Find GitHub issue · "+plain(scope), w)}
	add := func(line string) {
		if len(lines) < h {
			lines = append(lines, clip(line, w))
		}
	}
	add(p.apply(accent, "Issue: ") + s.input)
	hint := "Enter search  Esc back"
	switch {
	case s.cancel != nil:
		add("Searching work items…")
		hint = "Esc cancel"
	case s.problem != "":
		add(p.apply(alert, s.problem))
	case s.finished && len(s.matches) == 0:
		add("No matching work items in this scope.")
		hint = "/ new search  Esc back"
	case !s.finished:
		add(p.apply(quiet, "Type a number, with or without #."))
	}
	if len(s.matches) > 0 {
		hint = "Enter inspect  ↑/↓ select  / new search  Esc back"
		if s.cancel != nil {
			hint = "Enter inspect  ↑/↓ select  Esc cancel"
		}
		room := max(1, h-len(lines)-1)
		start := max(0, s.row-room+1)
		for i := start; i < len(s.matches) && i < start+room; i++ {
			work := s.matches[i]
			label := fmt.Sprintf("%s · work #%d · %s", work.GitHubRef(), work.ID, work.Title)
			if i == s.row {
				add(p.selection("> "+label, w))
			} else {
				add("  " + label)
			}
		}
	}
	for len(lines) < h-1 {
		lines = append(lines, "")
	}
	add(commandBar(p, hint, w))
	return strings.Join(lines, "\n")
}
