package tui

import (
	"strings"
	"testing"

	"charm.land/lipgloss/v2"
)

func opened(kinds ...paneKind) paneSet {
	s := paneSet{focus: focusList}
	for _, k := range kinds {
		s.open[k] = true
	}
	return s
}

func TestLayoutPanes(t *testing.T) {
	t.Run("no pane: the list fills the body", func(t *testing.T) {
		l := layoutPanes(160, 34, opened(), false)
		if l.list != (paneRect{w: 160, h: 34}) || len(l.panes) != 0 || l.tabs != nil || l.full {
			t.Fatalf("%+v", l)
		}
	})
	t.Run("three panes share the width below the list", func(t *testing.T) {
		l := layoutPanes(160, 34, opened(paneDetails, paneIssue, panePR), false)
		if l.list.h != max(5, 34*40/100) || l.list.w != 160 || len(l.panes) != 3 || l.tabs != nil {
			t.Fatalf("%+v", l)
		}
		sum := 0
		for i, r := range l.panes {
			if r.y != l.list.h || r.h != 34-l.list.h || r.x != sum {
				t.Fatalf("pane %d: %+v", i, r)
			}
			sum += r.w
		}
		if sum != 160 || l.panes[0].w >= l.panes[1].w || l.panes[0].w >= l.panes[2].w {
			t.Fatalf("widths %+v: Details must be the narrowest and the widths must fill the body", l.panes)
		}
	})
	t.Run("below 100 columns one pane and a tab strip", func(t *testing.T) {
		s := opened(paneIssue, panePR)
		s.focus = int(panePR)
		l := layoutPanes(90, 34, s, false)
		if len(l.panes) != 1 || l.panes[0].kind != panePR || l.panes[0].w != 90 || len(l.tabs) != 2 || l.tabs[0] != paneIssue || l.tabs[1] != panePR {
			t.Fatalf("%+v", l)
		}
		if l.panes[0].y != l.list.h+1 { // the strip takes the first row
			t.Fatalf("the tab strip has no row: %+v", l)
		}
	})
	t.Run("below 100 columns with the list focused: the last pane shows", func(t *testing.T) {
		l := layoutPanes(90, 34, opened(paneDetails, paneIssue), false)
		if len(l.panes) != 1 || l.panes[0].kind != paneIssue {
			t.Fatalf("%+v", l)
		}
	})
	t.Run("a short terminal forces full screen", func(t *testing.T) {
		l := layoutPanes(160, 12, opened(paneIssue), true)
		if !l.full || len(l.panes) != 1 || l.panes[0].kind != paneIssue || l.panes[0].w != 160 || l.panes[0].h != 12 {
			t.Fatalf("%+v", l)
		}
	})
	t.Run("full screen with a pane focused", func(t *testing.T) {
		s := opened(paneDetails, paneIssue)
		s.full, s.focus = true, int(paneIssue)
		l := layoutPanes(120, 30, s, false)
		if !l.full || len(l.panes) != 1 || l.panes[0].kind != paneIssue || l.panes[0].h != 30 || l.list.w != 0 {
			t.Fatalf("%+v", l)
		}
	})
	t.Run("full screen with the list focused", func(t *testing.T) {
		s := opened(paneDetails)
		s.full = true
		l := layoutPanes(120, 30, s, false)
		if !l.full || len(l.panes) != 0 || l.list.w != 120 || l.list.h != 30 {
			t.Fatalf("%+v", l)
		}
	})
	t.Run("the list keeps at least five rows", func(t *testing.T) {
		l := layoutPanes(160, 20, opened(paneDetails), false)
		if l.list.h != 8 {
			t.Fatalf("a 20-row body gives the list %d rows, want 40%%", l.list.h)
		}
		if l := layoutPanes(160, 11, opened(paneDetails), false); l.list.h != 5 || len(l.panes) != 1 || l.panes[0].h != 6 {
			t.Fatalf("%+v", l)
		}
	})
}

func TestLayoutDegeneratesSafely(t *testing.T) {
	all := opened(paneDetails, paneIssue, panePR, paneAgent)
	for _, size := range [][2]int{{1, 1}, {20, 5}, {0, 0}, {-3, -3}, {4, 40}, {200, 2}} {
		for _, force := range []bool{false, true} {
			for _, full := range []bool{false, true} {
				s := all
				s.full = full
				l := layoutPanes(size[0], size[1], s, force)
				for _, r := range append([]paneRect{l.list}, l.panes...) {
					if r.x < 0 || r.y < 0 || r.w < 0 || r.h < 0 {
						t.Fatalf("%v force %v full %v: %+v", size, force, full, r)
					}
					if r.w > max(0, size[0]) || r.y+r.h > max(0, size[1]) {
						t.Fatalf("%v force %v full %v: %+v is outside the body", size, force, full, r)
					}
				}
			}
		}
		// A box of any size comes back with exactly that many cells, and no panic.
		for _, focused := range []bool{false, true} {
			rows := boxPane(ink(false), "Details · work #1", "d", []string{"a", "b"}, size[0], size[1], focused)
			if size[0] < 1 || size[1] < 1 {
				if rows != nil {
					t.Fatalf("a box of %v is not empty: %q", size, rows)
				}
				continue
			}
			for _, row := range rows {
				if got := lipgloss.Width(row); got != size[0] {
					t.Fatalf("%v: a %d-cell row %q", size, got, row)
				}
			}
		}
	}
}

func TestFocusVisibleWithoutColour(t *testing.T) {
	focused := strings.Join(boxPane(ink(false), "Details · work #1", "d", []string{"body"}, 30, 5, true), "\n")
	other := strings.Join(boxPane(ink(false), "Details · work #1", "d", []string{"body"}, 30, 5, false), "\n")
	if !strings.Contains(focused, "▶") || !strings.Contains(focused, "┏") {
		t.Fatalf("the focused pane is not plain to see:\n%s", focused)
	}
	if strings.Contains(other, "▶") || strings.Contains(other, "┏") || !strings.Contains(other, "╭") {
		t.Fatalf("the other pane looks focused:\n%s", other)
	}
	for _, want := range []string{"Details · work #1", "d", "body"} {
		if !strings.Contains(other, want) {
			t.Fatalf("missing %q:\n%s", want, other)
		}
	}
	rows := strings.Split(other, "\n")
	if len(rows) != 5 {
		t.Fatalf("%d rows", len(rows))
	}
}

func TestBoxPaneClipsItsBody(t *testing.T) {
	rows := boxPane(ink(false), "T", "", []string{strings.Repeat("x", 80), "second", "third", "fourth"}, 20, 4, false)
	if len(rows) != 4 || lipgloss.Width(rows[1]) != 20 || strings.Contains(strings.Join(rows, "\n"), "third") {
		t.Fatalf("%q", rows)
	}
}
