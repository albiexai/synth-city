package factory

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/url"
	"os"
	"regexp"
	"strings"
	"time"

	"golang.org/x/net/websocket"
	"synth.local/client/internal/agentterm"
)

var nativeTarget = regexp.MustCompile(`^[\pL\pN_-][\pL\pN_ -]*:[0-9]+\.[0-9]+$`)
var grantToken = regexp.MustCompile(`^[A-Za-z0-9_-]+$`)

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
	mode, operator := "readonly", ""
	if interactive {
		host := c.base.Hostname()
		if c.base.Scheme != "https" && !strings.EqualFold(host, "localhost") && !net.ParseIP(host).IsLoopback() {
			return nil, errors.New("interactive terminals require HTTPS or a loopback controller")
		}
		operator = os.Getenv("SYNTH_CITY_OPERATOR_TOKEN")
		if operator == "" {
			return nil, errors.New("set SYNTH_CITY_OPERATOR_TOKEN for an interactive terminal")
		}
		mode = "interactive"
	}
	setup, cancel := context.WithTimeout(ctx, c.http.Timeout)
	defer cancel()
	raw, err := c.getWithOperatorToken(setup, "/api/v1/agent-bridge/token", url.Values{"target": {target}, "purpose": {mode}}, operator)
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

func (s *relayStream) ReadOutput() ([]byte, error) {
	var data []byte
	err := relayOutput.Receive(s.conn, &data)
	return data, err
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
