package tui

import (
	"strings"
	"testing"

	"synth.local/client/internal/factory"
)

// The help names every pane, the key that opens it, and the keys that it takes.
func TestHelpCoversEveryPaneAndItsKeys(t *testing.T) {
	help := strings.Join(helpRows(screen{Width: 140, Height: 80}, ink(false)), "\n")
	for _, want := range []string{
		"Show / hide the Details pane", "Show / hide the Issue pane", "Show / hide the PR pane", "Show / hide the Agent pane",
		"Tab", "Shift+Tab", "Shift+↑/↓", "Move focus",
		"Issue pane", "c comments", "[ ] pages", "r reload",
		"PR pane", ". next file", ", previous file", "o open files",
		"Agent pane", "r look for the agent again", "m choose agent",
		"Details pane", "PgUp/PgDn",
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
