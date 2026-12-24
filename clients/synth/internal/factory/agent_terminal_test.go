package factory

import (
	"bytes"
	"context"
	"crypto/sha1"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"strings"
	"testing"
	"time"

	"golang.org/x/net/websocket"
	"synth.local/client/internal/agentterm"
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

// closeFrame is a close frame as a server sends it: unmasked, with the code and then the reason.
func closeFrame(code uint16, reason string) []byte {
	payload := append(binary.BigEndian.AppendUint16(nil, code), reason...)
	return append([]byte{0x88, byte(len(payload))}, payload...)
}

// rawRelay opens a terminal on a relay that completes the handshake, sends these bytes and ends.
func rawRelay(t *testing.T, sent []byte) agentterm.Stream {
	t.Helper()
	c := serveSignInOff(t, func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/api/v1/agent-bridge/token" {
			io.WriteString(w, `{"token":"grant"}`)
			return
		}
		sum := sha1.Sum([]byte(r.Header.Get("Sec-WebSocket-Key") + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"))
		conn, _, err := w.(http.Hijacker).Hijack()
		if err != nil {
			t.Error(err)
			return
		}
		defer conn.Close()
		conn.SetDeadline(time.Now().Add(2 * time.Second))
		fmt.Fprintf(conn, "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: %s\r\nSec-WebSocket-Protocol: deck-terminal.grant\r\n\r\n", base64.StdEncoding.EncodeToString(sum[:]))
		conn.Write(sent)
		conn.(*net.TCPConn).CloseWrite()
		io.Copy(io.Discard, conn) // a pong can still arrive
	})
	s, err := c.OpenAgentTerminal(t.Context(), AgentPane{Pane: "%8"}, false)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { s.Close() })
	return s
}

func TestTerminalTellsARefusalFromANormalEnd(t *testing.T) {
	const reason = "server reason that must stay hidden"
	screen := []byte{0x82, 6, 's', 'c', 'r', 'e', 'e', 'n'}
	join := func(parts ...[]byte) []byte { return bytes.Join(parts, nil) }
	for _, tc := range []struct {
		name   string
		sent   []byte
		output string
		want   error
	}{
		{"access ended", closeFrame(4401, reason), "", ErrTerminalRefused},
		{"access ended during a session", join(screen, closeFrame(4401, "access_ended")), "screen", ErrTerminalRefused},
		{"not allowed", closeFrame(4403, reason), "", ErrTerminalRefused},
		{"pane not found", closeFrame(4404, reason), "", ErrTerminalRefused},
		{"after a ping", join([]byte{0x89, 0}, closeFrame(4401, "")), "", ErrTerminalRefused},
		{"normal end", join(screen, closeFrame(1000, reason)), "screen", io.EOF},
		{"no code", []byte{0x88, 0}, "", io.EOF},
		{"another code", closeFrame(4000, reason), "", io.EOF},
		{"dropped connection", nil, "", io.EOF},
		{"half a code", []byte{0x88, 1, 0x11}, "", io.EOF},
		{"cut before the code", []byte{0x88, 2, 0x11}, "", io.EOF},
		{"masked close", []byte{0x88, 0x82, 0, 0, 0, 0, 0x11, 0x31}, "", io.EOF},
		{"reserved bit", []byte{0xc8, 2, 0x11, 0x31}, "", io.EOF},
		{"unfinished close", []byte{0x08, 2, 0x11, 0x31}, "", io.EOF},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s := rawRelay(t, tc.sent)
			if tc.output != "" {
				if got, err := s.ReadOutput(); err != nil || string(got) != tc.output {
					t.Fatalf("output: %q, %v", got, err)
				}
			}
			// The exact value: nothing from the server is part of the error.
			if got, err := s.ReadOutput(); len(got) != 0 || err != tc.want {
				t.Fatalf("end: %q, %v", got, err)
			}
		})
	}
}

func TestTerminalKeepsTheOutputSizeLimit(t *testing.T) {
	frame := func(size int) []byte {
		return append(binary.BigEndian.AppendUint64([]byte{0x82, 127}, uint64(size)), make([]byte, size)...)
	}
	if got, err := rawRelay(t, frame(65536)).ReadOutput(); err != nil || len(got) != 65536 {
		t.Fatalf("at the limit: %d bytes, %v", len(got), err)
	}
	if got, err := rawRelay(t, frame(65537)).ReadOutput(); len(got) != 0 || !errors.Is(err, websocket.ErrFrameTooLarge) {
		t.Fatalf("over the limit: %d bytes, %v", len(got), err)
	}
}
