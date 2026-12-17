package tui

import (
	"errors"
	"fmt"
	"strings"
	"testing"
	"time"

	tea "charm.land/bubbletea/v2"

	"synth.local/client/internal/factory"
)

// agentBoard is a board of n items in team 3. Item i is owned by slot 10+i, and agent pane %i belongs to that slot.
// The Agent pane is open and focused, and nothing has been read.
func agentBoard(t *testing.T, n int) (*model, *script) {
	t.Helper()
	m, s := testModel(t, 0)
	m.width, m.height = 160, 40
	var items []factory.Work
	for i := 1; i <= n; i++ {
		items = append(items, factory.Work{ID: int64(100 + i), TeamID: 3, OwnerSlotID: int64(10 + i), Title: fmt.Sprintf("Item %d", i), Category: "active"})
		s.panes = append(s.panes, factory.AgentPane{Pane: fmt.Sprintf("%%%d", i), Name: fmt.Sprintf("Builder %d", i), TeamID: 3, SlotID: int64(10 + i)})
	}
	s.tailText = "output of the agent"
	sendPage(m, epoch, items...)
	m.key("L", epoch)
	m.key("tab", epoch)
	return m, s
}

// deliverAgent runs a command from the Agent pane and delivers its answer, and the read that the answer starts.
func deliverAgent(m *model, cmd tea.Cmd) {
	for cmd != nil {
		switch msg := cmd().(type) {
		case agentFound:
			cmd = m.receiveAgentFound(msg)
		case agentTail:
			m.receiveAgentTail(msg)
			cmd = nil
		case tea.BatchMsg:
			for _, c := range msg {
				deliverAgent(m, c)
			}
			cmd = nil
		default:
			cmd = nil
		}
	}
}

// settleAgent delivers the settle for the current selection, and every read that follows from it.
func settleAgent(m *model) { deliverAgent(m, m.settled(settleMsg{m.ticket})) }

func TestSafeOwnerGuard(t *testing.T) {
	panes := []factory.AgentPane{{Pane: "%1", TeamID: 3}, {Pane: "%2", TeamID: 3}}
	for name, work := range map[string]factory.Work{"no slot": {ID: 1, TeamID: 3}, "no team": {ID: 1, OwnerSlotID: 11}} {
		if p, n := ownerPane(panes, work); n != 0 || p.Pane != "" {
			t.Errorf("%s: the item matched %d panes", name, n)
		}
	}
}

func TestOwnerPaneNeedsASlot(t *testing.T) {
	m, s := agentBoard(t, 1)
	s.panes = []factory.AgentPane{{Pane: "%1", TeamID: 3}, {Pane: "%2", TeamID: 3}} // two panes with no slot
	m.selected.work.OwnerSlotID = 0
	m.followIssue()
	settleAgent(m)
	if v := m.view(); !strings.Contains(v, "No agent terminal for this item") || s.panesCalls != 0 || len(s.tailCalls) != 0 {
		t.Fatalf("an item with no slot looked for an agent (%d, %v):\n%s", s.panesCalls, s.tailCalls, v)
	}
}

func TestAgentPaneShowsTheOwnersOutput(t *testing.T) {
	m, s := agentBoard(t, 2)
	s.tailFor = map[string]string{"%1": "build is green", "%2": "other agent"}
	settleAgent(m)
	v := m.view()
	if !strings.Contains(v, "build is green") || strings.Contains(v, "other agent") || !strings.Contains(v, "Agent · Builder 1") {
		t.Fatalf("the pane does not show the owner's output:\n%s", v)
	}
	if len(s.tailCalls) != 1 || s.tailCalls[0] != "%1" {
		t.Fatalf("reads: %v", s.tailCalls)
	}
}

func TestAgentPaneAmbiguous(t *testing.T) {
	m, s := agentBoard(t, 1)
	s.panes = append(s.panes, factory.AgentPane{Pane: "%9", Name: "Twin", TeamID: 3, SlotID: 11})
	settleAgent(m)
	if v := m.view(); !strings.Contains(v, "Several agents match; press m to choose") || len(s.tailCalls) != 0 {
		t.Fatalf("two matches are not said to be ambiguous (%v):\n%s", s.tailCalls, v)
	}
}

func TestAgentPaneClearsOnSelectionChange(t *testing.T) {
	m, s := agentBoard(t, 2)
	s.tailFor = map[string]string{"%1": "agent one says hello", "%2": "agent two"}
	settleAgent(m)
	if v := m.view(); !strings.Contains(v, "agent one says hello") {
		t.Fatalf("the first output is not shown:\n%s", v)
	}
	m.key("shift+down", epoch)
	if v := m.view(); strings.Contains(v, "agent one") || !strings.Contains(v, "Reading agent output…") {
		t.Fatalf("the old agent's text stays until a new read returns:\n%s", v)
	}
}

// boardTick delivers a board read through Update, as the program does, and then the commands it starts.
// The interval is short so that the timer Update schedules does not hold the test.
func boardTick(m *model) {
	m.interval = time.Millisecond
	m.start(board)
	_, cmd := m.Update(result{resource: board, ticket: m.reads[board].ticket, page: page(m.page.Items...)})
	deliverAgent(m, cmd)
}

func TestAgentPaneDiscoversOncePerSelection(t *testing.T) {
	m, s := agentBoard(t, 2)
	settleAgent(m) // finds the agent, and reads its output once
	for range 3 {
		boardTick(m)
	}
	if s.panesCalls != 1 || len(s.tailCalls) != 4 {
		t.Fatalf("three board reads on one item made %d discoveries and %d output reads, want 1 and 4", s.panesCalls, len(s.tailCalls))
	}
	// A read that is still running is not started twice.
	cmd := m.agentTick()
	if again := m.agentTick(); cmd == nil || again != nil {
		t.Fatal("a second read started while one was running")
	}
	deliverAgent(m, cmd)
	// A frozen board and a closed pane read nothing.
	before := len(s.tailCalls)
	m.frozen = true
	boardTick(m)
	m.frozen = false
	m.key("L", epoch)
	boardTick(m)
	if len(s.tailCalls) != before || s.panesCalls != 1 {
		t.Fatalf("a frozen board or a closed pane read (%d reads, %d discoveries)", len(s.tailCalls), s.panesCalls)
	}
	// A new selection discovers again, once.
	m.key("L", epoch)
	m.key("shift+down", epoch)
	settleAgent(m)
	boardTick(m)
	if s.panesCalls != 2 {
		t.Fatalf("a new selection made %d discoveries in all", s.panesCalls)
	}
}

func TestAgentPaneLateResultFromAnotherItemIsDropped(t *testing.T) {
	m, s := agentBoard(t, 2)
	s.tailFor = map[string]string{"%1": "late text of agent one", "%2": "text of agent two"}
	first := m.apane
	found := m.settled(settleMsg{m.ticket})().(agentFound)
	late := m.receiveAgentFound(found)() // the read for agent one, not yet delivered
	m.key("shift+down", epoch)
	m.receiveAgentTail(late.(agentTail))
	if v := m.view(); strings.Contains(v, "late text") || m.apane == first {
		t.Fatalf("output of another item was shown:\n%s", v)
	}
	settleAgent(m)
	if v := m.view(); !strings.Contains(v, "text of agent two") || strings.Contains(v, "late text") {
		t.Fatalf("the new item does not show its own output:\n%s", v)
	}
}

func TestAgentPaneFailedReadIsRed(t *testing.T) {
	m, s := agentBoard(t, 1)
	s.tailErr = errors.New("preview not captured")
	settleAgent(m)
	if v := m.view(); !strings.Contains(v, "preview not captured") || !strings.Contains(v, "r retry") {
		t.Fatalf("a failed read is not shown with a retry:\n%s", v)
	}
	withColour(t, true)
	rows := agentPaneBody(m.screen(epoch), ink(true), 60, 10)
	if want := ink(true).apply(stateStyle(meaningFailed), "preview not captured"); !strings.Contains(strings.Join(rows, "\n"), want) {
		t.Fatalf("a failed read is not in the failed tone: %q", rows)
	}
	s.tailErr = nil
	deliverAgent(m, mustCmd(t, m, "r"))
	if v := m.view(); !strings.Contains(v, "output of the agent") {
		t.Fatalf("r did not read again:\n%s", v)
	}
}

// mustCmd presses a key and says the pane started something.
func mustCmd(t *testing.T, m *model, key string) tea.Cmd {
	t.Helper()
	cmd := m.key(key, epoch)
	if cmd == nil {
		t.Fatalf("%s started nothing", key)
	}
	return cmd
}

func TestAgentPaneHostileText(t *testing.T) {
	m, s := agentBoard(t, 1)
	s.tailText = "ok\n\x1b]52;c;aGk=\x07clip\x1b[2Jscreen\x1b]0;title\x07\u009d0;x\u009c\u202e\x07end"
	s.panes[0].Name = "Build\x1b]52;c;aGk=\x07er"
	settleAgent(m)
	v := m.view()
	for _, bad := range []string{"\x1b", "\x07", "\u202e", "\u009d", "\u009c"} {
		if strings.Contains(v, bad) {
			t.Fatalf("the screen holds %q from untrusted text:\n%q", bad, v)
		}
	}
	if !strings.Contains(v, "ok") || !strings.Contains(v, "end") {
		t.Fatalf("the output lost its text:\n%s", v)
	}
}

func TestAgentPaneMarkersAndScroll(t *testing.T) {
	m, s := agentBoard(t, 1)
	m.height = 24
	var lines []string
	for i := range 300 {
		lines = append(lines, fmt.Sprintf("log line %03d", i))
	}
	s.tailText = strings.Join(lines, "\n")
	settleAgent(m)
	if v := m.view(); !strings.Contains(v, "▲ more above") || strings.Contains(v, "▼") || !strings.Contains(v, "log line 299") {
		t.Fatalf("the pane does not start at the newest lines:\n%s", v)
	}
	m.key("up", epoch)
	if v := m.view(); !strings.Contains(v, "▲▼ more above and below") {
		t.Fatalf("a scrolled pane does not say there is more both ways:\n%s", v)
	}
	m.key("home", epoch)
	if v := m.view(); !strings.Contains(v, "▼ more below") || strings.Contains(v, "▲") || !strings.Contains(v, "log line 000") {
		t.Fatalf("the start of the output shows no marker below:\n%s", v)
	}
	// While it is scrolled up, new output does not pull it down. At the end, it follows.
	s.tailText += "\nlog line 300"
	deliverAgent(m, m.agentTick())
	if v := m.view(); strings.Contains(v, "log line 300") {
		t.Fatalf("new output moved a scrolled pane:\n%s", v)
	}
	m.key("end", epoch)
	s.tailText += "\nlog line 301"
	deliverAgent(m, m.agentTick())
	if v := m.view(); !strings.Contains(v, "log line 301") {
		t.Fatalf("a pane at the end does not follow the output:\n%s", v)
	}
}

func TestAgentPaneFooterKeysAllWork(t *testing.T) {
	long := strings.Repeat("a line of output\n", 80)
	for _, tc := range []struct {
		name  string
		setup func(m *model, s *script)
		offer []string
		deny  []string
		press [][2]string
	}{
		{"output", func(m *model, s *script) { s.tailText = long; settleAgent(m) },
			[]string{"↑/↓ scroll", "r refresh", "m choose agent"}, nil, [][2]string{{"up", "scroll"}, {"r", "read"}, {"m", "picker"}}},
		{"reading", func(m *model, s *script) {}, []string{"m choose agent"}, []string{"↑/↓ scroll"}, [][2]string{{"m", "picker"}}},
		{"no match", func(m *model, s *script) { s.panes = nil; settleAgent(m) },
			[]string{"m choose agent"}, []string{"↑/↓ scroll"}, [][2]string{{"r", "read"}, {"m", "picker"}}}, // r is the board's refresh here
		{"failed", func(m *model, s *script) { s.tailErr = errors.New("not captured"); settleAgent(m) },
			[]string{"r refresh", "m choose agent"}, []string{"↑/↓ scroll"}, [][2]string{{"r", "read"}, {"m", "picker"}}},
		{"no owner", func(m *model, s *script) { m.selected.work.OwnerSlotID = 0; m.followIssue() },
			[]string{"m choose agent"}, []string{"↑/↓ scroll"}, [][2]string{{"r", "read"}, {"m", "picker"}}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			m, s := agentBoard(t, 1)
			m.width, m.height = 200, 40
			tc.setup(m, s)
			v := m.view()
			for _, k := range tc.offer {
				if !strings.Contains(v, k) {
					t.Fatalf("the footer does not offer %q:\n%s", k, v)
				}
			}
			for _, k := range tc.deny {
				if strings.Contains(v, k) {
					t.Fatalf("the footer offers %q, which does nothing here:\n%s", k, v)
				}
			}
			for _, kw := range tc.press {
				before := *m.apane
				cmd := m.key(kw[0], epoch)
				switch kw[1] {
				case "scroll":
					if m.apane.offset == before.offset {
						t.Errorf("%s did not scroll", kw[0])
					}
				case "read", "picker":
					if cmd == nil {
						t.Errorf("%s started nothing", kw[0])
					}
				}
				if kw[1] == "picker" {
					m.closeAgents()
				}
			}
		})
	}
}

func TestAgentPaneGoldens(t *testing.T) {
	for _, tc := range []struct {
		name  string
		setup func(m *model, s *script)
	}{
		{"agent_pane_output", func(m *model, s *script) {
			var lines []string
			for i := range 60 {
				lines = append(lines, fmt.Sprintf("$ step %02d done", i))
			}
			s.tailText = strings.Join(lines, "\n")
			settleAgent(m)
		}},
		{"agent_pane_no_agent", func(m *model, s *script) { s.panes = nil; settleAgent(m) }},
		{"agent_pane_failed", func(m *model, s *script) {
			s.tailErr = errors.New("Agent Bridge preview is not available")
			settleAgent(m)
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			m, s := agentBoard(t, 3)
			tc.setup(m, s)
			assertGolden(t, tc.name, render(m.screen(epoch)))
		})
	}
}
