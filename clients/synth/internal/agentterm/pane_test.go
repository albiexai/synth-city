package agentterm

import (
	"bytes"
	"context"
	"flag"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"charm.land/cvt"
	"github.com/charmbracelet/x/ansi"
)

var update = flag.Bool("update", false, "rewrite the golden files in testdata")

// localWindow is the person's terminal: a second emulator that reads what the client writes.
func localWindow(t *testing.T, cols, rows int) *cvt.Emulator {
	t.Helper()
	window := cvt.NewEmulator(cols, rows)
	go io.Copy(io.Discard, window)
	t.Cleanup(func() { window.Close() })
	return window
}

// shown is the window's text row by row, and where its cursor stands (from 0).
func shown(window *cvt.Emulator) string {
	rows := strings.Split(ansi.Strip(window.Render()), "\n")
	for i := range rows {
		rows[i] = strings.TrimRight(rows[i], " ")
	}
	cursor := window.CursorPosition()
	return fmt.Sprintf("%s\ncursor %d,%d\n", strings.Join(rows, "\n"), cursor.X, cursor.Y)
}

// picture is a screen as the controller sends it: clear, the rows, then the cursor (from 1).
func picture(rows []string, row, col int) []byte {
	return fmt.Appendf(nil, "\x1b[0m\x1b[H\x1b[2J%s\x1b[0m\x1b[%d;%dH", strings.Join(rows, "\r\n"), row, col)
}

// pane80x24 has a full-width rule around its input line, which is row 22 of 24.
func pane80x24() []byte {
	rows := make([]string, 24)
	for i := range rows {
		rows[i] = fmt.Sprintf("line %02d", i+1)
	}
	rule := strings.Repeat("-", 79) + "|"
	rows[20], rows[21], rows[22], rows[23] = rule, "> ", rule, "status"
	return picture(rows, 22, 3)
}

// liveOutput scrolls the pane at its last row, which moves the input line up, then types there.
var liveOutput = []byte("\x1b[24;1H\nnew status\x1b[21;3Hhello")

// paneStream plays a Supervisor's output and then ends.
type paneStream struct {
	*testStream
	cols, rows int
}

func (s paneStream) PaneSize() (int, int) { return s.cols, s.rows }

func TestPaneViewKeepsTextOnTheInputLine(t *testing.T) {
	for _, tc := range []struct {
		golden     string
		cols, rows int
	}{{"pane_window_smaller", 40, 10}, {"pane_window_larger", 120, 40}} {
		t.Run(tc.golden, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(t.Context(), 3*time.Second)
			defer cancel()
			reader, _ := pipeInput(t)
			frames := [][]byte{pane80x24(), liveOutput}
			s := paneStream{&testStream{closed: make(chan struct{}), sizes: make(chan [2]int, 1)}, 80, 24}
			s.read = func() ([]byte, error) {
				next := frames[0]
				if frames = frames[1:]; len(frames) == 0 {
					return next, io.EOF
				}
				return next, nil
			}
			var out bytes.Buffer
			terminal := Terminal{ctx: ctx, out: &out}
			if err := terminal.relay(reader, s, func() (int, int, error) { return tc.cols, tc.rows, nil }, nil); err != nil {
				t.Fatal(err)
			}
			window := localWindow(t, tc.cols, tc.rows)
			window.Write(out.Bytes())
			got, path := shown(window), filepath.Join("testdata", tc.golden+".golden")
			if *update {
				if err := os.WriteFile(path, []byte(got), 0o644); err != nil {
					t.Fatal(err)
				}
			}
			want, err := os.ReadFile(path)
			if err != nil {
				t.Fatal(err)
			}
			if got != string(want) {
				t.Errorf("window:\n%s\nwant:\n%s", got, want)
			}
		})
	}
}

// view is a paneView on a window, with a pane size that the test changes.
func view(out io.Writer, cols, rows *int) *paneView {
	v := newPaneView(out, nil)
	v.paneSize = func() (int, int) { return *cols, *rows }
	return v
}

func TestPaneViewFollowsTheWindowAndThePaneSize(t *testing.T) {
	cols, rows := 80, 24
	window := localWindow(t, 40, 10)
	v := view(window, &cols, &rows)
	line := func(y int) string { return strings.Split(shown(window), "\n")[y] }
	v.window(40, 10)
	v.Write(pane80x24())
	if line(9) != ">" {
		t.Fatalf("the input line is not in the smaller window:\n%s", shown(window))
	}
	window.Resize(100, 30)
	v.window(100, 30) // no new output: the resize alone draws the whole pane
	if line(0) != "line 01" || line(21) != ">" || line(23) != "status" {
		t.Fatalf("after the window grew:\n%s", shown(window))
	}
	cols, rows = 60, 12 // the pane changed: the controller sends the size, then a new picture
	v.Write(picture([]string{"short pane", "> "}, 2, 3))
	v.Write([]byte("typed\x1b[12;1H\nlast"))
	if line(0) != "> typed" || line(11) != "last" || line(21) != "" {
		t.Fatalf("after the pane changed size:\n%s", shown(window))
	}
}

// Guard: a row of the pane never reaches past the window, and the window does not wrap it.
func TestPaneViewCutsEachRowToTheWindow(t *testing.T) {
	cols, rows := 80, 24
	window := localWindow(t, 30, 6) // wider than the view is told, so an uncut row shows
	wraps := []bool{}
	window.SetCallbacks(cvt.Callbacks{
		EnableMode: func(m ansi.Mode) {
			if m == ansi.ModeAutoWrap {
				wraps = append(wraps, true)
			}
		},
		DisableMode: func(m ansi.Mode) {
			if m == ansi.ModeAutoWrap {
				wraps = append(wraps, false)
			}
		},
	})
	v := view(window, &cols, &rows)
	v.window(10, 4)
	// The cursor is at column 12: the view shows columns 3 to 12, and both edges cut a wide character.
	v.Write(picture([]string{"ab漢cdefghij漢zzz", strings.Repeat("x", 80)}, 1, 13))
	if got := shown(window); !strings.HasPrefix(got, " cdefghij\n"+strings.Repeat("x", 10)+"\n") {
		t.Fatalf("window:\n%s", got)
	}
	if err := v.close(); err != nil {
		t.Fatal(err)
	}
	if fmt.Sprint(wraps) != "[false true]" {
		t.Errorf("the window's wrap mode went %v, want off and then on again", wraps)
	}
}

// Guard: of the pane's control sequences, only key modes and the bell reach the window.
func TestPaneViewPassesOnlyAllowedSequences(t *testing.T) {
	cols, rows := 80, 24
	var out bytes.Buffer
	v := view(&out, &cols, &rows)
	v.window(80, 24)
	v.Write([]byte("\x1b]0;a title\a\x1b]52;c;c2VjcmV0\a\x1b[c\x1b[6n\x1b[?1000h\x1b[?1006h" +
		"\x1b[?2004h\x1b[?1h\x1b=\x1b[?1004h\atext"))
	got := out.String()
	for _, want := range []string{"\x1b[?2004h", "\x1b[?1h", "\x1b=", "\x1b[?1004h", "\a", "text"} {
		if !strings.Contains(got, want) {
			t.Errorf("%q did not reach the window: %q", want, got)
		}
	}
	for _, never := range []string{"a title", "]52", "\x1b[c", "\x1b[6n", "?1000", "?1006"} {
		if strings.Contains(got, never) {
			t.Errorf("%q reached the window: %q", never, got)
		}
	}
	out.Reset()
	v.Write([]byte("\x1b[?2004l"))
	if !strings.Contains(out.String(), "\x1b[?2004l") {
		t.Errorf("the end of bracketed paste did not reach the window: %q", out.String())
	}
}

// A v4.6 factory tells no size: every byte reaches the window as it is.
func TestPaneViewLeavesOutputAloneWithoutASize(t *testing.T) {
	cols, rows := 0, 0
	var out bytes.Buffer
	v := view(&out, &cols, &rows)
	v.window(40, 10)
	raw := append(pane80x24(), "\x1b]0;a title\a\x1b[6n"...)
	v.Write(raw)
	if err := v.close(); err != nil || !bytes.Equal(out.Bytes(), raw) {
		t.Errorf("err %v, output %q", err, out.Bytes())
	}
}

// A frame can begin with the accent of the letter that ended the frame before.
func TestPaneViewAddsALateAccentToItsLetter(t *testing.T) {
	x := strings.Repeat("x", 20)
	for name, c := range map[string]struct {
		frames []string
		rows   string // the first rows of the window
	}{
		"in the last column":  {[]string{x, "\u0301", "\r\nnext"}, x + "\u0301\nnext\n"},
		"after a word":        {[]string{"cafe", "\u0301"}, "cafe\u0301\n"},
		"before more text":    {[]string{x[:19], "\u0301y\r\nnext"}, x[:19] + "\u0301y\nnext\n"},
		"on a wide letter":    {[]string{x[:18] + "漢", "\u0301", "\r\nnext"}, x[:18] + "漢\u0301\nnext\n"},
		"after a move":        {[]string{"abc\x1b[1;2H", "\u0301"}, "a\u0301bc\n"},
		"a cut accent":        {[]string{x + "\xcc", "\x81\r\nnext"}, x + "\u0301\nnext\n"},
		"a cut letter":        {[]string{"caf\xc3", "\xa9"}, "café\n"},
		"in the first column": {[]string{"\u0301", "a"}, "a\n"},
		"joiner and controls": {[]string{x, "\u200d\u202e", "\r\nnext"}, x + "\nnext\n"},
		"a late emoji form":   {[]string{"☝", "\ufe0f", "x"}, "☝x\n"},
		"inside a title":      {[]string{"ab\x1b]0;t", "\u0301\a", "c"}, "abc\n"},
	} {
		cols, rows := 20, 4
		window := localWindow(t, cols, rows)
		v := view(window, &cols, &rows)
		v.window(cols, rows)
		for _, frame := range c.frames {
			if _, err := v.Write([]byte(frame)); err != nil {
				t.Fatal(err)
			}
		}
		if got := shown(window); !strings.HasPrefix(got, c.rows) {
			t.Errorf("%s:\n%q\nwant it to begin %q", name, got, c.rows)
		}
	}
	cols, rows := 20, 4
	v := view(io.Discard, &cols, &rows)
	v.Write([]byte("e"))
	for range 100 {
		v.Write([]byte("\u0301"))
	}
	if got := v.screen.CellAt(0, 0).Content; len(got) > cellBytes || !strings.HasPrefix(got, "e\u0301") {
		t.Errorf("one cell holds %d bytes", len(got))
	}
}

// The repair reads two fields of the pinned library. An update that renames them fails here.
func TestPaneViewReadsTheScreenLibrary(t *testing.T) {
	screen := localWindow(t, 4, 2)
	for _, step := range []struct {
		output          string
		pending, ground bool
	}{{"abc", false, true}, {"d", true, true}, {"\x1b]0;", true, false}, {"\a", true, true}, {"\r", false, true}} {
		screen.Write([]byte(step.output))
		if pending, ground, ok := screenState(screen); !ok || pending != step.pending || ground != step.ground {
			t.Errorf("after %q: pending %v, ground %v, ok %v", step.output, pending, ground, ok)
		}
	}
}

// Guard: a library without the fields, or with other kinds, turns the repair off and no more.
func TestPaneViewSkipsTheRepairWithoutTheFields(t *testing.T) {
	type state struct{ state int }
	for name, screen := range map[string]any{
		"nothing":   &struct{}{},
		"no parser": &struct{ atPhantom bool }{},
		"nil parser": &struct {
			atPhantom bool
			parser    *state
		}{},
		"other kinds": &struct {
			atPhantom bool
			parser    *state
		}{parser: &state{}},
		"not a struct": 7,
	} {
		if _, _, ok := screenState(screen); ok {
			t.Errorf("%s: read as a screen", name)
		}
	}
}

// chunks gives one part at each read, as a terminal does.
type chunks []string

func (c *chunks) Read(p []byte) (int, error) {
	if len(*c) == 0 {
		return 0, io.EOF
	}
	n := copy(p, (*c)[0])
	*c = (*c)[1:]
	return n, nil
}

// reads is what each read of the keyboard gives to the pane.
func reads(v *paneView, parts ...string) []string {
	input := chunks(parts)
	k := &keyReader{in: &input, view: v}
	var got []string
	for p := make([]byte, 64); ; {
		n, err := k.Read(p)
		if n > 0 {
			got = append(got, string(p[:n]))
		}
		if err != nil {
			return got
		}
	}
}

// Guard: the view changes the wheel only when the terminal says that it can give it back.
func TestPaneViewTurnsAlternateScrollOffAndBack(t *testing.T) {
	const off, on = "\x1b[?1007l", "\x1b[?1007h"
	for name, c := range map[string]struct {
		keys    []string
		changed bool
	}{
		"on":                {[]string{"\x1b[?1007;1$y"}, true},
		"on, in two reads":  {[]string{"\x1b[?10", "07;1$y"}, true},
		"off":               {[]string{"\x1b[?1007;2$y"}, false},
		"unknown":           {[]string{"\x1b[?1007;0$y"}, false},
		"permanently on":    {[]string{"\x1b[?1007;3$y"}, false},
		"no answer":         {nil, false},
		"half of an answer": {[]string{"\x1b[?1007;1"}, false},
	} {
		cols, rows := 20, 4
		var out bytes.Buffer
		v := view(&out, &cols, &rows)
		v.window(cols, rows)
		v.Write([]byte("text"))
		if !strings.Contains(out.String(), "\x1b[?1007$p") || strings.Contains(out.String(), off) {
			t.Errorf("%s: before the answer: %q", name, out.String())
		}
		reads(v, c.keys...)
		if strings.Contains(out.String(), off) != c.changed || strings.Contains(out.String(), on) {
			t.Errorf("%s: after the answer: %q", name, out.String())
		}
		out.Reset()
		if err := v.close(); err != nil || strings.Contains(out.String(), on) != c.changed || strings.Contains(out.String(), off) {
			t.Errorf("%s: at the end: %q %v", name, out.String(), err)
		}
	}
}

func TestKeyReaderTakesOnlyTheAnswer(t *testing.T) {
	const answer = "\x1b[?1007;2$y"
	for name, c := range map[string]struct{ parts, want []string }{
		"keys around it":  {[]string{"ab" + answer + "cd"}, []string{"abcd"}},
		"split":           {[]string{"ab\x1b[?1007;", "2$ycd"}, []string{"ab", "cd"}},
		"Esc is not held": {[]string{"\x1b", "\x1b[", "\x1b[A"}, []string{"\x1b", "\x1b[", "\x1b[A"}},
		"not the answer":  {[]string{"\x1b[?1", "x"}, []string{"\x1b[?1x"}},
		"only the first":  {[]string{answer, answer}, []string{answer}},
		"held at the end": {[]string{"a\x1b[?10"}, []string{"a", "\x1b[?10"}},
		"another reply":   {[]string{"\x1b[?2004;1$y"}, []string{"\x1b[?2004;1$y"}},
	} {
		cols, rows := 20, 4
		v := view(io.Discard, &cols, &rows)
		v.Write([]byte("text"))
		if got := reads(v, c.parts...); !slices.Equal(got, c.want) {
			t.Errorf("%s: got %q, want %q", name, got, c.want)
		}
	}
	// A view that asked nothing, as with a v4.6 controller, takes nothing.
	cols, rows := 0, 0
	v := view(io.Discard, &cols, &rows)
	v.Write([]byte("text"))
	if got := reads(v, "\x1b[?10", answer); !slices.Equal(got, []string{"\x1b[?10", answer}) {
		t.Errorf("without a question: %q", got)
	}
}
