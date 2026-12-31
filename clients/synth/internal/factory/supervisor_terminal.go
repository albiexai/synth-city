package factory

import (
	"context"
	"encoding/json"
	"errors"
	"net/url"
	"strconv"
	"sync"
	"sync/atomic"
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
	ErrWriterLost   = errors.New("Someone else took over typing · press t to type again")
)

// endedError is an end that the controller explained. Its text is the screen's text, and it
// still counts as a disconnect.
type endedError string

func (e endedError) Error() string { return string(e) }
func (e endedError) Unwrap() error { return ErrDisconnected }

// endedText is what a closed frame's reason says, in the words of the web terminal.
var endedText = map[string]string{
	"terminal_ended":     "The Supervisor terminal ended unexpectedly.",
	"terminal_error":     "The factory could not continue the Supervisor terminal.",
	"heartbeat_timeout":  "The terminal connection timed out.",
	"output_backlog":     "The terminal could not keep up with output.",
	"snapshot_too_large": "The terminal snapshot is too large.",
	"detach":             "Terminal detached.",
	"disconnect":         "Terminal connection interrupted.",
}

// ErrEnded is an end that the user did not ask for and the controller gave no other reason for.
var ErrEnded error = endedError(endedText["terminal_ended"])

// The controller closes normally only when the client asked, and this client only asks by
// closing the socket, so a normal close that arrives here is an end the user did not ask for.
func endedBy(code int, reason string) error {
	if text, ok := endedText[reason]; ok {
		return endedError(text)
	}
	if code == closeNormal {
		return ErrEnded
	}
	return ErrDisconnected // an unknown reason keeps the old text
}

// typingLostNotice is shown in the pane when another connection takes over typing. The
// terminal stays open and watches. The Supervisor screen says the same after Ctrl-].
const typingLostNotice = "\r\n\x1b[7m Someone else took over typing · Ctrl-] then t to type again \x1b[0m\r\n"

// The close codes the controller sends in its closed control frame.
const (
	closeNormal         = 1000
	closeAuthorityEnded = 4401
	closeNotAllowed     = 4403
	closePaneGone       = 4404
)

// maxPaneSide bounds the pane size that the client accepts: the screen it keeps grows with it.
const maxPaneSide = 500

// supervisorSilence is how long the terminal may receive no frame before it counts as lost.
// The controller sends a ping every 20 seconds.
const supervisorSilence = 60 * time.Second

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
	// The ticket is bound to its purpose. sizes says that this client follows the pane's size (#3563).
	location.RawQuery = url.Values{"purpose": {purpose}, "sizes": {"1"}}.Encode()
	cfg := websocket.Config{Location: &location, Origin: &url.URL{Scheme: c.base.Scheme, Host: c.base.Host}, Version: websocket.ProtocolVersionHybi13, Protocol: []string{"deck-terminal." + ticket}}
	conn, err := cfg.DialContext(setup)
	if err != nil {
		if setup.Err() != nil {
			return nil, setup.Err()
		}
		return nil, errors.New("could not connect to the Supervisor terminal")
	}
	conn.MaxPayloadBytes = 65536
	s := &supervisorStream{conn: conn, typing: typing, silence: supervisorSilence}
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
	conn    *websocket.Conn
	typing  bool
	silence time.Duration // the longest wait for the next frame
	lost    atomic.Bool   // another connection took over typing: input is dropped and the pane watches
	write   sync.Mutex    // input, the mode message and pong answers share one writer
	cols    int           // the pane's size, 0 until the controller tells a usable one; see PaneSize
	rows    int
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
		// A lost network sends no close. Without a deadline the pane would look live.
		s.conn.SetReadDeadline(time.Now().Add(s.silence))
		if err := supervisorFrames.Receive(s.conn, &frame); err != nil {
			return nil, ErrDisconnected // no closed frame came first
		}
		if frame.binary {
			return frame.data, nil
		}
		out, err := s.control(frame.data)
		if err != nil || len(out) > 0 {
			return out, err
		}
	}
}

// control handles one text frame. It returns nothing for a frame that only informs, so the
// terminal stays open; text to show comes back as output. Unknown or invalid text is dropped.
func (s *supervisorStream) control(data []byte) ([]byte, error) {
	var frame struct {
		Type   string
		Code   int
		Reason string
		Cols   int
		Rows   int
	}
	if json.Unmarshal(data, &frame) != nil {
		return nil, nil
	}
	switch frame.Type {
	case "size":
		// A v4.6 controller sends none. A size that makes no sense changes nothing.
		if min(frame.Cols, frame.Rows) > 0 && max(frame.Cols, frame.Rows) <= maxPaneSide {
			s.cols, s.rows = frame.Cols, frame.Rows
		}
	case "ping":
		// The controller drops a client that does not answer.
		if s.send(func() error { return websocket.JSON.Send(s.conn, map[string]string{"type": "pong"}) }) != nil {
			return nil, ErrDisconnected
		}
	case "writer_busy":
		return nil, ErrWriterBusy
	case "writer_lost":
		// The controller keeps the connection open as a watcher. So does this client: it
		// never asks for typing again by itself.
		if s.typing && !s.lost.Swap(true) {
			return []byte(typingLostNotice), nil
		}
	case "closed":
		// The Go library drops the close reason; this frame carries it.
		switch frame.Code {
		case closeAuthorityEnded:
			return nil, ErrSignInNeeded
		case closeNotAllowed:
			return nil, ErrNotAllowed
		case closePaneGone:
			return nil, ErrPaneGone
		}
		return nil, endedBy(frame.Code, frame.Reason)
	}
	return nil, nil // mode, pane_busy and input_limited do not end the terminal
}

// PaneSize is the size that the output from the last ReadOutput was drawn for, or 0, 0 when the
// controller told none. Only the goroutine that calls ReadOutput may call it.
func (s *supervisorStream) PaneSize() (cols, rows int) { return s.cols, s.rows }

// TypingLost says that another connection took over typing while this one was attached.
func (s *supervisorStream) TypingLost() bool { return s.lost.Load() }

func (s *supervisorStream) WriteInput(data []byte) error {
	if !s.typing {
		return errors.New("Supervisor terminal is read-only")
	}
	if s.lost.Load() {
		return nil // watching now: the keys go nowhere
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
