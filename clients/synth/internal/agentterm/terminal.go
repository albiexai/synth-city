// Package agentterm lends a local terminal to an Agent Bridge PTY stream.
package agentterm

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"sync"
	"time"

	tea "charm.land/bubbletea/v2"
	"github.com/muesli/cancelreader"
	"golang.org/x/term"
)

// ValidPane accepts only tmux pane IDs, not session names or target expressions.
func ValidPane(pane string) bool {
	if len(pane) < 2 || pane[0] != '%' {
		return false
	}
	for i := 1; i < len(pane); i++ {
		if pane[i] < '0' || pane[i] > '9' {
			return false
		}
	}
	return true
}

// Stream is a single PTY attachment. Close must interrupt outstanding operations.
// Writes (input and resize) are serialized; a read can run concurrently.
type Stream interface {
	ReadOutput() ([]byte, error)
	WriteInput([]byte) error
	Resize(rows, cols int) error
	Close() error
}

// Terminal runs while Bubble Tea has released its terminal and stopped reading input.
type Terminal struct {
	ctx         context.Context
	dial        func(context.Context) (Stream, error)
	interactive bool
	in          io.Reader
	out, stderr io.Writer
}

var _ tea.ExecCommand = (*Terminal)(nil)

func New(ctx context.Context, dial func(context.Context) (Stream, error), interactive bool) *Terminal {
	return &Terminal{ctx: ctx, dial: dial, interactive: interactive}
}

func (t *Terminal) SetStdin(r io.Reader) {
	if t.in == nil {
		t.in = r
	}
}

func (t *Terminal) SetStdout(w io.Writer) {
	if t.out == nil {
		t.out = w
	}
}

func (t *Terminal) SetStderr(w io.Writer) {
	if t.stderr == nil {
		t.stderr = w
	}
}

func (t *Terminal) Run() (err error) {
	t.SetStdin(os.Stdin)
	t.SetStdout(os.Stdout)
	t.SetStderr(os.Stderr)
	file, ok := t.in.(cancelreader.File)
	if !ok || !term.IsTerminal(int(file.Fd())) {
		return errors.New("agent attachment requires a terminal on stdin")
	}
	fd := int(file.Fd())
	reader, err := cancelreader.NewReader(file)
	if err != nil {
		return err
	}
	defer reader.Close()
	preamble(t.stderr, t.interactive)
	shown := time.Now()
	stream, err := t.dial(t.ctx)
	if err != nil {
		return err
	}
	state, err := term.MakeRaw(fd)
	if err != nil {
		stream.Close()
		return err
	}
	defer func() {
		// A local detach cuts off tmux before its terminal cleanup sequence. Leave
		// application keypad, mouse/focus reporting, paste and alternate screen
		// modes before Bubble Tea reacquires the terminal. CAN ends partial CSI/OSC.
		_, resetErr := io.WriteString(t.out, "\x18\x1b[0m\x1b(B\x1b>\x1b[?1;1000;1002;1003;1004;1006;2004l\x1b[?1049l\x1b[?25h")
		err = errors.Join(err, resetErr, term.Restore(fd, state))
	}()

	select {
	case <-time.After(hintTime - time.Since(shown)):
	case <-t.ctx.Done():
		return errors.Join(t.ctx.Err(), stream.Close())
	}

	// Sampling the local tty also works where SIGWINCH isn't available. Only
	// changed dimensions go on the wire, starting with the actual current size.
	tick := time.NewTicker(400 * time.Millisecond)
	defer tick.Stop()
	return t.relay(reader, stream, func() (int, int, error) { return term.GetSize(fd) }, tick.C)
}

func (t *Terminal) relay(reader cancelreader.CancelReader, stream Stream, size func() (int, int, error), ticks <-chan time.Time) error {
	var workers sync.WaitGroup
	var write sync.Mutex
	done := make(chan error, 3)
	stop := make(chan struct{})
	start := func(fn func() error) {
		workers.Add(1)
		go func() {
			defer workers.Done()
			done <- fn()
		}()
	}
	view := newPaneView(t.out, stream)
	start(func() error { return copyOutput(view, stream) })
	start(func() error {
		return copyInput(&keyReader{in: reader, view: view}, t.interactive, func(b []byte) error {
			write.Lock()
			defer write.Unlock()
			return stream.WriteInput(b)
		})
	})
	start(func() error {
		var width, height int
		for {
			cols, rows, err := size()
			if err != nil {
				return err
			}
			if rows > 0 && cols > 0 && (cols != width || rows != height) {
				write.Lock()
				err = stream.Resize(rows, cols)
				write.Unlock()
				if err == nil {
					err = view.window(cols, rows)
				}
				if err != nil {
					return err
				}
				width, height = cols, rows
			}
			select {
			case <-stop:
				return nil
			case <-ticks:
			}
		}
	})
	var err error
	select {
	case err = <-done:
	case <-t.ctx.Done():
		err = t.ctx.Err()
	}
	close(stop)
	reader.Cancel() // Never leave a reader behind to steal keys from the resumed TUI.
	closeErr := stream.Close()
	workers.Wait()
	return errors.Join(err, closeErr, view.close())
}

const detach = 0x1d // Ctrl-]

// DetachHint tells the reader how to leave a terminal. Every screen that opens one uses these words.
const DetachHint = "Ctrl-] returns"

// hintTime is how long the hint stays alone on screen. The pane's first frame redraws the whole
// screen and covers it, so the reader needs the time before that.
const hintTime = time.Second

// preamble clears the screen and says how to leave, before the first frame.
func preamble(w io.Writer, interactive bool) {
	mode := "read-only"
	if interactive {
		mode = "interactive"
	}
	fmt.Fprintf(w, "\x1b[2J\x1b[H%s. Connecting to agent terminal (%s).\n", DetachHint, mode)
}

func copyInput(r io.Reader, interactive bool, send func([]byte) error) error {
	var buf [4096]byte
	for {
		n, err := r.Read(buf[:])
		data := buf[:n]
		cut := bytes.IndexByte(data, detach)
		if cut >= 0 {
			data = data[:cut]
		}
		if interactive && len(data) > 0 {
			if err := send(data); err != nil {
				return err
			}
		}
		if cut >= 0 || errors.Is(err, io.EOF) {
			return nil
		}
		if err != nil {
			return err
		}
	}
}

func copyOutput(w io.Writer, stream Stream) error {
	for {
		b, err := stream.ReadOutput()
		if len(b) > 0 {
			n, werr := w.Write(b)
			if werr != nil {
				return werr
			}
			if n != len(b) {
				return io.ErrShortWrite
			}
		}
		if errors.Is(err, io.EOF) {
			return nil
		}
		if err != nil {
			return err
		}
	}
}
