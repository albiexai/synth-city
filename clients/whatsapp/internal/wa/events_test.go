package wa

import (
	"context"
	"errors"
	"testing"
	"time"

	"go.mau.fi/whatsmeow/types/events"
)

func TestEventsBecomeStates(t *testing.T) {
	now := time.Date(2026, 1, 1, 12, 0, 0, 0, time.UTC)
	lastGood := func(age time.Duration) any { return &events.KeepAliveTimeout{LastSuccess: now.Add(-age)} }
	connected := &events.Connected{}
	for _, c := range []struct {
		name   string
		events []any
		want   State
		closed bool
		final  bool
	}{
		{"connected", []any{connected}, Connected, false, false},
		{"disconnected", []any{connected, &events.Disconnected{}}, Disconnected, false, false},
		{"refused by the server", []any{connected, &events.ConnectFailure{}}, Disconnected, false, false},
		{"restart request", []any{connected, &events.ManualLoginReconnect{}}, Disconnected, false, false},
		{"one missed keepalive", []any{connected, lastGood(3 * time.Minute)}, Connected, false, false},
		{"silent connection", []any{connected, lastGood(3*time.Minute + time.Second)}, Disconnected, true, false},
		{"logged out", []any{&events.LoggedOut{Reason: events.ConnectFailureLoggedOut}}, LoggedOut, false, true},
		{"phone logged out", []any{&events.LoggedOut{Reason: events.ConnectFailureMainDeviceGone}}, LoggedOut, false, true},
		{"banned", []any{&events.LoggedOut{Reason: events.ConnectFailureUnknownLogout}}, Banned, false, true},
		{"banned for a time", []any{&events.TemporaryBan{}}, Banned, false, true},
		{"replaced", []any{&events.StreamReplaced{}}, Replaced, false, true},
		{"outdated", []any{&events.ClientOutdated{}}, Outdated, false, true},
		// The library sends events in parallel, so a late one can follow.
		{"final stays", []any{&events.TemporaryBan{}, &events.Disconnected{}, connected}, Banned, false, true},
	} {
		t.Run(c.name, func(t *testing.T) {
			closed, dials := false, 0
			s := newSession()
			s.now = func() time.Time { return now }
			s.hangUp = func() { closed = true }
			s.linked = func() bool { return true }
			s.online = func() bool { return true }
			s.dial = func(context.Context) error { dials++; return nil }
			for _, event := range c.events {
				if !s.handle(event) {
					t.Errorf("%T was not accepted", event)
				}
			}
			if s.State() != c.want || closed != c.closed || s.State().Final() != c.final {
				t.Fatalf("state %s, closed %v, final %v", s.State(), closed, s.State().Final())
			}
			select {
			case <-s.Changes():
			default:
				t.Fatal("no signal of a change")
			}
			if err := s.Connect(context.Background()); c.final && (err == nil || dials != 0) {
				t.Fatalf("a final state dialled %d times, error %v", dials, err)
			}
		})
	}
}

func TestMessageGetsNoReceipt(t *testing.T) {
	s := newSession()
	for _, event := range []any{&events.Message{}, &events.UndecryptableMessage{}} {
		if s.handle(event) {
			t.Errorf("%T was accepted, so the library would send a receipt", event)
		}
	}
}

func TestLateConnectedIsIgnored(t *testing.T) {
	// looks is the socket at each look. signals counts the changes to read.
	for name, c := range map[string]struct {
		looks   []bool
		signals int
	}{
		"after the close":   {[]bool{false, false}, 0},
		"during the change": {[]bool{true, false}, 1},
	} {
		t.Run(name, func(t *testing.T) {
			s := newSession()
			s.online = func() bool {
				open := c.looks[0]
				c.looks = c.looks[1:]
				return open
			}
			s.handle(&events.Disconnected{})
			s.handle(&events.Connected{})
			if s.State() != Disconnected || len(s.Changes()) != c.signals {
				t.Fatalf("state %s with %d signals", s.State(), len(s.Changes()))
			}
		})
	}
}

func TestConnectReportsItsState(t *testing.T) {
	s := newSession()
	s.linked = func() bool { return true }
	hungUp := false
	s.hangUp = func() { hungUp = true }
	s.dial = func(context.Context) error {
		if !hungUp {
			t.Error("dialled before the old connection was closed")
		}
		if s.State() != Connecting {
			t.Errorf("state %s during the dial", s.State())
		}
		return errors.New("zebra-marker")
	}
	err := s.Connect(context.Background())
	// The library's text can quote what the other side sent.
	if !errors.Is(err, ErrNotReached) || s.State() != Disconnected {
		t.Fatalf("error %v, state %s", err, s.State())
	}
}
