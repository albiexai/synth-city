package wa

import (
	"time"

	"go.mau.fi/whatsmeow/types/events"
)

// State is the state of the link, as a fixed code that hello can report.
type State string

// The states. The last four are final: only a new start of the connector, after
// an administrator has corrected the cause, tries again.
const (
	Connecting   State = "connecting"
	Connected    State = "connected"
	Disconnected State = "disconnected"
	LoggedOut    State = "logged_out"
	Banned       State = "banned" // also for a time
	Replaced     State = "replaced"
	Outdated     State = "outdated"
)

// Final says that no attempt to connect can help.
func (s State) Final() bool {
	return s == LoggedOut || s == Banned || s == Replaced || s == Outdated
}

// silence is the age of the last good keepalive after which the connection
// counts as lost.
const silence = 3 * time.Minute

// handle takes an event of the library. False means that the library sends no
// receipt for this delivery.
func (s *session) handle(event any) bool {
	switch e := event.(type) {
	case *events.Message, *events.UndecryptableMessage:
		// No part reads messages yet, so none is confirmed. With the event
		// buffer off, a second delivery does not reach the handler. The trial
		// has not confirmed what WhatsApp does.
		return false
	case *events.Connected:
		s.setConnected()
	case *events.Disconnected, *events.ConnectFailure, *events.ManualLoginReconnect:
		s.set(Disconnected)
	case *events.KeepAliveTimeout:
		// The library's forced reconnect is off with its automatic one.
		if s.now().Sub(e.LastSuccess) > silence {
			s.Disconnect()
		}
	case *events.LoggedOut:
		// The library calls this reason BANNED.
		if e.Reason == events.ConnectFailureUnknownLogout {
			s.set(Banned)
		} else {
			s.set(LoggedOut)
		}
	case *events.TemporaryBan:
		s.set(Banned)
	case *events.StreamReplaced:
		s.set(Replaced)
	case *events.ClientOutdated:
		s.set(Outdated)
	}
	return true
}

// setConnected takes the library's Connected event. The library sends it from
// its own goroutine, so it can come after the connection has closed, and then no
// later event corrects the state. The second look covers a close between the
// first look and the change. s.mu is not held: a dial makes online wait.
func (s *session) setConnected() {
	if !s.online() {
		return
	}
	s.set(Connected)
	if !s.online() {
		s.set(Disconnected)
	}
}
