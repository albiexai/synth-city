package agentterm

import (
	"bytes"
	"cmp"
	"fmt"
	"io"
	"reflect"
	"regexp"
	"slices"
	"strings"
	"sync"
	"unicode"
	"unicode/utf8"

	"charm.land/cvt"
	uv "github.com/charmbracelet/ultraviolet"
	"github.com/charmbracelet/x/ansi"
	"github.com/charmbracelet/x/ansi/parser"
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
	rest          []byte       // an incomplete character at the end of the last frame
	asked         bool         // the window's answer about the wheel is due
	wheelOff      bool         // the view turned alternate scroll off, so close turns it on
	closed        bool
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
	data := b
	if len(v.rest) > 0 {
		data, v.rest = append(v.rest, b...), nil
	}
	// The next frame completes a character that this one cuts. A whole letter is never kept.
	if n := cutRune(data); n > 0 {
		data, v.rest = data[:len(data)-n], slices.Clone(data[len(data)-n:])
	}
	if _, err := v.screen.Write(v.lateMarks(data)); err != nil {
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
	v.pass.WriteString("\x1b[?1049h\x1b[?7l" + wheelQuestion)
	v.asked = true
}

// cutRune is the number of bytes at the end of b that begin a character and do not finish it.
func cutRune(b []byte) int {
	for n := 1; n < utf8.UTFMax && n <= len(b); n++ {
		if tail := b[len(b)-n:]; utf8.RuneStart(tail[0]) {
			if utf8.FullRune(tail) {
				return 0
			}
			return n
		}
	}
	return 0
}

// cellBytes bounds the text of one cell, however many marks arrive for it.
const cellBytes = 32

// lateMarks takes the characters of width 0 that begin a frame. They belong to the letter
// before the cursor, which the screen has already printed: given to the screen, they are lost,
// and in the last column they move the view down a row. Marks go into that letter's cell.
// Other characters of width 0 are dropped: joiners and direction controls, and variation
// selectors, which can change the width of a letter that the screen has already placed.
func (v *paneView) lateMarks(b []byte) []byte {
	pending, ground, ok := screenState(v.screen)
	if !ok || !ground {
		return b
	}
	var marks []rune
	for len(b) > 0 {
		r, n := utf8.DecodeRune(b)
		if r < 0xa0 || r == utf8.RuneError || ansi.StringWidth(string(r)) != 0 {
			break
		}
		if (unicode.IsMark(r) && !unicode.Is(unicode.Variation_Selector, r)) || unicode.Is(unicode.Hangul, r) {
			marks = append(marks, r)
		}
		b = b[n:]
	}
	if len(marks) == 0 {
		return b
	}
	cursor := v.screen.CursorPosition()
	x := cursor.X
	if !pending {
		x-- // with a wrap pending, the cursor is still on the letter
	}
	for ; x >= 0; x-- {
		cell := v.screen.CellAt(x, cursor.Y)
		if cell == nil || cell.Width == 0 {
			continue // the second half of a wide letter
		}
		joined := *cell
		for _, r := range marks {
			if len(joined.Content)+utf8.RuneLen(r) <= cellBytes {
				joined.Content += string(r)
			}
		}
		v.screen.SetCell(x, cursor.Y, &joined)
		break
	}
	return b
}

// screenState reads two facts that the screen library does not export: whether a wrap is
// pending, and whether the screen is outside every escape sequence. ok is false when the
// library no longer has these fields, and then the output goes to the screen as it is.
func screenState(screen any) (pending, ground, ok bool) {
	e := reflect.Indirect(reflect.ValueOf(screen))
	if e.Kind() != reflect.Struct {
		return false, false, false
	}
	phantom, p := e.FieldByName("atPhantom"), reflect.Indirect(e.FieldByName("parser"))
	if phantom.Kind() != reflect.Bool || p.Kind() != reflect.Struct {
		return false, false, false
	}
	state := p.FieldByName("state")
	if state.Kind() != reflect.Uint8 {
		return false, false, false
	}
	return phantom.Bool(), state.Uint() == uint64(parser.GroundState), true
}

// Some terminals send the mouse wheel as arrow keys on the alternate screen (mode 1007), and
// the pane would get them. The view asks for the mode and changes it only when the answer says
// that it is on: 2 is off, 0 is unknown, 3 and 4 cannot change.
const (
	wheelQuestion = "\x1b[?1007$p"
	wheelAnswer   = "\x1b[?1007;" // then a digit and "$y"
)

var wheelReply = regexp.MustCompile(`\x1b\[\?1007;([0-4])\$y`)

// takeReply removes the window's answer from the keys. due is true while it has not come.
func (v *paneView) takeReply(keys []byte) (rest []byte, due bool, err error) {
	v.mu.Lock()
	defer v.mu.Unlock()
	if !v.asked {
		return keys, false, nil
	}
	m := wheelReply.FindSubmatchIndex(keys)
	if m == nil {
		return keys, true, nil
	}
	v.asked = false
	if keys[m[2]] == '1' && !v.closed {
		v.wheelOff = true
		_, err = io.WriteString(v.out, "\x1b[?1007l")
	}
	return append(keys[:m[0]], keys[m[1]:]...), false, err
}

// replyStarts reports that b is the beginning of the answer and not all of it. Fewer than three
// bytes can be a key, such as Esc, so they are not one.
func replyStarts(b []byte) bool {
	n := len(wheelAnswer)
	switch {
	case len(b) < 3 || len(b) >= n+3:
		return false
	case len(b) <= n:
		return strings.HasPrefix(wheelAnswer, string(b))
	}
	return string(b[:n]) == wheelAnswer && b[n] >= '0' && b[n] <= '4' && (len(b) == n+1 || b[n+1] == '$')
}

// keyReader is the keyboard without the window's answer, which also comes in as input.
type keyReader struct {
	in   io.Reader
	view *paneView
	held []byte // the beginning of an answer that came in two reads
}

func (k *keyReader) Read(p []byte) (int, error) {
	kept := copy(p, k.held)
	n, err := k.in.Read(p[kept:])
	k.held = nil
	keys, due, werr := k.view.takeReply(p[:kept+n])
	if due && err == nil {
		if at := bytes.LastIndexByte(keys, '\x1b'); at >= 0 && replyStarts(keys[at:]) {
			keys, k.held = keys[:at], slices.Clone(keys[at:])
		}
	}
	return len(keys), cmp.Or(err, werr)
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

// close lets the window wrap again, and gives the wheel back. Terminal.Run resets the other modes.
func (v *paneView) close() error {
	v.mu.Lock()
	defer v.mu.Unlock()
	if v.screen == nil {
		return nil
	}
	v.screen.Close()
	v.closed = true
	restore := "\x1b[?7h"
	if v.wheelOff {
		restore = "\x1b[?1007h" + restore
	}
	_, err := io.WriteString(v.out, restore)
	return err
}
