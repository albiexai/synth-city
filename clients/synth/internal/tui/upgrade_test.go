package tui

import (
	"image/color"
	"testing"

	tea "charm.land/bubbletea/v2"

	"synth.local/client/internal/factory"
)

func restoreBackground(t *testing.T) {
	t.Helper()
	t.Cleanup(func() { setBackground(true) })
	setBackground(true)
}

func TestBackgroundColorMsgReachesBoardAndPicker(t *testing.T) {
	restoreBackground(t)
	dark := accent.Render("x")
	for name, update := range map[string]func(){
		"board": func() {
			m, _ := testModel(t, 0)
			m.Update(tea.BackgroundColorMsg{Color: color.White})
		},
		"picker": func() {
			NewFactoryPicker(t.Context(), nil).Update(tea.BackgroundColorMsg{Color: color.White})
		},
	} {
		setBackground(true)
		update()
		if darkBackground || accent.Render("x") == dark {
			t.Errorf("%s: a white background left the dark styles (dark %v)", name, darkBackground)
		}
	}
	// A black background restores them.
	m, _ := testModel(t, 0)
	m.Update(tea.BackgroundColorMsg{Color: color.Black})
	if !darkBackground || accent.Render("x") != dark {
		t.Error("a black background did not restore the dark styles")
	}
}

func TestBoardAndPickerAskForTheBackgroundColour(t *testing.T) {
	m, _ := testModel(t, 0)
	if cmd := NewFactoryPicker(t.Context(), nil).Init(); cmd == nil {
		t.Error("the picker does not ask for the background colour")
	} else if _, ok := cmd().(tea.BackgroundColorMsg); ok {
		t.Error("the query answered without a terminal")
	}
	if m.begin() == nil || m.Init() == nil {
		t.Error("the board has no start commands")
	}
}

func TestSpaceKeyFreezesThroughUpdate(t *testing.T) {
	m, _ := testModel(t, 0)
	space := tea.KeyPressMsg{Code: tea.KeySpace, Text: " "}
	if got := space.String(); got != "space" {
		t.Fatalf("Bubble Tea names the space bar %q; the test no longer shows the mapping", got)
	}
	m.Update(space)
	if !m.frozen {
		t.Fatal("Space did not freeze the board")
	}
	m.Update(space)
	if m.frozen {
		t.Fatal("a second Space did not resume it")
	}
}

func TestPasteReachesFind(t *testing.T) {
	m, _ := testModel(t, 0)
	sendPage(m, epoch, row(1, "active"))
	m.key("/", epoch)
	if m.search == nil {
		t.Fatal("find did not open")
	}
	m.Update(tea.PasteMsg{Content: "2509"})
	if got := m.search.input; got != "2509" {
		t.Fatalf("find holds %q", got)
	}
	// A paste with find closed goes nowhere.
	m.key("esc", epoch)
	m.Update(tea.PasteMsg{Content: "2509"})
	if m.search != nil {
		t.Fatal("a paste opened find")
	}
}

func TestPasteReachesThePickerAddress(t *testing.T) {
	p := NewFactoryPicker(t.Context(), []factory.KnownFactory{})
	p.Update(tea.KeyPressMsg{Code: 'a', Text: "a"})
	p.Update(tea.PasteMsg{Content: "http://127.0.0.1:8000"})
	if p.input != "http://127.0.0.1:8000" {
		t.Fatalf("the address holds %q", p.input)
	}
	p.Update(tea.PasteMsg{Content: string(make([]byte, 600))})
	if p.mode != "" || p.input != "" || p.note == "" {
		t.Fatal("an over-long paste was kept")
	}
}

// tea.WithAltScreen() is gone from main, so View is what keeps the board and
// the picker on the alternate screen, off the normal screen and its scrollback.
func TestViewsAskForTheAlternateScreenAndCarryTheRender(t *testing.T) {
	m, _ := testModel(t, 0)
	m.width, m.height = 80, 12
	sendPage(m, epoch, row(1, "active"))
	board := m.View()
	if !board.AltScreen || board.Content != m.view() || board.Content == "" {
		t.Errorf("board view: alternate screen %v, content matches %v", board.AltScreen, board.Content == m.view())
	}
	p := NewFactoryPicker(t.Context(), nil)
	p.Update(tea.WindowSizeMsg{Width: 80, Height: 24})
	picker := p.View()
	if !picker.AltScreen || picker.Content != p.view() || picker.Content == "" {
		t.Errorf("picker view: alternate screen %v, content matches %v", picker.AltScreen, picker.Content == p.view())
	}
}
