package tui

import (
	"strings"
	"synth.local/client/internal/factory"
	"testing"
)

func TestBoardSortRestartsAtFirstPageAndKeepsFilters(t *testing.T) {
	m, c := testModel(t, 0)
	m.width, m.height = 96, 18
	m.query.Category = "open"
	c.page = page(row(91, "queued"))
	c.page.NextCursor = "updated-page-2"
	m.apply(m.begin()().(result), epoch)
	obsolete := m.key("]", epoch)().(result)
	for _, want := range []string{"status", "priority", ""} {
		c.page = page(row(21, "attention"))
		c.page.Items[0].Priority = 9
		msg := m.key("s", epoch)().(result)
		q := c.queries[len(c.queries)-1]
		if q.Team != 42 || q.Category != "open" || q.Cursor != "" || q.Sort != want {
			t.Fatalf("unexpected first-page query: %+v", q)
		}
		m.apply(msg, epoch)
		m.apply(obsolete, epoch)
		s := m.screen(epoch)
		if s.HasPrev || s.Selected != 21 || s.Sort != want || len(s.Events) > 0 {
			t.Fatal("wrong selection/history after sort")
		}
		if want == "priority" {
			v := render(s)
			if !strings.Contains(v, "PRIO") || !strings.Contains(v, "priority (s)") {
				t.Fatalf("sort not visible: %s", v)
			}
		}
	}
	// The list owns the board's keys while it has focus, with Details open.
	m.key("enter", epoch)
	if m.key("s", epoch) == nil {
		t.Fatal("sort does not work with Details open")
	}
	// Follow mode has no list: the sort key does nothing there.
	follow, _ := testModel(t, 21)
	if follow.key("s", epoch) != nil {
		t.Fatal("sort stole focus from a followed item")
	}
}
func TestOldControllerSortRecovery(t *testing.T) {
	m, c := testModel(t, 0)
	m.width, m.height = 100, 18
	cmd := m.key("s", epoch)
	msg := cmd().(result)
	msg.err = factory.ErrSortUnsupported
	m.apply(msg, epoch)
	if !strings.Contains(render(m.screen(epoch)), "press s for updated order") || !m.reads[board].due.IsZero() {
		t.Fatal("missing actionable unsupported state")
	}
	c.page = page(row(7, "active"))
	m.apply(m.key("s", epoch)().(result), epoch)
	if m.query.Sort != "" || m.selected.work.ID != 7 || m.screen(epoch).SortUnsupported {
		t.Fatal("could not restore updated order")
	}
}
