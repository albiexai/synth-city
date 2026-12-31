package agentterm

import (
	"bytes"
	"context"
	"errors"
	"io"
	"os"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/muesli/cancelreader"
)

func TestValidPane(t *testing.T) {
	for _, pane := range []string{"%0", "%123"} {
		if !ValidPane(pane) {
			t.Errorf("rejected %q", pane)
		}
	}
	for _, pane := range []string{"", "%", "0", "%١", "%+1", "%-2", "%1\n", "%1;", "%1.2", "session:0.1"} {
		if ValidPane(pane) {
			t.Errorf("accepted %q", pane)
		}
	}
}

func TestPreambleClearsTheScreenAndSaysHowToLeave(t *testing.T) {
	for _, interactive := range []bool{true, false} {
		var out bytes.Buffer
		preamble(&out, interactive)
		if !bytes.HasPrefix(out.Bytes(), []byte("\x1b[2J\x1b[H")) || !bytes.Contains(out.Bytes(), []byte("Ctrl-] returns")) {
			t.Errorf("interactive %v: preamble %q does not clear the screen and name Ctrl-]", interactive, out.String())
		}
	}
}

func TestInputUntilLocalDetach(t *testing.T) {
	// Include bytes that a text transport or cooked tty would change.
	prefix := []byte{0, '\r', '\n', 3, 0xfd}
	keys := append(bytes.Clone(prefix), detach, 'x')
	for _, tc := range []struct {
		name        string
		interactive bool
		want        []byte
	}{{"interactive", true, prefix}, {"read only", false, nil}} {
		t.Run(tc.name, func(t *testing.T) {
			var received bytes.Buffer
			err := copyInput(bytes.NewReader(keys), tc.interactive, func(b []byte) error {
				_, err := received.Write(b)
				return err
			})
			if err != nil || !bytes.Equal(received.Bytes(), tc.want) {
				t.Fatalf("remote received %x, err %v; want %x", received.Bytes(), err, tc.want)
			}
		})
	}
}

type testStream struct {
	read   func() ([]byte, error)
	sizes  chan [2]int
	closed chan struct{}
}

func (s *testStream) ReadOutput() ([]byte, error) {
	if s.read != nil {
		return s.read()
	}
	<-s.closed
	return nil, io.EOF
}

func (*testStream) WriteInput([]byte) error { return errors.New("unexpected remote input") }
func (s *testStream) Resize(r, c int) error { s.sizes <- [2]int{r, c}; return nil }
func (s *testStream) Close() error          { close(s.closed); return nil }

func TestRemoteOutputIsBinaryEvenOnFinalRead(t *testing.T) {
	want := []byte{'\x1b', '[', 'H', 0xf6, 0}
	s := &testStream{read: func() ([]byte, error) { return want, io.EOF }}
	var out bytes.Buffer
	if err := copyOutput(&out, s); err != nil || !bytes.Equal(out.Bytes(), want) {
		t.Fatalf("output %x, err %v; want %x", out.Bytes(), err, want)
	}
}

func pipeInput(t *testing.T) (cancelreader.CancelReader, *os.File) {
	t.Helper()
	r, w, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { r.Close(); w.Close() })
	reader, err := cancelreader.NewReader(r)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { reader.Close() })
	return reader, w
}

func TestRelayResizesOnlyOnChangeAndDetachesWithoutRemoteEOF(t *testing.T) {
	ctx, cancel := context.WithTimeout(t.Context(), 3*time.Second)
	defer cancel()
	reader, w := pipeInput(t)
	s := &testStream{closed: make(chan struct{}), sizes: make(chan [2]int, 3)}
	terminal := Terminal{ctx: ctx, out: io.Discard}
	calls := 0
	size := func() (int, int, error) {
		calls++
		if calls <= 2 {
			return 120, 25, nil
		}
		return 81, 30, nil
	}
	ticks := make(chan time.Time, 2)
	ticks <- time.Time{}
	ticks <- time.Time{}
	done := make(chan error, 1)
	go func() { done <- terminal.relay(reader, s, size, ticks) }()
	defer func() {
		cancel()
		select {
		case err := <-done:
			if err != nil && !t.Failed() {
				t.Error(err)
			}
		case <-time.After(2 * time.Second):
			t.Error("relay did not release its stream and input reader")
		}
	}()
	for _, want := range [][2]int{{25, 120}, {30, 81}} {
		select {
		case got := <-s.sizes:
			if got != want {
				t.Fatalf("resize %v, want %v", got, want)
			}
		case <-ctx.Done():
			t.Fatal("no resize")
		}
	}
	if _, err := w.Write([]byte{detach}); err != nil {
		t.Fatal(err)
	}
	select {
	case <-s.closed:
	case <-ctx.Done():
		t.Fatal("detach waited for remote EOF")
	}
}

func TestRemoteFailureAndCancellationInterruptIdleStdin(t *testing.T) {
	for _, disconnected := range []bool{false, true} {
		t.Run(map[bool]string{true: "disconnected", false: "canceled"}[disconnected], func(t *testing.T) {
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			reader, _ := pipeInput(t)
			s := &testStream{closed: make(chan struct{}), sizes: make(chan [2]int, 1)}
			want := context.Canceled
			if disconnected {
				want = errors.New("connection lost")
				s.read = func() ([]byte, error) { return nil, want }
			} else {
				cancel()
			}
			done := make(chan error, 1)
			terminal := Terminal{ctx: ctx, out: io.Discard}
			go func() { done <- terminal.relay(reader, s, func() (int, int, error) { return 80, 24, nil }, nil) }()
			select {
			case err := <-done:
				if !errors.Is(err, want) {
					t.Fatalf("got %v, want %v", err, want)
				}
			case <-time.After(2 * time.Second):
				t.Fatal("stuck waiting for input after connection ended")
			}
		})
	}
}

// sizedInput is a stream with a pane size that keeps what the client sends.
type sizedInput struct {
	*testStream
	sent chan string
}

func (sizedInput) PaneSize() (int, int) { return 80, 24 }

func (s sizedInput) WriteInput(b []byte) error { s.sent <- string(b); return nil }

// asked keeps the output and tells when the question about the wheel is in it.
type asked struct {
	bytes.Buffer
	once sync.Once
	now  chan struct{}
}

func (a *asked) Write(b []byte) (int, error) {
	if bytes.Contains(b, []byte(wheelQuestion)) {
		defer a.once.Do(func() { close(a.now) })
	}
	return a.Buffer.Write(b)
}

func TestRelayKeepsTheTerminalsAnswerFromThePane(t *testing.T) {
	ctx, cancel := context.WithTimeout(t.Context(), 3*time.Second)
	defer cancel()
	reader, w := pipeInput(t)
	closed, framed := make(chan struct{}), false
	stream := sizedInput{sent: make(chan string, 8), testStream: &testStream{closed: closed, sizes: make(chan [2]int, 3)}}
	stream.read = func() ([]byte, error) {
		if !framed {
			framed = true
			return []byte("pane"), nil
		}
		<-closed
		return nil, io.EOF
	}
	out := &asked{now: make(chan struct{})}
	terminal := Terminal{ctx: ctx, out: out, interactive: true}
	done := make(chan error, 1)
	go func() {
		done <- terminal.relay(reader, stream, func() (int, int, error) { return 80, 24, nil }, nil)
	}()
	select {
	case <-out.now:
	case <-ctx.Done():
		t.Fatal("no question about the wheel")
	}
	w.Write([]byte("\x1b[?1007;1$yk"))
	select {
	case got := <-stream.sent:
		if got != "k" {
			t.Errorf("the pane got %q", got)
		}
	case <-ctx.Done():
		t.Fatal("the key did not reach the pane")
	}
	w.Write([]byte{detach})
	select {
	case err := <-done:
		if err != nil {
			t.Fatal(err)
		}
	case <-ctx.Done():
		t.Fatal("no detach")
	}
	if got := out.String(); !strings.Contains(got, "\x1b[?1007l") || !strings.HasSuffix(got, "\x1b[?1007h\x1b[?7h") {
		t.Errorf("output %q", got)
	}
}
