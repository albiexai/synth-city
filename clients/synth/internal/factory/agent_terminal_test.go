package factory

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"testing"
	"time"

	"golang.org/x/net/websocket"
)

func TestAuthorizedTerminalStream(t *testing.T) {
	t.Setenv("SYNTH_CITY_OPERATOR_TOKEN", "operator-secret")
	for _, interactive := range []bool{false, true} {
		mode := "readonly"
		if interactive {
			mode = "interactive"
		}
		t.Run(mode, func(t *testing.T) {
			const target = "real session:1.2"
			const grant = "ephemeral-123_abc"
			output := []byte(`{"type":"error"}`) // binary that looks like control JSON is PTY data
			input := []byte{0, 0xff, 0x1b}
			server := websocket.Server{Handler: func(ws *websocket.Conn) {
				defer ws.Close()
				ws.SetDeadline(time.Now().Add(2 * time.Second))
				read := func(kind byte) []byte {
					var payload []byte
					codec := websocket.Codec{Unmarshal: func(data []byte, k byte, _ any) error {
						if k != kind {
							return fmt.Errorf("frame type = %d, want %d", k, kind)
						}
						payload = data
						return nil
					}}
					if err := codec.Receive(ws, nil); err != nil {
						t.Errorf("receive: %v", err)
					}
					return payload
				}
				var resize map[string]any
				if json.Unmarshal(read(websocket.TextFrame), &resize) != nil || resize["type"] != "resize" || resize["rows"] != 35.0 || resize["cols"] != 95.0 {
					t.Errorf("resize: %v", resize)
				}
				if interactive && !bytes.Equal(read(websocket.BinaryFrame), input) {
					t.Error("wrong input bytes")
				}
				websocket.Message.Send(ws, output)
				websocket.Message.Send(ws, `{"type":"error","message":"untrusted relay details"}`)
			}}
			c := serveSignInOff(t, func(w http.ResponseWriter, r *http.Request) {
				q := r.URL.Query()
				switch r.URL.Path {
				case "/api/v1/agent-bridge/token":
					if r.Method != "GET" || len(q) != 2 || q.Get("purpose") != mode || q.Get("target") != target {
						t.Error("incorrect grant scope")
					}
					want := ""
					if interactive {
						want = "operator-secret"
					}
					if r.Header.Get("X-Synth-City-Operator-Token") != want {
						t.Error("incorrect operator credential scope")
					}
					io.WriteString(w, `{"token":"`+grant+`"}`)
				case "/api/v1/agent-bridge/sessions/" + target + "/terminal":
					if len(q) != 1 || q.Get("mode") != mode || r.Header.Get("Sec-WebSocket-Protocol") != "deck-terminal."+grant || r.Header.Get("Origin") != "http://"+r.Host || r.Header.Get("X-Synth-City-Operator-Token") != "" {
						t.Error("incorrect websocket grant exchange")
					}
					server.ServeHTTP(w, r)
				default:
					http.NotFound(w, r)
				}
			})
			s, err := c.OpenAgentTerminal(t.Context(), AgentPane{Pane: "%8", Target: target}, interactive)
			if err != nil {
				t.Fatal(err)
			}
			defer s.Close()
			if !interactive && s.WriteInput(input) == nil {
				t.Fatal("readonly terminal accepted input")
			}
			if err := s.Resize(35, 95); err != nil {
				t.Fatal(err)
			}
			if interactive {
				if err := s.WriteInput(input); err != nil {
					t.Fatal(err)
				}
			}
			got, err := s.ReadOutput()
			if err != nil || !bytes.Equal(got, output) {
				t.Fatalf("read: %q, %v", got, err)
			}
			got, err = s.ReadOutput()
			if len(got) != 0 || err == nil || !strings.Contains(err.Error(), "attach") || strings.Contains(err.Error(), "untrusted") {
				t.Errorf("relay failure: %q, %v", got, err)
			}
		})
	}
}

func TestTerminalRefusesUnsafeSetupBeforeRequests(t *testing.T) {
	t.Setenv("SYNTH_CITY_OPERATOR_TOKEN", "operator-secret")
	c, err := New("http://controller.example")
	if err != nil {
		t.Fatal(err)
	}
	c.http.Transport = signInOffTransport(func(*http.Request) (*http.Response, error) {
		t.Error("unexpected credential or target request")
		return nil, errors.New("unexpected request")
	})
	for _, tc := range []struct {
		target      string
		interactive bool
	}{{"agent:0.1", true}, {"../token", false}, {"%9", false}, {"agent:0.1\x1b", false}} {
		if _, err := c.OpenAgentTerminal(t.Context(), AgentPane{Pane: "%8", Target: tc.target}, tc.interactive); err == nil {
			t.Error("unsafe setup accepted")
		}
	}
}

func TestTerminalSetupCancellation(t *testing.T) {
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	c := serve(t, func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/api/v1/agent-bridge/token" {
			io.WriteString(w, `{"token":"grant"}`)
			return
		}
		cancel() // handshake has reached the endpoint but has not completed
		<-r.Context().Done()
	})
	if _, err := c.OpenAgentTerminal(ctx, AgentPane{Pane: "%12"}, false); !errors.Is(err, context.Canceled) {
		t.Errorf("got %v; want cancellation", err)
	}
}
