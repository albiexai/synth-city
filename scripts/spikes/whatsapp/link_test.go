package main

import (
	"context"
	"errors"
	"sync/atomic"
	"testing"
	"time"

	"go.mau.fi/whatsmeow/types/events"
)

// lines is an adapter with a fake network: it shows each wait and each attempt.
type lines struct {
	p       *phone
	clock   atomic.Int64
	waited  chan time.Duration
	dials   chan struct{}
	limit   chan time.Time // fires the sign-in limit
	hungUp  atomic.Int32
	failing atomic.Bool
}

func keeping(t *testing.T) *lines {
	t.Helper()
	s, _ := start(t, t.TempDir(), false)
	l := &lines{waited: make(chan time.Duration, 8), dials: make(chan struct{}, 8), limit: make(chan time.Time)}
	l.clock.Store(1)
	l.p = &phone{spike: s, up: make(chan struct{}), lost: make(chan bool, 1),
		now:    func() time.Time { return time.Unix(0, l.clock.Load()) },
		hangUp: func() { l.hungUp.Add(1) },
		expire: func(time.Duration) <-chan time.Time { return l.limit },
		after: func(d time.Duration) <-chan time.Time {
			l.waited <- d
			fired := make(chan time.Time, 1)
			fired <- time.Time{}
			return fired
		},
		dial: func() error {
			l.dials <- struct{}{}
			if l.failing.Load() {
				return errors.New("no network")
			}
			return nil
		}}
	ctx, stop := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { l.p.reconnect(ctx); close(done) }()
	t.Cleanup(func() { stop(); <-done })
	return l
}

// attempt waits for the next dial and says how long the program waited before it.
func (l *lines) attempt(t *testing.T) (waited time.Duration) {
	t.Helper()
	select {
	case <-l.dials:
	case <-time.After(5 * time.Second):
		t.Fatal("no attempt")
	}
	select {
	case waited = <-l.waited:
	default:
	}
	return waited
}

func (l *lines) none(t *testing.T, what string) {
	t.Helper()
	select {
	case <-l.dials:
		t.Errorf("%s: an attempt", what)
	case <-time.After(50 * time.Millisecond):
	}
}

func near(t *testing.T, what string, got, want time.Duration) {
	t.Helper()
	if got < want || got >= want+want/5 {
		t.Errorf("%s: waited %v, want about %v", what, got, want)
	}
}

func TestTheLibraryDoesNotReconnectOrKeepSentMessages(t *testing.T) {
	c := offline(t, false).client
	if c.EnableAutoReconnect || !c.DisableLoginAutoReconnect || c.UseRetryMessageStore {
		t.Errorf("auto %v, login off %v, retry store %v", c.EnableAutoReconnect, c.DisableLoginAutoReconnect, c.UseRetryMessageStore)
	}
}

func TestReconnectWaitsAsTheProduct(t *testing.T) {
	l := keeping(t)
	for _, want := range []time.Duration{time.Second, 2 * time.Second, 5 * time.Second} {
		l.p.handle(&events.Disconnected{})
		near(t, "in a row", l.attempt(t), want)
	}
	l.p.handle(&events.Connected{})
	l.clock.Add(int64(stableAfter))
	l.p.handle(&events.ConnectFailure{})
	near(t, "after a stable connection", l.attempt(t), time.Second)

	l.p.linking.Store(true)
	l.p.handle(&events.ManualLoginReconnect{})
	if got := l.attempt(t); got != 0 {
		t.Errorf("after a new link: waited %v", got)
	}
	l.p.handle(&events.ManualLoginReconnect{})
	near(t, "asked again", l.attempt(t), 2*time.Second)
	l.failing.Store(true)
	l.p.handle(&events.Disconnected{})
	l.attempt(t)
	l.failing.Store(false)
	near(t, "after a failed dial", l.attempt(t), 15*time.Second)
}

// A new link ends with the request for a new connection and then the close of the old one.
func TestOneLossGivesOneAttempt(t *testing.T) {
	l := keeping(t)
	wait := l.p.after
	l.p.after = func(d time.Duration) <-chan time.Time {
		l.p.handle(&events.ConnectFailure{}) // a second signal, before the old one is closed
		return wait(d)
	}
	l.p.handle(&events.Disconnected{})
	l.attempt(t)
	l.none(t, "the same loss")
}

// Only the restart that ends a new link has no wait. A run that did not link has none.
func TestARestartRequestWaitsWithoutANewLink(t *testing.T) {
	l := keeping(t)
	for _, want := range []time.Duration{time.Second, 2 * time.Second} {
		l.p.handle(&events.ManualLoginReconnect{})
		near(t, "asked", l.attempt(t), want)
	}
}

func TestReconnectClosesASilentOrUnfinishedConnection(t *testing.T) {
	l := keeping(t)
	l.p.handle(&events.KeepAliveTimeout{LastSuccess: l.p.now()})
	l.none(t, "a recent keepalive")
	l.p.handle(&events.KeepAliveTimeout{LastSuccess: l.p.now().Add(-silence - 1)})
	l.attempt(t)
	before := l.hungUp.Load()
	l.limit <- time.Time{} // no Connected event came
	l.attempt(t)
	if l.hungUp.Load() < before+2 {
		t.Errorf("hung up %d times after %d", l.hungUp.Load(), before)
	}
}

func TestReconnectStopsWhenNoAttemptCanHelp(t *testing.T) {
	for _, end := range []any{&events.LoggedOut{}, &events.TemporaryBan{}, &events.StreamReplaced{}, &events.ClientOutdated{}} {
		l := keeping(t)
		l.p.handle(end)
		l.p.handle(&events.Disconnected{})
		l.none(t, "final")
	}
}
