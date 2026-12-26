package wa

import (
	"context"
	"errors"
	"io"
	"testing"
	"time"

	"go.mau.fi/whatsmeow/types/events"

	"synth.local/whatsapp/internal/logx"
)

type timer struct {
	after time.Duration
	fire  chan time.Time
}

type dialled struct {
	ctx    context.Context
	answer chan error
}

// rig runs the loop on a session with a simulated WhatsApp and clock. The test
// sees each dial and each timer, and decides when they end.
type rig struct {
	t      *testing.T
	s      *session
	ctx    context.Context
	stop   context.CancelFunc
	dials  chan dialled
	timers chan timer
	hungUp chan struct{}
	done   chan struct{}
}

func startRig(t *testing.T, linked bool) *rig {
	t.Helper()
	ctx, stop := context.WithCancel(context.Background())
	r := &rig{t: t, s: newSession(), ctx: ctx, stop: stop, dials: make(chan dialled),
		timers: make(chan timer), hungUp: make(chan struct{}, 100), done: make(chan struct{})}
	r.s.linked = func() bool { return linked }
	r.s.online = func() bool { return true }
	r.s.hangUp = func() { r.hungUp <- struct{}{} }
	r.s.dial = func(ctx context.Context) error {
		answer := make(chan error)
		select {
		case r.dials <- dialled{ctx, answer}:
			return <-answer
		case <-ctx.Done():
			return ctx.Err()
		}
	}
	k := &keeper{session: r.s, log: logx.New(io.Discard), random: func() float64 { return 0.5 },
		after: func(d time.Duration) <-chan time.Time {
			fire := make(chan time.Time)
			select {
			case r.timers <- timer{d, fire}:
			case <-ctx.Done():
			}
			return fire
		}}
	go func() { k.keep(ctx); close(r.done) }()
	t.Cleanup(r.end)
	return r
}

func (r *rig) end() {
	r.stop()
	select {
	case <-r.done:
	case <-time.After(5 * time.Second):
		r.t.Error("the loop did not stop")
	}
}

// dial waits for the next attempt, lets it end with result and returns the
// timer of its sign-in. That timer starts before the dial, so the dial counts.
func (r *rig) dial(result error) timer {
	r.t.Helper()
	signIn := r.timer(time.Minute)
	select {
	case d := <-r.dials:
		// Connect gets the context of the loop, which has no time limit.
		if d.ctx != r.ctx {
			r.t.Error("the dial has a context of its own")
		}
		d.answer <- result
		return signIn
	case <-time.After(5 * time.Second):
		r.t.Fatal("no attempt to connect")
		return timer{}
	}
}

// timer waits for the next timer of the loop and checks its length.
func (r *rig) timer(want time.Duration) timer {
	r.t.Helper()
	select {
	case next := <-r.timers:
		if next.after != want {
			r.t.Fatalf("a timer of %s, want %s", next.after, want)
		}
		return next
	case <-time.After(5 * time.Second):
		r.t.Fatalf("no timer of %s", want)
		return timer{}
	}
}

// fire ends a timer. It fails if the loop no longer waits for it.
func (r *rig) fire(next timer) {
	r.t.Helper()
	select {
	case next.fire <- time.Time{}:
	case <-time.After(5 * time.Second):
		r.t.Fatalf("the loop does not wait for the timer of %s", next.after)
	}
}

// wait checks the wait before the next attempt, which gets a tenth of jitter
// here, and ends it.
func (r *rig) wait(seconds int) {
	r.t.Helper()
	r.fire(r.timer(time.Duration(seconds) * 1100 * time.Millisecond))
}

// connect lets the next attempt succeed and returns the timer of a stable
// connection.
func (r *rig) connect() timer {
	r.t.Helper()
	r.dial(nil)
	r.s.handle(&events.Connected{})
	return r.timer(time.Minute)
}

func TestBackoffGrowsAndResets(t *testing.T) {
	r := startRig(t, true)
	down := errors.New("down")
	r.dial(down) // the first attempt is at once
	for _, seconds := range []int{1, 2, 5, 15, 30, 60, 300, 300} {
		r.wait(seconds)
		r.dial(down)
	}

	// A connection that stays for a minute starts the waits again.
	r.wait(300)
	r.fire(r.connect())
	r.s.handle(&events.Disconnected{})
	r.wait(1)

	// A short one does not.
	r.connect()
	r.s.handle(&events.Disconnected{})
	r.wait(2)
}

func TestSignInThatNeverEndsIsClosed(t *testing.T) {
	r := startRig(t, true)
	signIn := r.dial(nil)
	<-r.hungUp // Connect hangs up before it dials
	r.fire(signIn)
	r.wait(1)
	select {
	case <-r.hungUp:
	default:
		t.Error("the connection was not closed")
	}
	r.dial(nil)
}

func TestSilentConnectionReconnects(t *testing.T) {
	r := startRig(t, true)
	r.connect()
	r.s.handle(&events.KeepAliveTimeout{LastSuccess: time.Now().Add(-4 * time.Minute)})
	r.wait(1)
	r.dial(nil)
}

// stays checks that the loop has closed the connection, tries nothing more and
// runs until it is stopped.
func (r *rig) stays() {
	r.t.Helper()
	select {
	case <-r.hungUp:
	case <-time.After(5 * time.Second):
		r.t.Fatal("the connection was not closed")
	}
	select {
	case <-r.dials:
		r.t.Fatal("a final state dialled")
	case <-r.timers:
		r.t.Fatal("a final state started a timer")
	case <-r.done:
		r.t.Fatal("the loop ended by itself")
	case <-time.After(50 * time.Millisecond):
	}
}

func TestLoggedOutStops(t *testing.T) {
	for name, event := range map[string]any{
		"logged out": &events.LoggedOut{Reason: events.ConnectFailureLoggedOut},
		"banned":     &events.TemporaryBan{},
		"replaced":   &events.StreamReplaced{},
		"outdated":   &events.ClientOutdated{},
	} {
		t.Run(name, func(t *testing.T) {
			r := startRig(t, true)
			r.connect()
			<-r.hungUp // the one of Connect
			r.s.handle(event)
			r.stays()
		})
	}
}

func TestStartWithoutLinkStaysUp(t *testing.T) {
	r := startRig(t, false)
	r.timer(time.Minute) // Connect, which dials nothing without a link
	r.stays()
	if state := r.s.State(); state != LoggedOut {
		t.Errorf("state %s, want logged_out", state)
	}
}
