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
			if r.URL.Query().Get("purpose") != wantPurpose || len(r.URL.Query()) != 1 ||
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

func TestSupervisorTerminalEndings(t *testing.T) {
	for _, tc := range []struct {
		name  string
		frame string // empty: the server closes with no closed frame
		want  error
	}{
		{"signed out", `{"type":"closed","code":4401,"reason":"access_ended"}`, ErrSignInNeeded},
		{"not allowed", `{"type":"closed","code":4403,"reason":"invalid_origin"}`, ErrNotAllowed},
		{"pane gone", `{"type":"closed","code":4404,"reason":"supervisor_pane_gone"}`, ErrPaneGone},
		{"normal end", `{"type":"closed","code":1000,"reason":"terminal_ended"}`, io.EOF},
		{"backlog", `{"type":"closed","code":1001,"reason":"output_backlog"}`, ErrDisconnected},
		{"no closed frame", ``, ErrDisconnected},
		{"writer busy", `{"type":"writer_busy","holder":"emergency"}`, ErrWriterBusy},
		{"writer lost", `{"type":"writer_lost"}`, ErrWriterLost},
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
		})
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
