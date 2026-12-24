package factory

import (
	"context"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/url"
	"regexp"
	"time"

	"golang.org/x/net/websocket"
	"synth.local/client/internal/agentterm"
)

var nativeTarget = regexp.MustCompile(`^[\pL\pN_-][\pL\pN_ -]*:[0-9]+\.[0-9]+$`)
var grantToken = regexp.MustCompile(`^[A-Za-z0-9_-]+$`)

// ErrTerminalRefused says that the factory closed a bridge terminal because it does not allow it.
var ErrTerminalRefused = errors.New("The factory refused this terminal. Open it again.")

func validBridgeTarget(target, pane string) bool {
	return target == "" || target == pane || nativeTarget.MatchString(target)
}

// OpenAgentTerminal exchanges a purpose-bound grant for a stream. The operator
// credential, when needed, goes only to the token endpoint, never the WebSocket.
func (c *Client) OpenAgentTerminal(ctx context.Context, pane AgentPane, interactive bool) (agentterm.Stream, error) {
	if !agentterm.ValidPane(pane.Pane) || !validBridgeTarget(pane.Target, pane.Pane) {
		return nil, errors.New("invalid Agent Bridge terminal target")
	}
	target := pane.Target
	if target == "" {
		target = pane.Pane
	}
	mode := "readonly"
	if interactive {
		mode = "interactive"
	}
	setup, cancel := context.WithTimeout(ctx, c.http.Timeout)
	defer cancel()
	raw, err := c.getJSON(setup, "/api/v1/agent-bridge/token", url.Values{"target": {target}, "purpose": {mode}}, interactive)
	if errors.Is(err, errNoCredential) {
		return nil, errors.New("set SYNTH_CITY_OPERATOR_TOKEN for an interactive terminal")
	}
	if err != nil {
		return nil, fmt.Errorf("Agent Bridge terminal grant: %w", err)
	}
	var grant struct{ Token string }
	if json.Unmarshal(raw, &grant) != nil || len(grant.Token) > 256 || !grantToken.MatchString(grant.Token) {
		return nil, fmt.Errorf("%w: invalid terminal grant", ErrSchema)
	}
	location := c.base
	location.Scheme = "ws"
	if c.base.Scheme == "https" {
		location.Scheme = "wss"
	}
	location.Path = "/api/v1/agent-bridge/sessions/" + target + "/terminal"
	location.RawQuery = url.Values{"mode": {mode}}.Encode()
	cfg := websocket.Config{Location: &location, Origin: &url.URL{Scheme: c.base.Scheme, Host: c.base.Host}, Version: websocket.ProtocolVersionHybi13, Protocol: []string{"deck-terminal." + grant.Token}}
	conn, err := cfg.DialContext(setup)
	if err != nil {
		if setup.Err() != nil {
			return nil, setup.Err()
		}
		return nil, errors.New("could not connect to Agent Bridge terminal relay")
	}
	conn.MaxPayloadBytes = 65536 // the relay's maximum PTY read
	return &relayStream{conn, interactive}, nil
}

type relayStream struct {
	conn        *websocket.Conn
	interactive bool
}

var relayOutput = websocket.Codec{Unmarshal: func(data []byte, kind byte, out any) error {
	switch kind {
	case websocket.BinaryFrame:
		*out.(*[]byte) = data
		return nil
	case websocket.TextFrame:
		var control struct{ Type string }
		if json.Unmarshal(data, &control) == nil && control.Type == "error" {
			// The relay's control text is not PTY output; never echo an untrusted body.
			return errors.New("Agent Bridge could not attach to the terminal; see the controller log")
		}
	}
	return errors.New("invalid Agent Bridge terminal frame")
}}

// ReadOutput reads frames itself: the library's codec reports every close as io.EOF and drops
// its code. Only one goroutine reads a relayStream.
func (s *relayStream) ReadOutput() ([]byte, error) {
	for {
		frame, err := s.conn.NewFrameReader()
		if err != nil {
			return nil, err
		}
		var header []byte
		if r := frame.HeaderReader(); r != nil {
			if header, err = io.ReadAll(r); err != nil {
				return nil, err
			}
		}
		next, err := s.conn.HandleFrame(frame) // the library's frame checks and pong
		if err == io.EOF && refusal(header, frame) {
			return nil, ErrTerminalRefused
		}
		if err != nil {
			return nil, err
		}
		if next == nil {
			continue // a ping or a pong
		}
		data, err := io.ReadAll(io.LimitReader(next, int64(s.conn.MaxPayloadBytes)+1))
		if err != nil {
			return nil, err
		}
		if len(data) > s.conn.MaxPayloadBytes {
			return nil, websocket.ErrFrameTooLarge
		}
		var out []byte
		err = relayOutput.Unmarshal(data, next.PayloadType(), &out)
		return out, err
	}
}

// refusal says that a valid close frame carries a code with which the factory refuses a terminal:
// access ended, not allowed or pane not found. It reads the code only: the reason is server text.
func refusal(header []byte, payload io.Reader) bool {
	// Final, unmasked, no reserved bit, and a payload of 2 to 125 bytes.
	if len(header) != 2 || header[0] != 0x80|websocket.CloseFrame || header[1] < 2 || header[1] > 125 {
		return false
	}
	var code [2]byte
	if _, err := io.ReadFull(payload, code[:]); err != nil {
		return false
	}
	switch binary.BigEndian.Uint16(code[:]) {
	case 4401, 4403, 4404:
		return true
	}
	return false
}

func (s *relayStream) WriteInput(data []byte) error {
	if !s.interactive {
		return errors.New("Agent Bridge terminal is read-only")
	}
	return websocket.Message.Send(s.conn, data)
}

func (s *relayStream) Resize(rows, cols int) error {
	if rows < 1 || cols < 1 || rows > 65535 || cols > 65535 {
		return errors.New("invalid terminal dimensions")
	}
	return websocket.JSON.Send(s.conn, struct {
		Type string `json:"type"`
		Rows int    `json:"rows"`
		Cols int    `json:"cols"`
	}{"resize", rows, cols})
}

func (s *relayStream) Close() error {
	// Bound the close handshake even when an input write is already blocked.
	s.conn.SetWriteDeadline(time.Now().Add(250 * time.Millisecond))
	return s.conn.Close()
}
