package wa

import (
	"context"
	"errors"
	"io"
	"slices"
	"strings"
	"testing"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/types/events"

	"synth.local/whatsapp/internal/logx"
)

// scan runs Scan on a session whose QR codes come from codes, with short
// limits. It returns the error and the session, and fails when Scan hangs.
func scan(t *testing.T, ctx context.Context, restart time.Duration, codes chan whatsmeow.QRChannelItem, show func(*session, string)) (error, *session) {
	t.Helper()
	before, after := firstCodeLimit, restartLimit
	t.Cleanup(func() { firstCodeLimit, restartLimit = before, after })
	firstCodeLimit, restartLimit = 100*time.Millisecond, restart
	s := newSession()
	hungUp, asked := false, false
	s.hangUp = func() { hungUp = true }
	s.codes = func(context.Context) (<-chan whatsmeow.QRChannelItem, error) { asked = true; return codes, nil }
	// The library needs the request for codes before the dial.
	s.dial = func(context.Context) error {
		if !asked {
			t.Error("dialled before the codes were asked for")
		}
		return nil
	}
	ended := make(chan error, 1)
	go func() { ended <- s.Scan(ctx, func(c string) { show(s, c) }) }()
	select {
	case err := <-ended:
		// Also after an error: the library would still accept a scan.
		if !hungUp || s.State() != Disconnected {
			t.Errorf("hung up %v, state %s", hungUp, s.State())
		}
		return err, s
	case <-time.After(5 * time.Second):
		t.Fatal("Scan did not end")
		return nil, nil
	}
}

func codes(items ...whatsmeow.QRChannelItem) chan whatsmeow.QRChannelItem {
	ch := make(chan whatsmeow.QRChannelItem, len(items))
	for _, item := range items {
		ch <- item
	}
	return ch
}

func code(c string) whatsmeow.QRChannelItem {
	return whatsmeow.QRChannelItem{Event: whatsmeow.QRChannelEventCode, Code: c}
}

func TestScanShowsCodesUntilThePhoneAnswers(t *testing.T) {
	failed := whatsmeow.QRChannelItem{Event: whatsmeow.QRChannelEventError, Error: errors.New("zebra")}
	for name, c := range map[string]struct {
		last []whatsmeow.QRChannelItem // none: the library closes the channel
		want string                    // in the error; empty for success
	}{
		"scanned":   {[]whatsmeow.QRChannelItem{whatsmeow.QRChannelSuccess}, ""},
		"too late":  {[]whatsmeow.QRChannelItem{whatsmeow.QRChannelTimeout}, ErrNotScanned.Error()},
		"no answer": {nil, ErrNotScanned.Error()},
		"failed":    {[]whatsmeow.QRChannelItem{failed}, "did not make the link (error)"},
	} {
		t.Run(name, func(t *testing.T) {
			items := codes(append([]whatsmeow.QRChannelItem{code("one"), code("two")}, c.last...)...)
			if c.last == nil {
				close(items)
			}
			var shown []string
			err, _ := scan(t, context.Background(), 10*time.Millisecond, items, func(_ *session, c string) { shown = append(shown, c) })
			if !slices.Equal(shown, []string{"one", "two"}) {
				t.Errorf("shown %q", shown)
			}
			switch {
			case c.want == "" && err != nil:
				t.Error(err)
			case c.want != "" && (err == nil || !strings.Contains(err.Error(), c.want) || strings.Contains(err.Error(), "zebra")):
				t.Errorf("error %v, want %q", err, c.want)
			}
		})
	}
}

// ended has an error and no Done signal, as a context that ends just when the
// library closes the codes.
type ended struct{ context.Context }

func (ended) Err() error { return context.Canceled }

// The library leaves the channel open when the connector hangs up, for example
// after missed keepalives.
func TestScanEndsWithoutTheLibrary(t *testing.T) {
	cancelled, stop := context.WithCancel(context.Background())
	stop()
	lost := func(s *session, _ string) { s.handle(&events.Disconnected{}) }
	closed := codes()
	close(closed)
	for name, c := range map[string]struct {
		ctx   context.Context
		codes chan whatsmeow.QRChannelItem
		want  error
	}{
		"no first code":   {context.Background(), codes(), ErrNotReached},
		"stopped":         {cancelled, codes(), context.Canceled},
		"connection lost": {context.Background(), codes(code("one")), ErrNotReached},
		"stopped, closed": {ended{context.Background()}, closed, context.Canceled},
	} {
		t.Run(name, func(t *testing.T) {
			if err, _ := scan(t, c.ctx, 10*time.Millisecond, c.codes, lost); !errors.Is(err, c.want) {
				t.Errorf("error %v, want %v", err, c.want)
			}
		})
	}
	s := newSession()
	s.codes = func(context.Context) (<-chan whatsmeow.QRChannelItem, error) { return nil, errors.New("zebra") }
	if err := s.Scan(context.Background(), nil); err != ErrNotReached {
		t.Errorf("without codes: %v", err)
	}
}

// The limit is for the first code. A scan can take longer than that.
func TestScanOutlastsTheLimitForTheFirstCode(t *testing.T) {
	items := make(chan whatsmeow.QRChannelItem, 2)
	items <- code("one")
	err, _ := scan(t, context.Background(), 10*time.Millisecond, items, func(*session, string) {
		time.AfterFunc(3*firstCodeLimit, func() { items <- whatsmeow.QRChannelSuccess })
	})
	if err != nil {
		t.Error(err)
	}
}

// The library asks for a new connection after the scan. Not confirmed by the trial.
func TestScanWaitsForTheRequestForANewConnection(t *testing.T) {
	scanned := codes(code("one"), whatsmeow.QRChannelSuccess)
	requested := make(chan struct{})
	err, _ := scan(t, context.Background(), time.Minute, scanned, func(s *session, _ string) {
		go func() {
			time.Sleep(50 * time.Millisecond)
			close(requested)
			s.handle(&events.ManualLoginReconnect{})
		}()
	})
	select {
	case <-requested:
	default:
		t.Error("Scan ended before the request")
	}
	if err != nil {
		t.Error(err)
	}
}

func TestConfirmEndsAtTheFirstConnectionOrAFinalState(t *testing.T) {
	for state, want := range map[State]bool{Connected: true, Banned: false} {
		s := newSession()
		s.linked, s.hangUp = func() bool { return true }, func() {}
		s.dial = func(context.Context) error { s.set(state); return nil }
		ctx, stop := context.WithTimeout(context.Background(), 5*time.Second)
		if got := Confirm(ctx, s, logx.New(io.Discard)); got != want || ctx.Err() != nil {
			t.Errorf("Confirm with %s = %v, context %v", state, got, ctx.Err())
		}
		stop()
	}
}
