package wa

import (
	"context"
	"math/rand/v2"
	"time"

	"synth.local/whatsapp/internal/logx"
)

const (
	// A connection that lasts this long starts the waits again.
	stableAfter = time.Minute
	// A sign-in that is not finished this long after its attempt began, the dial
	// included, is closed. The rule for missed keepalives does not see it while
	// the server answers them.
	signInLimit = time.Minute
)

type keeper struct {
	session Session
	log     *logx.Log
	after   func(time.Duration) <-chan time.Time
	random  func() float64
	once    bool // return at the first connection or final state
}

func newKeeper(session Session, log *logx.Log) *keeper {
	return &keeper{session: session, log: log, after: time.After, random: rand.Float64}
}

// Keep holds the session connected until ctx ends. ctx also lasts as long as
// each connection, so it must have no time limit. In a final state Keep closes
// the connection and waits, so that hello can report the state and the service
// manager does not start the connector again and again.
func Keep(ctx context.Context, session Session, log *logx.Log) {
	newKeeper(session, log).keep(ctx)
}

func (k *keeper) keep(ctx context.Context) {
	var waited backoff
	var logged State
	var signIn <-chan time.Time // the sign-in limit of the last attempt
	first := true               // the first attempt has no wait
	for ctx.Err() == nil {
		state := k.session.State()
		if state != logged {
			logged = state
			k.log.Write(logx.Link(string(state)))
		}
		switch {
		case k.once && (state == Connected || state.Final()):
			return
		case state.Final():
			k.session.Disconnect()
			<-ctx.Done()
		case state == Connected:
			if k.await(ctx, Connected, k.after(stableAfter)) {
				waited = 0
				k.await(ctx, Connected, nil)
			}
		case state == Connecting:
			if k.await(ctx, Connecting, signIn) {
				k.session.Disconnect()
			}
		default: // Disconnected
			if !first && !k.await(ctx, Disconnected, k.after(waited.next(k.random()))) {
				continue
			}
			first = false
			signIn = k.after(signInLimit) // before the dial, which counts
			// The state tells the result. The error adds nothing to it.
			_ = k.session.Connect(ctx)
		}
	}
}

// await waits while the state stays. It says whether the time ran out.
func (k *keeper) await(ctx context.Context, state State, timeout <-chan time.Time) bool {
	for k.session.State() == state {
		select {
		case <-ctx.Done():
			return false
		case <-k.session.Changes():
		case <-timeout:
			return true
		}
	}
	return false
}
