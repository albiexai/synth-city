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

	"synth.local/whatsapp/internal/logx"
)

func TestScanShowsCodesUntilThePhoneAnswers(t *testing.T) {
	code := func(c string) whatsmeow.QRChannelItem {
		return whatsmeow.QRChannelItem{Event: whatsmeow.QRChannelEventCode, Code: c}
	}
	failed := whatsmeow.QRChannelItem{Event: whatsmeow.QRChannelEventError, Error: errors.New("zebra")}
	for name, c := range map[string]struct {
		items []whatsmeow.QRChannelItem
		want  string // in the error; empty for success
	}{
		"scanned":   {[]whatsmeow.QRChannelItem{code("one"), code("two"), whatsmeow.QRChannelSuccess}, ""},
		"too late":  {[]whatsmeow.QRChannelItem{code("one"), code("two"), whatsmeow.QRChannelTimeout}, ErrNotScanned.Error()},
		"no answer": {[]whatsmeow.QRChannelItem{code("one"), code("two")}, ErrNotScanned.Error()},
		"failed":    {[]whatsmeow.QRChannelItem{code("one"), code("two"), failed}, "did not make the link (error)"},
	} {
		t.Run(name, func(t *testing.T) {
			s := newSession()
			asked := false
			s.codes = func(context.Context) (<-chan whatsmeow.QRChannelItem, error) {
				asked = true
				items := make(chan whatsmeow.QRChannelItem, len(c.items))
				for _, item := range c.items {
					items <- item
				}
				close(items)
				return items, nil
			}
			// The library needs the request for codes before the dial.
			s.dial = func(context.Context) error {
				if !asked {
					t.Error("dialled before the codes were asked for")
				}
				return nil
			}
			var shown []string
			err := s.Scan(context.Background(), func(c string) { shown = append(shown, c) })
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
