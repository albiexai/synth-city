package agentterm

import (
	"bytes"
	"context"
	"flag"
	"fmt"
	"io"
	"os"
	"path/filepath"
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
