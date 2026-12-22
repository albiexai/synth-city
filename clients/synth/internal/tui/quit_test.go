package tui

import (
	"strings"
	"testing"

	tea "charm.land/bubbletea/v2"
)

func quits(cmd tea.Cmd) bool {
	if cmd == nil {
		return false
	}
	_, ok := cmd().(tea.QuitMsg)
	return ok
}

// q asks first. y and Enter quit; any other key closes the question and nothing behind it changes.
func TestQuitAsksBeforeQuitting(t *testing.T) {
	for _, tc := range []struct {
		key  string
		quit bool
	}{{"y", true}, {"enter", true}, {"n", false}, {"esc", false}, {"x", false}, {"down", false}} {
		t.Run(tc.key, func(t *testing.T) {
			t.Setenv("NO_COLOR", "1")
			m, _ := testModel(t, 0)
			m.width, m.height = 80, 12
			sendPage(m, epoch, row(37, "active"), row(38, "queued"))
			before := m.view()
			if cmd := m.key("q", epoch); cmd != nil || !strings.Contains(m.view(), "Quit synth?") {
				t.Fatalf("q did not ask (cmd %v):\n%s", cmd, m.view())
			}
			if got := m.key(tc.key, epoch); quits(got) != tc.quit {
				t.Fatalf("%q: quit is %v, want %v", tc.key, quits(got), tc.quit)
			}
			if !tc.quit && (strings.Contains(m.view(), "Quit synth?") || m.view() != before) {
				t.Fatalf("the question stayed, or the board behind it changed:\n%s", m.view())
			}
		})
	}
}

// Ctrl-C is the immediate escape: no question.
func TestCtrlCQuitsAtOnce(t *testing.T) {
	m, _ := testModel(t, 0)
	if !quits(m.key("ctrl+c", epoch)) || m.quitAsk {
		t.Fatal("ctrl+c did not quit at once")
	}
	m, _ = testModel(t, 0)
	m.key("q", epoch)
	if !quits(m.key("ctrl+c", epoch)) {
		t.Fatal("ctrl+c did not quit while the question was open")
	}
}

// Text entry keeps q: the finder takes it as it takes any letter, and the question never opens.
func TestQInTheFinderIsNotAQuit(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	open := func(key string) *model {
		m, _ := testModel(t, 0)
		m.width, m.height = 80, 12
		sendPage(m, epoch, row(37, "active"))
		m.key("/", epoch)
		if cmd := m.key(key, epoch); quits(cmd) {
			t.Fatalf("%q in the finder quit", key)
		}
		return m
	}
	m, other := open("q"), open("x")
	if m.search == nil || m.quitAsk || strings.Contains(m.view(), "Quit synth?") {
		t.Fatalf("q in the finder closed it or asked to quit:\n%s", m.view())
	}
	if m.view() != other.view() {
		t.Fatalf("the finder shows q differently from another letter:\n%s\n---\n%s", m.view(), other.view())
	}
}

// Esc on a sub-screen is back, as before. It does not ask to quit.
func TestEscOnASubScreenIsBackNotTheQuitQuestion(t *testing.T) {
	m, _ := testModel(t, 0)
	m.width, m.height = 80, 12
	sendPage(m, epoch, row(37, "active"))
	m.key("enter", epoch)
	m.key("esc", epoch)
	if m.quitAsk || strings.Contains(m.view(), "Quit synth?") {
		t.Fatalf("esc asked to quit:\n%s", m.view())
	}
}

// The Factories screen asks the same way. In the add form q is text.
func TestFactoriesAskBeforeQuitting(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	key := func(p *FactoryPicker, k string) tea.Cmd {
		_, cmd := p.Update(tea.KeyPressMsg{Code: []rune(k)[0], Text: k})
		return cmd
	}
	named := func(p *FactoryPicker, code rune) tea.Cmd { _, cmd := p.Update(tea.KeyPressMsg{Code: code}); return cmd }
	for _, tc := range []struct {
		name string
		send func(p *FactoryPicker) tea.Cmd
		quit bool
	}{
		{"y", func(p *FactoryPicker) tea.Cmd { return key(p, "y") }, true},
		{"enter", func(p *FactoryPicker) tea.Cmd { return named(p, tea.KeyEnter) }, true},
		{"n", func(p *FactoryPicker) tea.Cmd { return key(p, "n") }, false},
		{"esc", func(p *FactoryPicker) tea.Cmd { return named(p, tea.KeyEscape) }, false},
		{"other key", func(p *FactoryPicker) tea.Cmd { return key(p, "a") }, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p := factoriesViewPicker()
			p.height = 12
			p.note = "Could not remove the factory." // the last action's result stays behind the question
			before := p.view()
			if cmd := key(p, "q"); cmd != nil || !strings.Contains(p.view(), "Quit synth?") {
				t.Fatalf("q did not ask (cmd %v):\n%s", cmd, p.view())
			}
			if got := tc.send(p); quits(got) != tc.quit {
				t.Fatalf("quit is %v, want %v", quits(got), tc.quit)
			}
			if !tc.quit && (p.view() != before || !strings.Contains(p.view(), "Could not remove the factory.")) {
				t.Fatalf("the screen changed after the question closed:\n%s", p.view())
			}
		})
	}
	p := factoriesViewPicker()
	p.height = 12
	assertGolden(t, "factories_quit", func() string { key(p, "q"); return p.view() }())
	// Ctrl-C quits at once, with no question.
	p = factoriesViewPicker()
	if _, cmd := p.Update(tea.KeyPressMsg{Code: 'c', Mod: tea.ModCtrl}); !quits(cmd) {
		t.Fatal("ctrl+c did not quit the Factories screen at once")
	}
	// In the add form q is a letter of the address.
	p = factoriesViewPicker()
	key(p, "a")
	p.input = ""
	if cmd := key(p, "q"); quits(cmd) || p.input != "q" || strings.Contains(p.view(), "Quit synth?") {
		t.Fatalf("q in the add form: input %q, quit %v", p.input, quits(cmd))
	}
}
