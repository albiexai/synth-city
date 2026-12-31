// The reconnect settings of the product (clients/whatsapp/internal/wa): the library does not
// reconnect by itself and keeps no store of sent messages. The program reconnects with the
// product's waits, so the trial shows what the product will see.
package main

import (
	"context"
	"math/rand/v2"
	"net/http"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/types/events"
)

var waits = [...]time.Duration{time.Second, 2 * time.Second, 5 * time.Second, 15 * time.Second,
	30 * time.Second, time.Minute, 5 * time.Minute}

const (
	dialLimit   = 30 * time.Second
	signInLimit = time.Minute     // an attempt that did not sign in is closed
	stableAfter = time.Minute     // a connection that lasted this long starts the waits again
	silence     = 3 * time.Minute // without a keepalive for this long, the connection is lost
)

func productSettings(client *whatsmeow.Client) {
	client.EnableAutoReconnect = false
	client.DisableLoginAutoReconnect = true
	client.UseRetryMessageStore = false
	limited := &http.Client{Transport: http.DefaultTransport.(*http.Transport).Clone(), Timeout: dialLimit}
	client.SetWebsocketHTTPClient(limited)
	client.SetPreLoginHTTPClient(limited)
}

// link follows the events that say something about the connection.
func (p *phone) link(evt any) {
	switch e := evt.(type) {
	case *events.Connected:
		p.upSince.Store(p.now().UnixNano())
	case *events.Disconnected, *events.ConnectFailure:
		p.again(false)
	case *events.ManualLoginReconnect: // no wait only for the first one after a new link
		p.again(p.linking.Swap(false))
	case *events.KeepAliveTimeout:
		if p.now().Sub(e.LastSuccess) > silence {
			p.hangUp()
			p.again(false)
		}
	case *events.LoggedOut, *events.TemporaryBan, *events.StreamReplaced, *events.ClientOutdated:
		p.final.Store(true) // no attempt can help
	}
}

// again asks for a new attempt. One request can wait.
func (p *phone) again(atOnce bool) {
	select {
	case p.lost <- atOnce:
	default:
	}
}

// reconnect dials again after each loss, until ctx ends or no attempt can help.
func (p *phone) reconnect(ctx context.Context) {
	tries, attempt := 0, 0
	var expired <-chan time.Time // the sign-in limit of the last attempt
	for {
		var atOnce bool
		select {
		case <-ctx.Done():
			return
		case <-expired:
			if expired = nil; p.upSince.Load() == 0 {
				p.hangUp()
				p.again(false)
			}
			continue
		case atOnce = <-p.lost:
		}
		if up := p.upSince.Swap(0); up != 0 && p.now().Sub(time.Unix(0, up)) >= stableAfter {
			tries = 0
		}
		if !atOnce {
			wait := waits[min(tries, len(waits)-1)]
			tries++
			select {
			case <-ctx.Done():
				return
			case <-p.after(wait + rand.N(wait/5)):
			}
		}
		if p.final.Load() {
			return
		}
		attempt++
		p.hangUp()
		select {
		case <-p.lost: // a second signal of the connection that is now closed
		default:
		}
		p.spike.note("reconnect", "", "")
		expired = p.expire(signInLimit) // before the dial, which counts
		if err := p.dial(); err != nil {
			p.again(false)
		}
	}
}
