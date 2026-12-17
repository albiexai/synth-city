package tui

import (
	"fmt"
	"strings"
	"testing"

	tea "charm.land/bubbletea/v2"

	"synth.local/client/internal/factory"
)

// The help names every pane, the key that opens it, and the keys that it takes.
func TestHelpCoversEveryPaneAndItsKeys(t *testing.T) {
	help := strings.Join(helpRows(screen{Width: 140, Height: 80}, ink(false)), "\n")
	for _, want := range []string{
		"Show / hide the Details pane", "Show / hide the Issue pane", "Show / hide the PR pane", "Show / hide the Agent pane",
		"Tab", "Shift+Tab", "Shift+↑/↓", "Move focus",
		"c comments", "[ ] pages", "r reload",
		". next file", ", previous file", "o open files",
		"r look for the agent again", "m choose agent",
		"PgUp/PgDn", "act on the board only when the list has focus",
	} {
		if !strings.Contains(help, want) {
			t.Errorf("the help does not say %q:\n%s", want, help)
		}
	}
	// Follow mode has no panes, so its help does not describe them.
	follow := strings.Join(helpRows(screen{Width: 140, Height: 80, Follow: true}, ink(false)), "\n")
	for _, not := range []string{"PR pane", "Agent pane", "Issue pane"} {
		if strings.Contains(follow, not) {
			t.Errorf("the help in follow mode describes the %s", not)
		}
	}
}

// The list's footer shows the keys that open the panes where there is room, and each one works.
func TestListFooterOffersThePaneKeysAndTheyWork(t *testing.T) {
	m, _, _ := plainBoard(t, 3)
	m.width = 220
	foot := m.view()
	for _, want := range []string{"d details", "i issue", "D PR", "L agent"} {
		if want == "d details" {
			want = "Enter details"
		}
		if !strings.Contains(foot, want) {
			t.Fatalf("the list's footer does not offer %q:\n%s", want, foot)
		}
	}
	for key, kind := range map[string]paneKind{"d": paneDetails, "i": paneIssue, "D": panePR, "L": paneAgent} {
		m, _, _ := plainBoard(t, 3)
		m.width = 220
		m.key(key, epoch)
		if !m.panes.open[kind] {
			t.Errorf("%s did not open pane %d", key, kind)
		}
		v := m.view()
		hide := map[paneKind]string{paneDetails: "d hide details", paneIssue: "i hide issue", panePR: "D hide PR", paneAgent: "L hide agent"}[kind]
		if !strings.Contains(v, hide) {
			t.Errorf("after %s the footer does not say %q:\n%s", key, hide, v)
		}
		m.key(key, epoch)
		if m.panes.open[kind] {
			t.Errorf("%s did not close pane %d", key, kind)
		}
	}
	// In a narrow terminal, the hints that do not fit are dropped, and the rest stay whole.
	m.width = 60
	for _, line := range strings.Split(m.view(), "\n") {
		if len([]rune(line)) > 60 {
			t.Fatalf("a footer line is wider than the terminal: %q", line)
		}
	}
}

// After a jump, Esc brings back the focus and the full screen that the jump left. This holds when
// Details was closed before the jump, which Esc closes again.
func TestEscAfterAJumpRestoresFocusAndFullScreen(t *testing.T) {
	off := factory.Work{ID: 500, IssueNumber: 77, GitHubOwner: "o", GitHubRepo: "r", Category: "attention"}
	for _, via := range []string{"a", "needs you", "find"} {
		for _, tc := range []struct {
			name  string
			setup func(m *model)
			focus int
		}{
			{"the list in full screen, Issue open", func(m *model) { m.key("i", epoch); m.key("f", epoch) }, focusList},
			{"the Issue pane in full screen", func(m *model) { m.key("i", epoch); m.key("tab", epoch); m.key("f", epoch) }, int(paneIssue)},
			{"the PR pane focused", func(m *model) { m.key("D", epoch); m.key("tab", epoch) }, int(panePR)},
		} {
			t.Run(via+" / "+tc.name, func(t *testing.T) {
				m, _, _ := plainBoard(t, 3)
				m.width, m.height = 160, 45
				tc.setup(m)
				full := m.panes.full
				switch via {
				case "a":
					m.attention = sample{off, epoch}
					m.key("a", epoch)
				case "needs you":
					m.inbox = &inboxPanel{Inbox: factory.Inbox{Rows: []factory.InboxRow{{WorkID: 500, Title: "Needs a decision"}}}}
					m.key("enter", epoch)
				case "find":
					m.jumpFromPanel(sample{off, epoch}, epoch)
					m.followIssue()
				}
				if !m.panes.open[paneDetails] {
					t.Fatal("the jump did not open Details")
				}
				// A pane in full screen gives the full screen up first, with the first Esc. The jump is undone by the next one.
				for range 2 {
					if m.panes.open[paneDetails] {
						m.key("esc", epoch)
					}
				}
				if m.panes.open[paneDetails] || m.panes.focus != tc.focus || m.panes.full != full {
					t.Fatalf("after Esc: Details open %v, focus %d (want %d), full %v (want %v)", m.panes.open[paneDetails], m.panes.focus, tc.focus, m.panes.full, full)
				}
			})
		}
	}
}

// helpScreens presses ? at a size, then scrolls to the end one key at a time, and returns every screen it saw.
func helpScreens(t *testing.T, width, height int, key string) []string {
	t.Helper()
	m, _, _ := plainBoard(t, 3)
	m.width, m.height = width, height
	m.key("?", epoch)
	seen := []string{m.view()}
	for range 80 {
		m.key(key, epoch)
		v := m.view()
		if v == seen[len(seen)-1] {
			break
		}
		seen = append(seen, v)
	}
	return seen
}

// The help scrolls, says so when it is cut off, and every row of it can be read, at real terminal sizes.
func TestHelpScrollsAndEveryRowCanBeRead(t *testing.T) {
	for _, size := range [][2]int{{160, 45}, {100, 30}, {90, 24}, {80, 24}, {160, 18}, {80, 15}} {
		for _, key := range []string{"down", "pgdown", " "} {
			name := fmt.Sprintf("%dx%d %q", size[0], size[1], key)
			shown := map[string]bool{}
			for _, v := range helpScreens(t, size[0], size[1], key) {
				for _, line := range strings.Split(v, "\n") {
					shown[strings.TrimRight(line, " ")] = true
				}
			}
			m, _, _ := plainBoard(t, 3)
			m.width, m.height = size[0], size[1]
			for _, row := range helpRows(m.screen(epoch), ink(false)) {
				if clipped := strings.TrimRight(clip(row, size[0]), " "); !shown[clipped] && strings.TrimSpace(clipped) != "" {
					t.Errorf("%s: this help row never shows: %q", name, clipped)
				}
			}
		}
	}
}

func TestHelpMarkersAndFooterKeys(t *testing.T) {
	for _, size := range [][2]int{{80, 24}, {100, 30}, {160, 45}} {
		m, _, _ := plainBoard(t, 3)
		m.width, m.height = size[0], size[1]
		m.key("?", epoch)
		top := m.view()
		if !strings.Contains(top, "▼ more below") || strings.Contains(top, "▲") || !strings.Contains(top, "↑/↓ scroll") || !strings.Contains(top, "Esc back") {
			t.Fatalf("%v: the top of a cut-off help has no marker or no scroll keys:\n%s", size, top)
		}
		m.key("down", epoch)
		if v := m.view(); v == top || (!strings.Contains(v, "▲") && !strings.Contains(v, "▼")) {
			t.Fatalf("%v: ↓ did not scroll the help", size)
		}
		m.key("end", epoch)
		if v := m.view(); !strings.Contains(v, "▲ more above") || strings.Contains(v, "▼") || !strings.Contains(v, "Quit") && !strings.Contains(v, "q / Ctrl-C") {
			t.Fatalf("%v: the end of the help shows no end marker, or not its last row:\n%s", size, v)
		}
		m.key("home", epoch)
		if m.view() != top {
			t.Fatalf("%v: Home did not return to the top", size)
		}
	}
	// A help that fits has no marker, and offers no scroll keys.
	m, _, _ := plainBoard(t, 3)
	m.width, m.height = 160, 80
	m.key("?", epoch)
	if v := m.view(); strings.Contains(v, "▼") || strings.Contains(v, "▲") || strings.Contains(v, "↑/↓ scroll") {
		t.Fatalf("a help that fits shows a marker or scroll keys:\n%s", v)
	}
}

func TestHelpScrollSurvivesResizeAndClose(t *testing.T) {
	m, _, _ := plainBoard(t, 3)
	m.width, m.height = 80, 24
	m.key("?", epoch)
	m.key("end", epoch)
	end := m.helpScroll
	// A taller terminal: the stored scroll is clamped, so the first ↑ moves.
	m.Update(tea.WindowSizeMsg{Width: 160, Height: 45})
	_, limit := helpLayout(len(helpRows(m.screen(epoch), false)), compose(m.screen(epoch), false).body)
	m.key("up", epoch)
	if m.helpScroll != limit-1 && !(limit == 0 && m.helpScroll == 0) {
		t.Fatalf("after a resize from %d, ↑ went to %d, want %d", end, m.helpScroll, limit-1)
	}
	// Closing the help forgets the scroll, with Esc and with ?.
	for _, closer := range []string{"esc", "?"} {
		m.Update(tea.WindowSizeMsg{Width: 80, Height: 24})
		if !m.help {
			m.key("?", epoch)
		}
		m.key("end", epoch)
		if m.helpScroll == 0 {
			t.Fatal("End did not scroll the help")
		}
		m.key(closer, epoch)
		if m.help || m.helpScroll != 0 {
			t.Fatalf("%s left the help open or scrolled (%v, %d)", closer, m.help, m.helpScroll)
		}
		m.key("?", epoch)
		if !strings.Contains(m.view(), "Keyboard") {
			t.Fatal("the help does not open at the top")
		}
		m.key("?", epoch)
	}
}
