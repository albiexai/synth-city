package tui

import (
	"strings"
	"testing"

	tea "charm.land/bubbletea/v2"
	"charm.land/lipgloss/v2"
)

// paneBoard is a board of three items at the size, with the panes open and the focus given.
func paneBoard(t *testing.T, width, height, focus int, kinds ...paneKind) *model {
	t.Helper()
	m, _ := testModel(t, 0)
	m.width, m.height = width, height
	a, b, c := row(11, "active"), row(12, "review"), row(13, "queued")
	a.Title, b.Title, c.Title = "First item", "Second item", "Third item"
	a.GitHubOwner, a.GitHubRepo, a.IssueNumber, a.PR = "team", "project", 2511, 31
	a.Waiting = strings.Repeat("A long reason the item is waiting. ", 30)
	sendPage(m, epoch, a, b, c)
	for _, k := range kinds {
		m.panes.open[k] = true
	}
	m.panes.focus = focus
	m.followIssue()
	return m
}

func TestTabCyclesFocus(t *testing.T) {
	m := paneBoard(t, 160, 40, focusList, paneDetails, paneIssue)
	var seen []int
	for _, key := range []string{"tab", "tab", "tab", "shift+tab", "shift+tab", "shift+tab"} {
		m.key(key, epoch)
		seen = append(seen, m.panes.focus)
	}
	want := []int{int(paneDetails), int(paneIssue), focusList, int(paneIssue), int(paneDetails), focusList}
	for i := range want {
		if seen[i] != want[i] {
			t.Fatalf("focus after each key: %v, want %v", seen, want)
		}
	}
}

func TestListKeysOnlyWithListFocus(t *testing.T) {
	m := paneBoard(t, 160, 40, int(paneDetails), paneDetails)
	m.pages = []bookmark{{cursor: "first"}}
	for _, key := range []string{"c", "s", "t", "w", "/", "[", "]", " "} {
		if cmd := m.key(key, epoch); cmd != nil || m.query.Category != "all" || m.query.Cursor != "" || m.search != nil || m.frozen || m.query.Sort != "" {
			t.Fatalf("%q acted while a pane had focus", key)
		}
	}
	m.panes.focus = focusList
	if m.key("c", epoch) == nil || m.query.Category == "all" {
		t.Fatal("c did not change the category with the list focused")
	}
	m.pages = []bookmark{{cursor: "first"}} // a new filter starts at the first page
	if m.key("[", epoch) == nil || m.query.Cursor != "first" {
		t.Fatal("[ did not page the list with the list focused")
	}
}

func TestBoardKeysFallThroughFromPanes(t *testing.T) {
	m := paneBoard(t, 160, 40, int(paneDetails), paneDetails)
	if cmd := m.key("P", epoch); cmd == nil {
		t.Fatal("P did not open the pull request from a focused pane")
	}
	hidden := m.feedHidden
	m.key("v", epoch)
	if m.feedHidden == hidden {
		t.Fatal("v did not toggle the changes strip from a focused pane")
	}
	if cmd := m.key("r", epoch); cmd == nil && m.reads[board].cancel == nil {
		t.Fatal("r did not refresh from a focused pane")
	}
}

func TestPaneKeysDoNotLeakIntoOverlays(t *testing.T) {
	m := paneBoard(t, 160, 40, int(paneDetails), paneDetails)
	m.key("/", epoch) // dropped: a pane has focus
	m.panes.focus = focusList
	m.key("/", epoch)
	if m.search == nil {
		t.Fatal("find did not open")
	}
	m.panes.focus = int(paneDetails)
	for _, key := range []string{"d", "i", "j", "tab", "f"} {
		m.key(key, epoch)
	}
	if !m.panes.open[paneDetails] || m.issue != nil || m.panes.focus != int(paneDetails) || m.panes.full || m.search == nil {
		t.Fatal("a pane key reached the board while find was open")
	}
}

func TestShiftArrowsChangeItemFromAnyPane(t *testing.T) {
	m := paneBoard(t, 160, 40, int(paneDetails), paneDetails)
	m.key("shift+down", epoch)
	if m.selected.work.ID != 12 || m.panes.focus != int(paneDetails) {
		t.Fatalf("selected %d, focus %d", m.selected.work.ID, m.panes.focus)
	}
	m.panes.focus = focusList
	m.key("shift+up", epoch)
	if m.selected.work.ID != 11 || m.panes.focus != focusList {
		t.Fatalf("selected %d, focus %d", m.selected.work.ID, m.panes.focus)
	}
}

func TestFullScreenToggle(t *testing.T) {
	m := paneBoard(t, 160, 40, int(paneDetails), paneDetails)
	m.key("f", epoch)
	v := m.view()
	if !m.panes.full || !strings.Contains(v, "Details · work #11 · 1 of 3") || strings.Contains(v, "Work ━") {
		t.Fatalf("f did not fill the screen with the pane:\n%s", v)
	}
	m.key("shift+down", epoch)
	if v := m.view(); !strings.Contains(v, "Details · work #12 · 2 of 3") {
		t.Fatalf("shift+down did not change the item in full screen:\n%s", v)
	}
	m.key("f", epoch)
	if m.panes.full {
		t.Fatal("a second f did not bring the layout back")
	}
	m.key("f", epoch)
	m.key("esc", epoch)
	if m.panes.full || !m.panes.open[paneDetails] {
		t.Fatal("Esc did not bring the layout back, or it closed the pane")
	}
}

func TestClosingFocusedPaneFocusesList(t *testing.T) {
	m := paneBoard(t, 160, 40, int(paneDetails), paneDetails)
	m.key("f", epoch)
	m.key("d", epoch)
	if m.panes.open[paneDetails] || m.panes.focus != focusList || m.panes.full {
		t.Fatalf("closing the pane left focus %d, full %v", m.panes.focus, m.panes.full)
	}
}

func TestForcedFullScreen(t *testing.T) {
	m := paneBoard(t, 160, 18, focusList)
	m.key("d", epoch)
	v := m.view()
	if !strings.Contains(v, "Details · work #11") || strings.Contains(v, "Work ━") || strings.Contains(v, "Work ─") {
		t.Fatalf("a pane under 20 rows is not full screen:\n%s", v)
	}
	m.key("f", epoch)
	if m.panes.full {
		t.Fatal("f did something under forced full screen")
	}
	m.key("esc", epoch)
	if m.panes.open[paneDetails] || !strings.Contains(m.view(), "First item") {
		t.Fatal("Esc did not close the pane")
	}
}

func TestFooterFollowsFocus(t *testing.T) {
	m := paneBoard(t, 160, 40, int(paneDetails), paneDetails)
	focused := m.view()
	if !strings.Contains(focused, "↑/↓ scroll") || !strings.Contains(focused, "Tab next") || strings.Contains(focused, "/ find") {
		t.Fatalf("the footer does not show the focused pane's keys:\n%s", focused)
	}
	if a, b := strings.Index(focused, "↑/↓ scroll"), strings.Index(focused, "d hide details"); a < 0 || b < a {
		t.Fatal("the pane's keys do not come before the global keys")
	}
	m.panes.focus = focusList
	if v := m.view(); strings.Contains(v, "PgUp/PgDn page") || !strings.Contains(v, "/ find") || !strings.Contains(v, "Tab pane") {
		t.Fatalf("the footer does not show the list's keys:\n%s", v)
	}
}

func TestResizeKeepsFocusAndSelection(t *testing.T) {
	m := paneBoard(t, 160, 40, int(paneDetails), paneDetails)
	m.key("shift+down", epoch)
	m.key("f", epoch)
	for _, size := range [][2]int{{90, 18}, {160, 40}, {1, 1}, {160, 40}} {
		m.Update(tea.WindowSizeMsg{Width: size[0], Height: size[1]})
		m.view() // no panic at any size
		if m.panes.focus != int(paneDetails) || m.selected.work.ID != 12 || !m.panes.full {
			t.Fatalf("after %v: focus %d, selected %d, full %v", size, m.panes.focus, m.selected.work.ID, m.panes.full)
		}
	}
}

func TestCutOffDetailsHaveAMarkerAndScroll(t *testing.T) {
	m := paneBoard(t, 80, 24, int(paneDetails), paneDetails)
	top := m.view()
	if !strings.Contains(top, "▼ more below") || strings.Contains(top, "▲") {
		t.Fatalf("cut-off Details have no marker below:\n%s", top)
	}
	m.key("down", epoch)
	if v := m.view(); !strings.Contains(v, "▲▼ more above and below") {
		t.Fatalf("a scrolled pane does not say there is more both ways:\n%s", v)
	}
	m.key("end", epoch)
	if v := m.view(); !strings.Contains(v, "▲ more above") || strings.Contains(v, "▼") || !strings.Contains(v, "observed") {
		t.Fatalf("the end of the Details shows no end marker or its last row:\n%s", v)
	}
	m.key("home", epoch)
	m.key("pgdown", epoch)
	if m.paneScroll[paneDetails] < 2 {
		t.Fatal("PgDn did not scroll a page")
	}
	m.panes.focus = focusList
	m.key("shift+down", epoch)
	if m.paneScroll[paneDetails] != 0 {
		t.Fatal("a new item did not read from its top")
	}
}

func TestCompactListKeepsIssueNumbers(t *testing.T) {
	m := paneBoard(t, 160, 22, focusList, paneDetails)
	m.height = 22
	v := m.view()
	if !strings.Contains(v, "GH#2511") || strings.Contains(v, "GH#25…") {
		t.Fatalf("the compact list clips the issue number:\n%s", v)
	}
}

func TestEscRestoresDetailsClosedBeforeAJump(t *testing.T) {
	m := paneBoard(t, 160, 40, focusList)
	off := row(9, "attention")
	m.attention = sample{off, epoch}
	m.key("a", epoch)
	if !m.panes.open[paneDetails] || !m.screen(epoch).Pinned {
		t.Fatal("the jump did not show the item")
	}
	m.key("esc", epoch)
	if m.panes.open[paneDetails] || m.selected.work.ID != 11 {
		t.Fatalf("Esc left Details open, or lost the selection (%d)", m.selected.work.ID)
	}
	// With Details open before the jump, it stays open.
	m.key("d", epoch)
	m.key("a", epoch)
	m.key("esc", epoch)
	if !m.panes.open[paneDetails] || m.selected.work.ID != 11 {
		t.Fatal("Esc closed Details that was open before the jump")
	}
}

func TestPageChangeEndsAJump(t *testing.T) {
	m := paneBoard(t, 160, 40, focusList, paneDetails)
	off := row(9, "attention")
	m.attention = sample{off, epoch}
	m.key("a", epoch)
	m.key("c", epoch) // a new filter replaces the page the jump came from
	if len(m.returns) != 0 {
		t.Fatal("a page change kept the jump's return points")
	}
	m.key("esc", epoch)
	if m.selected.work.ID == 11 || m.pinned != nil {
		t.Fatalf("Esc returned into the old page: selected %d", m.selected.work.ID)
	}
	if m.panes.open[paneDetails] {
		t.Fatal("Esc left Details open with nothing to return to")
	}
}

func TestBoxPaneClipsItsBody(t *testing.T) {
	rows := boxPane(ink(false), "T", "", []string{strings.Repeat("x", 80), "second", "third", "fourth"}, 20, 4, false)
	if len(rows) != 4 {
		t.Fatalf("a 4-row box has %d rows", len(rows))
	}
	for _, row := range rows {
		if got := lipgloss.Width(row); got != 20 {
			t.Fatalf("a %d-cell row %q in a 20-cell box", got, row)
		}
	}
	if all := strings.Join(rows, "\n"); !strings.Contains(all, "second") || strings.Contains(all, "third") || strings.Contains(all, strings.Repeat("x", 19)) {
		t.Fatalf("the body is not clipped to the box:\n%s", all)
	}
}

func TestPaneGoldens(t *testing.T) {
	for _, tc := range []struct {
		name          string
		width, height int
		focus         int
		full          bool
		kinds         []paneKind
	}{
		{"board_panes_1", 160, 40, focusList, false, []paneKind{paneDetails}},
		{"board_panes_2", 160, 40, focusList, false, []paneKind{paneDetails, paneIssue}},
		{"board_panes_3", 160, 40, int(paneIssue), false, []paneKind{paneDetails, paneIssue, panePR}},
		{"board_panes_4", 160, 40, int(paneDetails), false, []paneKind{paneDetails, paneIssue, panePR, paneAgent}},
		{"board_full_screen", 160, 40, int(paneDetails), true, []paneKind{paneDetails}},
		{"board_tab_strip", 90, 40, int(paneIssue), false, []paneKind{paneDetails, paneIssue, panePR}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			m := paneBoard(t, tc.width, tc.height, tc.focus, tc.kinds...)
			m.panes.full = tc.full
			assertGolden(t, tc.name, render(m.screen(epoch)))
		})
	}
}

func TestFooterOffersOnlyKeysThatWork(t *testing.T) {
	m := paneBoard(t, 160, 40, int(paneDetails), paneDetails)
	if v := m.view(); strings.Contains(v, "Space") {
		t.Fatalf("a focused pane offers Space, which it drops:\n%s", v)
	}
	m.frozen = true
	if v := m.view(); strings.Contains(v, "Space") {
		t.Fatalf("a focused pane offers Space resume, which it drops:\n%s", v)
	}
	m.panes.focus = focusList
	m.width = 300 // wide enough that no hint is dropped
	if v := m.view(); !strings.Contains(v, "Space resume") {
		t.Fatalf("the list does not offer Space resume:\n%s", v)
	}
	m.frozen, m.width = false, 160
	// Details in full screen: f goes back.
	m.panes.focus, m.panes.full = int(paneDetails), true
	if v := m.view(); !strings.Contains(v, "f back") || strings.Contains(v, "f full screen") {
		t.Fatalf("the footer does not say that f goes back:\n%s", v)
	}
	// The list in full screen, then a short terminal: f does nothing, so the footer does not offer it.
	m.panes.focus = focusList
	m.height = 45
	if v := m.view(); !strings.Contains(v, "f back") {
		t.Fatalf("the list in full screen does not offer f back:\n%s", v)
	}
	m.height = 18
	if v := m.view(); strings.Contains(v, "f back") {
		t.Fatalf("f back is offered under 20 rows, where f does nothing:\n%s", v)
	}
}

func TestJumpLeavesListFullScreen(t *testing.T) {
	for _, via := range []string{"attention", "panel"} {
		t.Run(via, func(t *testing.T) {
			m := paneBoard(t, 160, 40, focusList, paneDetails)
			m.key("f", epoch) // the list fills the screen
			if !m.panes.full {
				t.Fatal("f did not fill the screen with the list")
			}
			off := row(9, "attention")
			off.Title = "Off the page"
			if via == "attention" {
				m.attention = sample{off, epoch}
				m.key("a", epoch)
			} else {
				m.jumpFromPanel(sample{off, epoch}, epoch)
			}
			if v := m.view(); m.panes.full || !strings.Contains(v, "Details · work #9 · not in this list") {
				t.Fatalf("the jump left the list full screen and its item out of sight:\n%s", v)
			}
			m.key("esc", epoch)
			if !m.panes.full || m.selected.work.ID != 11 {
				t.Fatalf("Esc did not restore the full screen list (full %v, selected %d)", m.panes.full, m.selected.work.ID)
			}
		})
	}
}

func TestJumpToAnotherItemReadsFromItsTop(t *testing.T) {
	m := paneBoard(t, 80, 24, int(paneDetails), paneDetails)
	m.key("end", epoch)
	if m.paneScroll[paneDetails] == 0 {
		t.Fatal("End did not scroll")
	}
	off := row(9, "attention")
	off.Title = "Off the page"
	m.attention = sample{off, epoch}
	m.key("a", epoch)
	if v := m.view(); m.paneScroll[paneDetails] != 0 || strings.Contains(v, "▲") || !strings.Contains(v, "Off the page") {
		t.Fatalf("a jump kept the old scroll position:\n%s", v)
	}
}
