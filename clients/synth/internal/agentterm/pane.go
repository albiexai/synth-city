package agentterm

import (
	"bytes"
	"fmt"
	"io"
	"strings"
	"sync"

	"charm.land/cvt"
	uv "github.com/charmbracelet/ultraviolet"
	"github.com/charmbracelet/x/ansi"
)

// sizedStream is a stream whose remote pane has a size of its own, which the local window
// cannot change. PaneSize is 0, 0 while the size is unknown.
type sizedStream interface {
	PaneSize() (cols, rows int)
}

// paneView writes a stream's output to the local window. While the pane's size is unknown the
// bytes pass through. With a size, the view keeps a screen of exactly that size, so rows wrap and
// scroll as they do in the pane, and draws the part around the cursor that fits the window.
type paneView struct {
	out      io.Writer
	paneSize func() (cols, rows int)

	mu            sync.Mutex // guards the fields below: output and window changes both draw
	screen        *cvt.Emulator
	width, height int          // the local window
	drawn         []string     // the rows on the window now; nil draws all again
	pass          bytes.Buffer // what the next draw passes on to the window as it is
}

func newPaneView(out io.Writer, stream Stream) *paneView {
	v := &paneView{out: out, paneSize: func() (int, int) { return 0, 0 }}
	if s, ok := stream.(sizedStream); ok {
		v.paneSize = s.PaneSize
	}
	return v
}

// Write takes the pane's output. It runs on the goroutine that reads the stream.
func (v *paneView) Write(b []byte) (int, error) {
	cols, rows := v.paneSize()
	v.mu.Lock()
	defer v.mu.Unlock()
	if cols <= 0 || rows <= 0 {
		return v.out.Write(b)
	}
	switch {
	case v.screen == nil:
		v.start(cols, rows)
	case v.screen.Width() != cols || v.screen.Height() != rows:
		v.screen.Resize(cols, rows)
		v.drawn = nil
	}
	if _, err := v.screen.Write(b); err != nil {
		return 0, err
	}
	return len(b), v.draw()
}

func (v *paneView) start(cols, rows int) {
	v.screen = cvt.NewEmulator(cols, rows)
	// The controller's tmux answers the pane's questions. The answers of this screen are dropped,
	// and reading them keeps its Write from blocking.
	go io.Copy(io.Discard, v.screen)
	// Only modes that change what the keys send, and the bell, reach the window. Mouse reports
	// stay off: their positions would not be the pane's.
	mode := func(m ansi.Mode, on bool) {
		switch m {
		case ansi.ModeBracketedPaste, ansi.ModeCursorKeys, ansi.ModeFocusEvent:
			if on {
				v.pass.WriteString(ansi.SetMode(m))
			} else {
				v.pass.WriteString(ansi.ResetMode(m))
			}
		case ansi.ModeNumericKeypad:
			if on {
				v.pass.WriteString("\x1b=")
			} else {
				v.pass.WriteString("\x1b>")
			}
		}
	}
	v.screen.SetCallbacks(cvt.Callbacks{
		Bell:        func() { v.pass.WriteByte('\a') },
		EnableMode:  func(m ansi.Mode) { mode(m, true) },
		DisableMode: func(m ansi.Mode) { mode(m, false) },
	})
	// The window shows the view on its alternate screen and never wraps a row by itself.
	v.pass.WriteString("\x1b[?1049h\x1b[?7l")
}

// window takes the size of the local window.
func (v *paneView) window(cols, rows int) error {
	v.mu.Lock()
	defer v.mu.Unlock()
	v.width, v.height, v.drawn = cols, rows, nil
	if v.screen == nil {
		return nil
	}
	return v.draw()
}

// draw writes the rows that changed. The view starts at the pane's top left and moves only as
// far as it must to keep the cursor in the window.
func (v *paneView) draw() error {
	width, height := min(v.width, v.screen.Width()), min(v.height, v.screen.Height())
	if width <= 0 || height <= 0 {
		return nil // the window's size is not known yet
	}
	cursor := v.screen.CursorPosition()
	left, top := max(0, cursor.X-width+1), max(0, cursor.Y-height+1)
	view := uv.NewBuffer(width, height)
	for y := range height {
		for x := range width {
			// A wide character that an edge of the view cuts in two stays blank.
			if c := v.screen.CellAt(left+x, top+y); c != nil && c.Width > 0 && c.Width <= width-x {
				view.SetCell(x, y, c)
			}
		}
	}
	lines := strings.Split(view.Render(), "\n")
	var b bytes.Buffer
	b.WriteString("\x1b[?2026h\x1b[?25l") // one update, with no cursor moving over it
	b.Write(v.pass.Bytes())
	v.pass.Reset()
	all := len(v.drawn) != len(lines)
	if all {
		b.WriteString("\x1b[0m\x1b[2J")
	}
	for y, line := range lines {
		if all || line != v.drawn[y] {
			fmt.Fprintf(&b, "\x1b[%d;1H\x1b[0m\x1b[2K%s", y+1, line)
		}
	}
	v.drawn = lines
	fmt.Fprintf(&b, "\x1b[0m\x1b[%d;%dH", cursor.Y-top+1, cursor.X-left+1)
	if !v.screen.CursorHidden() {
		b.WriteString("\x1b[?25h")
	}
	b.WriteString("\x1b[?2026l")
	_, err := v.out.Write(b.Bytes())
	return err
}

// close lets the window wrap again. Terminal.Run resets the other modes.
func (v *paneView) close() error {
	v.mu.Lock()
	defer v.mu.Unlock()
	if v.screen == nil {
		return nil
	}
	v.screen.Close()
	_, err := io.WriteString(v.out, "\x1b[?7h")
	return err
}
