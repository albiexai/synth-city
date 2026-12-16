package factory

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/url"
	"strconv"
	"sync"
	"time"

	"golang.org/x/net/websocket"
	"synth.local/client/internal/agentterm"
)

// The terminal ends with one of these. Their text is what the screen shows.
var (
	ErrNotAllowed   = errors.New("Not allowed · you may not use this Supervisor terminal")
	ErrPaneGone     = errors.New("The Supervisor terminal has ended")
	ErrDisconnected = errors.New("Disconnected from the Supervisor terminal")
	ErrWriterBusy   = errors.New("Someone else is typing (another window or a paste)")
	ErrWriterLost   = errors.New("Someone else took over typing")
)

// The close codes the controller sends in its closed control frame.
const (
	closeNormal         = 1000
	closeAuthorityEnded = 4401
	closeNotAllowed     = 4403
	closePaneGone       = 4404
)

// OpenSupervisorTerminal opens a Supervisor's confined terminal with a one-use ticket.
// The user session goes to the ticket request only; the WebSocket carries the ticket.
func (c *Client) OpenSupervisorTerminal(ctx context.Context, id int64, typing bool) (agentterm.Stream, error) {
	purpose := "watch"
	if typing {
		purpose = "type"
	}
	setup, cancel := context.WithTimeout(ctx, c.http.Timeout)
	defer cancel()
	ticket, err := c.SupervisorTicket(setup, id, purpose)
	if err != nil {
		return nil, err
	}
	location := c.base
	location.Scheme = "ws"
	if c.base.Scheme == "https" {
		location.Scheme = "wss"
	}
	location.Path = supervisorSessionsPath + "/" + strconv.FormatInt(id, 10) + "/terminal"
	location.RawQuery = url.Values{"purpose": {purpose}}.Encode() // the ticket is bound to its purpose
	cfg := websocket.Config{Location: &location, Origin: &url.URL{Scheme: c.base.Scheme, Host: c.base.Host}, Version: websocket.ProtocolVersionHybi13, Protocol: []string{"deck-terminal." + ticket}}
	conn, err := cfg.DialContext(setup)
	if err != nil {
		if setup.Err() != nil {
			return nil, setup.Err()
		}
		return nil, errors.New("could not connect to the Supervisor terminal")
	}
	conn.MaxPayloadBytes = 65536
	s := &supervisorStream{conn: conn, typing: typing}
	if typing {
		if err := s.send(func() error { return websocket.JSON.Send(conn, map[string]any{"type": "mode", "readOnly": false}) }); err != nil {
			conn.Close()
			return nil, ErrDisconnected
		}
	}
	return s, nil
}

// supervisorStream is the Supervisor terminal. Binary frames are output. Text
// frames are control messages and never reach the terminal.
type supervisorStream struct {
	conn   *websocket.Conn
	typing bool
	write  sync.Mutex // input, the mode message and pong answers share one writer
}

type supervisorFrame struct {
	binary bool
	data   []byte
}

var supervisorFrames = websocket.Codec{Unmarshal: func(data []byte, kind byte, out any) error {
	*out.(*supervisorFrame) = supervisorFrame{binary: kind == websocket.BinaryFrame, data: data}
	return nil
}}

func (s *supervisorStream) send(fn func() error) error {
	s.write.Lock()
	defer s.write.Unlock()
	return fn()
}

func (s *supervisorStream) ReadOutput() ([]byte, error) {
	for {
		var frame supervisorFrame
		if err := supervisorFrames.Receive(s.conn, &frame); err != nil {
			return nil, ErrDisconnected // no closed frame came first
		}
		if frame.binary {
			return frame.data, nil
		}
		if err := s.control(frame.data); err != nil {
			return nil, err
		}
	}
}

// control handles one text frame. It returns nil for a frame that only
// informs; the terminal stays open. Unknown or invalid text is dropped.
func (s *supervisorStream) control(data []byte) error {
	var frame struct {
		Type string
		Code int
	}
	if json.Unmarshal(data, &frame) != nil {
		return nil
	}
	switch frame.Type {
	case "ping":
		// The controller drops a client that does not answer.
		if s.send(func() error { return websocket.JSON.Send(s.conn, map[string]string{"type": "pong"}) }) != nil {
			return ErrDisconnected
		}
	case "writer_busy":
		return ErrWriterBusy
	case "writer_lost":
		return ErrWriterLost
	case "closed":
		// The Go library drops the close reason; this frame carries it.
		switch frame.Code {
		case closeAuthorityEnded:
			return ErrSignInNeeded
		case closeNotAllowed:
			return ErrNotAllowed
		case closePaneGone:
			return ErrPaneGone
		case closeNormal:
			return io.EOF
		}
		return ErrDisconnected
	}
	return nil // mode, pane_busy and input_limited do not end the terminal
}

func (s *supervisorStream) WriteInput(data []byte) error {
	if !s.typing {
		return errors.New("Supervisor terminal is read-only")
	}
	return s.send(func() error { return websocket.Message.Send(s.conn, data) })
}

// Resize sends nothing: the Supervisor's pane keeps its own size.
func (s *supervisorStream) Resize(rows, cols int) error { return nil }

func (s *supervisorStream) Close() error {
	// Bound the close handshake even when an input write is already blocked.
	s.conn.SetWriteDeadline(time.Now().Add(250 * time.Millisecond))
	return s.conn.Close()
}
