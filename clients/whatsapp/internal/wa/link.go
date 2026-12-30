package wa

import (
	"cmp"
	"context"
	"errors"
	"fmt"
	"time"

	"go.mau.fi/whatsmeow"

	"synth.local/whatsapp/internal/logx"
)

// ErrNotScanned says that the QR codes of the library ended without a link.
var ErrNotScanned = errors.New("the link was not made before the QR codes ended")

// The limits of Scan. Tests shorten them.
var (
	firstCodeLimit = signInLimit      // from the dial to the first code
	restartLimit   = 10 * time.Second // after the scan, or after a lost connection
)

// Scan links an unlinked session: show gets each QR code of the library until a
// phone has scanned one and the library has saved the link. Call Confirm next.
func (s *session) Scan(ctx context.Context, show func(code string)) error {
	// The library needs this request before the dial.
	codes, err := s.codes(ctx)
	if err != nil {
		return ErrNotReached
	}
	// Also after an error: the library would still accept a scan.
	defer s.Disconnect()
	s.set(Connecting) // so that the event handler reports the end of it
	if err := s.dial(ctx); err != nil {
		return ErrNotReached
	}
	first := time.After(firstCodeLimit)
	var lost <-chan time.Time
	for {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-first:
			return ErrNotReached
		case <-lost:
			return ErrNotReached
		case <-s.changed:
			// The library can end a connection and leave codes open. A result
			// that is on its way still has a moment.
			if s.State() != Connecting {
				lost = time.After(restartLimit)
			}
		case item, open := <-codes:
			if !open {
				return cmp.Or(ctx.Err(), ErrNotScanned)
			}
			switch item.Event {
			case whatsmeow.QRChannelEventCode:
				first = nil
				show(item.Code)
			case whatsmeow.QRChannelSuccess.Event:
				// The library now asks for a new connection (ManualLoginReconnect).
				// Wait for that, or for the end of this one. Not confirmed by the trial.
				(&keeper{session: s}).await(ctx, Connecting, time.After(restartLimit))
				return nil
			case whatsmeow.QRChannelTimeout.Event:
				return ErrNotScanned
			default:
				// The library has fixed names for these. Its error is left out.
				return fmt.Errorf("WhatsApp did not make the link (%s)", item.Event)
			}
		}
	}
}

// Confirm connects a linked session, with the waits of Keep, until it is
// connected, is in a final state or ctx ends. It says whether it is connected.
func Confirm(ctx context.Context, session Session, log *logx.Log) bool {
	k := newKeeper(session, log)
	k.once = true
	k.keep(ctx)
	return session.State() == Connected
}
