package wa

import (
	"context"
	"errors"
	"fmt"

	"go.mau.fi/whatsmeow"

	"synth.local/whatsapp/internal/logx"
)

// ErrNotScanned says that no phone scanned a QR code in time.
var ErrNotScanned = errors.New("no phone scanned the QR code in time")

// Scan links an unlinked session: show gets each QR code of the library until a
// phone has scanned one and the library has saved the link. Call Confirm next.
func (s *session) Scan(ctx context.Context, show func(code string)) error {
	// The library needs this request before the dial.
	codes, err := s.codes(ctx)
	if err != nil {
		return ErrNotReached
	}
	if err := s.dial(ctx); err != nil {
		return ErrNotReached
	}
	for item := range codes {
		switch item.Event {
		case whatsmeow.QRChannelEventCode:
			show(item.Code)
		case whatsmeow.QRChannelSuccess.Event:
			return nil
		case whatsmeow.QRChannelTimeout.Event:
			return ErrNotScanned
		default:
			// The library has fixed names for these. Its error is left out.
			return fmt.Errorf("WhatsApp did not make the link (%s)", item.Event)
		}
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	return ErrNotScanned
}

// Confirm connects a linked session, with the waits of Keep, until it is
// connected, is in a final state or ctx ends. It says whether it is connected.
func Confirm(ctx context.Context, session Session, log *logx.Log) bool {
	k := newKeeper(session, log)
	k.once = true
	k.keep(ctx)
	return session.State() == Connected
}
