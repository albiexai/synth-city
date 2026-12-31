package factory

import (
	"bytes"
	"errors"
	"io"
	"net/http"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"golang.org/x/net/websocket"
)

const supervisorTicket = "ticket-123_abc"

// signedIn gives the client a fake stored session in its own directory, never the real home.
func signedIn(t *testing.T, c *Client) {
	t.Helper()
	c.sessions = FileSessionStore(filepath.Join(t.TempDir(), "sessions.json"))
	if err := c.sessions.Save(c.origin, "fake-session"); err != nil {
		t.Fatal(err)
	}
	c.credential = fixedCredential(sessionHeader, "fake-session")
}

type received struct {
	kind byte
	data []byte
	err  error
}

func receive(ws *websocket.Conn, wait time.Duration) received {
	ws.SetReadDeadline(time.Now().Add(wait))
	var r received
	r.err = websocket.Codec{Unmarshal: func(data []byte, kind byte, _ any) error {
		r.kind, r.data = kind, data
		return nil
	}}.Receive(ws, nil)
	return r
}

// supervisorTerminal serves the ticket and terminal routes of one session as a signed-in user.
func supervisorTerminal(t *testing.T, wantPurpose string, handler func(ws *websocket.Conn)) *Client {
	t.Helper()
	server := websocket.Server{Handler: func(ws *websocket.Conn) {
		defer ws.Close()
		handler(ws)
	}}
	c := serve(t, func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/api/v1/supervisor-sessions/7/terminal-ticket":
			if r.Header.Get("X-Synth-City-User-Session") != "fake-session" || r.URL.Query().Get("purpose") != wantPurpose || len(r.URL.Query()) != 1 {
				t.Error("incorrect ticket request")
			}
			io.WriteString(w, `{"token":"`+supervisorTicket+`"}`)
		case "/api/v1/supervisor-sessions/7/terminal":
			if r.URL.Query().Get("purpose") != wantPurpose || r.URL.Query().Get("sizes") != "1" || len(r.URL.Query()) != 2 ||
				r.Header.Get("Sec-WebSocket-Protocol") != "deck-terminal."+supervisorTicket || r.Header.Get("Origin") != "http://"+r.Host ||
				r.Header.Get("X-Synth-City-User-Session") != "" || r.Header.Get("X-Synth-City-Operator-Token") != "" {
				t.Error("incorrect terminal dial")
			}
			server.ServeHTTP(w, r)
		default:
			http.NotFound(w, r)
		}
	})
	signedIn(t, c)
	return c
}

func TestSupervisorTerminalTicketThenDial(t *testing.T) {
	for _, typing := range []bool{false, true} {
		purpose := "watch"
		if typing {
			purpose = "type"
		}
		t.Run(purpose, func(t *testing.T) {
			input := []byte{'l', 's', '\r', 0x1b}
			c := supervisorTerminal(t, purpose, func(ws *websocket.Conn) {
				first := receive(ws, 300*time.Millisecond)
				if typing {
					// The mode message comes first, then the keystrokes. Nothing is a resize.
					if first.kind != websocket.TextFrame || strings.ReplaceAll(string(first.data), " ", "") != `{"readOnly":false,"type":"mode"}` {
						t.Errorf("mode message: %q", first.data)
					}
					if next := receive(ws, time.Second); next.kind != websocket.BinaryFrame || !bytes.Equal(next.data, input) {
						t.Errorf("input frame: %d %q", next.kind, next.data)
					}
				} else if first.err == nil {
					t.Errorf("a watcher sent a frame: %q", first.data)
				}
				websocket.Message.Send(ws, []byte(`{"type":"error"}`)) // binary that looks like control JSON is output
			})
			s, err := c.OpenSupervisorTerminal(t.Context(), 7, typing)
			if err != nil {
				t.Fatal(err)
			}
			defer s.Close()
			if err := s.Resize(40, 120); err != nil {
				t.Fatal(err)
			}
			if err := s.WriteInput(input); (err == nil) != typing {
				t.Fatalf("WriteInput error = %v with typing %v", err, typing)
			}
			if out, err := s.ReadOutput(); err != nil || string(out) != `{"type":"error"}` {
				t.Fatalf("output: %q, %v", out, err)
			}
		})
	}
}

func TestSupervisorTerminalControlFramesStayOffTheScreen(t *testing.T) {
	pong := make(chan bool, 1)
	c := supervisorTerminal(t, "watch", func(ws *websocket.Conn) {
		for _, text := range []string{`{"type":"ping"}`, `{"type":"mode","readOnly":true}`, `{"type":"pane_busy"}`, `{"type":"input_limited"}`, `{"type":"surprise"}`, `not json at all`} {
			websocket.Message.Send(ws, text)
		}
		websocket.Message.Send(ws, []byte("screen"))
		reply := receive(ws, time.Second)
		pong <- reply.kind == websocket.TextFrame && strings.Contains(string(reply.data), `"pong"`)
	})
	s, err := c.OpenSupervisorTerminal(t.Context(), 7, false)
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	if out, err := s.ReadOutput(); err != nil || string(out) != "screen" {
		t.Fatalf("a control frame reached the output: %q, %v", out, err)
	}
	if !<-pong {
		t.Error("the ping was not answered with a pong")
	}
}

// The size of the pane comes before its picture. A v4.6 factory sends none, and a size that
// makes no sense changes nothing.
func TestSupervisorTerminalPaneSize(t *testing.T) {
	steps := []struct {
		frame      string // empty: no size frame
		cols, rows int
	}{
		{``, 0, 0},
		{`{"type":"size","cols":0,"rows":24}`, 0, 0},
		{`{"type":"size","cols":80,"rows":24}`, 80, 24},
		{`{"type":"size","cols":100}`, 80, 24},
		{`{"type":"size","cols":"100","rows":30}`, 80, 24},
		{`{"type":"size","cols":100.5,"rows":30}`, 80, 24},
		{`{"type":"size","cols":100,"rows":-1}`, 80, 24},
		{`{"type":"size","cols":501,"rows":30}`, 80, 24},
		{`{"type":"size","cols":100,"rows":501}`, 80, 24},
		{`{"type":"size","cols":100,"rows":30}`, 100, 30},
		{`{"type":"size","cols":500,"rows":500}`, 500, 500},
	}
	c := supervisorTerminal(t, "watch", func(ws *websocket.Conn) {
		for _, step := range steps {
			if step.frame != "" {
				websocket.Message.Send(ws, step.frame)
			}
			websocket.Message.Send(ws, []byte("screen"))
		}
		receive(ws, time.Second)
	})
	s, err := c.OpenSupervisorTerminal(t.Context(), 7, false)
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	sized := s.(interface{ PaneSize() (int, int) })
	for _, step := range steps {
		if out, err := s.ReadOutput(); err != nil || string(out) != "screen" {
			t.Fatalf("output after %q: %q, %v", step.frame, out, err)
		}
		if cols, rows := sized.PaneSize(); cols != step.cols || rows != step.rows {
			t.Errorf("after %q the pane is %dx%d, want %dx%d", step.frame, cols, rows, step.cols, step.rows)
		}
	}
}

func TestSupervisorTerminalEndings(t *testing.T) {
	for _, tc := range []struct {
		name  string
		frame string // empty: the server closes with no closed frame
		want  error
		text  string // the screen's text, when it is not the error's own
	}{
		{"signed out", `{"type":"closed","code":4401,"reason":"access_ended"}`, ErrSignInNeeded, ""},
		{"not allowed", `{"type":"closed","code":4403,"reason":"invalid_origin"}`, ErrNotAllowed, ""},
		{"pane gone", `{"type":"closed","code":4404,"reason":"supervisor_pane_gone"}`, ErrPaneGone, ""},
		{"normal end the user did not ask for", `{"type":"closed","code":1000,"reason":"terminal_ended"}`, ErrEnded, "The Supervisor terminal ended unexpectedly."},
		{"normal end with no reason", `{"type":"closed","code":1000}`, ErrEnded, "The Supervisor terminal ended unexpectedly."},
		{"backlog", `{"type":"closed","code":1001,"reason":"output_backlog"}`, ErrDisconnected, "The terminal could not keep up with output."},
		{"heartbeat", `{"type":"closed","code":1011,"reason":"heartbeat_timeout"}`, ErrDisconnected, "The terminal connection timed out."},
		{"factory error", `{"type":"closed","code":1011,"reason":"terminal_error"}`, ErrDisconnected, "The factory could not continue the Supervisor terminal."},
		{"unknown reason keeps the old text", `{"type":"closed","code":1011,"reason":"something_new"}`, ErrDisconnected, "Disconnected from the Supervisor terminal"},
		{"no closed frame", ``, ErrDisconnected, ""},
		{"writer busy", `{"type":"writer_busy","holder":"emergency"}`, ErrWriterBusy, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			c := supervisorTerminal(t, "type", func(ws *websocket.Conn) {
				receive(ws, time.Second) // the mode message
				if tc.frame != "" {
					websocket.Message.Send(ws, tc.frame)
				}
			})
			s, err := c.OpenSupervisorTerminal(t.Context(), 7, true)
			if err != nil {
				t.Fatal(err)
			}
			defer s.Close()
			out, err := s.ReadOutput()
			if !errors.Is(err, tc.want) || len(out) != 0 {
				t.Errorf("got %q, %v; want %v", out, err, tc.want)
			}
			if tc.want == ErrWriterBusy && !strings.Contains(err.Error(), "another window or a paste") {
				t.Errorf("writer text: %v", err)
			}
			if tc.text != "" && err.Error() != tc.text {
				t.Errorf("the screen says %q; want %q", err.Error(), tc.text)
			}
		})
	}
}

// Another connection takes over typing: this one stays open and watches. It says so in the pane,
// drops what is typed and never asks for typing again by itself.
func TestSupervisorTerminalWatchesAfterTypingIsTaken(t *testing.T) {
	sent := make(chan string, 4)
	c := supervisorTerminal(t, "type", func(ws *websocket.Conn) {
		receive(ws, time.Second) // the mode message
		websocket.Message.Send(ws, `{"type":"writer_lost"}`)
		websocket.Message.Send(ws, []byte("after"))
		for r := receive(ws, 300*time.Millisecond); r.err == nil; r = receive(ws, 300*time.Millisecond) {
			sent <- string(r.data)
		}
		close(sent)
	})
	s, err := c.OpenSupervisorTerminal(t.Context(), 7, true)
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	lost := s.(interface{ TypingLost() bool })
	if lost.TypingLost() {
		t.Fatal("typing was lost before anything happened")
	}
	if out, err := s.ReadOutput(); err != nil || !strings.Contains(string(out), "Someone else took over typing") {
		t.Fatalf("the pane was not told: %q, %v", out, err)
	}
	if out, err := s.ReadOutput(); err != nil || string(out) != "after" {
		t.Fatalf("the terminal did not stay open: %q, %v", out, err)
	}
	if err := s.WriteInput([]byte("typed")); err != nil || !lost.TypingLost() {
		t.Fatalf("typed input after the takeover: %v, lost %v", err, lost.TypingLost())
	}
	if got := <-sent; got != "" {
		t.Errorf("typed input reached the controller after the takeover: %q", got)
	}
}

// A silent network loss ends the terminal. Each frame, a control frame too, restarts the limit.
func TestSupervisorTerminalEndsASilentConnection(t *testing.T) {
	stop := make(chan struct{})
	c := supervisorTerminal(t, "watch", func(ws *websocket.Conn) {
		for range 8 {
			time.Sleep(100 * time.Millisecond)
			websocket.Message.Send(ws, `{"type":"ping"}`)
		}
		websocket.Message.Send(ws, []byte("still here"))
		<-stop // silent, and still open
	})
	s, err := c.OpenSupervisorTerminal(t.Context(), 7, false)
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	defer close(stop)
	s.(*supervisorStream).silence = 500 * time.Millisecond
	if out, err := s.ReadOutput(); err != nil || string(out) != "still here" {
		t.Fatalf("pings did not keep the terminal open: %q, %v", out, err)
	}
	end := make(chan error, 1)
	go func() {
		_, err := s.ReadOutput()
		end <- err
	}()
	select {
	case err := <-end:
		if !errors.Is(err, ErrDisconnected) {
			t.Fatalf("a silent connection ended with %v", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("a silent connection stayed open")
	}
}

func TestSupervisorTerminalTicketRefusals(t *testing.T) {
	for _, tc := range []struct {
		name, body string
		status     int
		want       error
	}{
		{"watcher asks to type", `{"detail":"supervisor_terminal_not_allowed"}`, 403, ErrNotAllowed},
		{"bad ticket", `{"token":"has spaces"}`, 200, ErrSchema},
		{"no ticket", `{}`, 200, ErrSchema},
	} {
		t.Run(tc.name, func(t *testing.T) {
			c := serve(t, func(w http.ResponseWriter, r *http.Request) {
				if strings.HasSuffix(r.URL.Path, "/terminal") {
					t.Error("dialled without a ticket")
				}
				w.WriteHeader(tc.status)
				io.WriteString(w, tc.body)
			})
			signedIn(t, c)
			if _, err := c.OpenSupervisorTerminal(t.Context(), 7, true); !errors.Is(err, tc.want) {
				t.Errorf("got %v; want %v", err, tc.want)
			}
		})
	}
	c := serve(t, func(http.ResponseWriter, *http.Request) { t.Error("sent a request for an invalid session") })
	if _, err := c.OpenSupervisorTerminal(t.Context(), 0, false); err == nil {
		t.Error("session 0 accepted")
	}
}
