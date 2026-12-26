// Package setup links the connector to a factory and to a WhatsApp account.
package setup

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"time"

	"github.com/mdp/qrterminal/v3"

	"synth.local/whatsapp/internal/config"
	"synth.local/whatsapp/internal/factory"
	"synth.local/whatsapp/internal/logx"
	"synth.local/whatsapp/internal/wa"
)

// confirmLimit ends the wait for the link after the phone has scanned the code.
const confirmLimit = 2 * time.Minute

// deleteLimit ends the wait for the library to delete a refused link. Tests
// shorten it.
var deleteLimit = 10 * time.Second

const ownNumberWarning = `
Warning: Synth City is set to use your own number.
- The session file on this computer gives access to your whole WhatsApp account.
- The administrator of this computer can read it. Continue only if that is you.
- WhatsApp can ban a number at any time. The ban then hits your own number.
- Link your number to one factory only, and to no other bot in the same chat.
`

// Options are what setup needs.
type Options struct {
	Dir      string // a checked state folder; the caller holds its lock
	Version  string
	Terminal Terminal
	Open     func(context.Context) (wa.Session, error)
	Log      *logx.Log
}

// Run asks for the factory address and the token, and links WhatsApp by QR code.
// It closes the session before it returns.
func Run(ctx context.Context, o Options) error {
	term := o.Terminal
	if err := term.check(); err != nil {
		return err
	}
	session, err := o.Open(ctx)
	if err != nil {
		return err
	}
	defer func() { _ = session.Close() }()
	if session.Linked() {
		return errors.New("WhatsApp is already linked; setup changes nothing. To enter a new connector token, run synth-whatsapp token")
	}

	address, err := term.line(ctx, "Address of Synth City (for example http://127.0.0.1:8000): ")
	if err != nil {
		return err
	}
	address = strings.TrimSpace(address)
	connector, err := factory.New(address, o.Version)
	if err != nil {
		return err
	}
	token, err := term.secret(ctx, "Connector token (hidden): ")
	if err != nil {
		return err
	}
	token = strings.TrimSpace(token)
	answer, err := connector.CheckSetup(ctx, token)
	if err != nil {
		return err
	}
	if answer.OwnNumber {
		term.say(ownNumberWarning)
		reply, err := term.line(ctx, "Type yes to continue: ")
		if err != nil {
			return err
		}
		if strings.TrimSpace(reply) != "yes" {
			return errors.New("setup stopped: you did not type yes")
		}
	} else {
		term.say("Synth City is set to use a separate number. Use the phone of that number.")
	}
	// Saved first, so that a linked connector always has them.
	if err := config.Save(o.Dir, config.Settings{Factory: address, OwnNumber: answer.OwnNumber}, token); err != nil {
		return err
	}

	term.say("In WhatsApp on the phone, open Linked devices, then Link a device. Scan this code:")
	show := func(code string) { qrterminal.GenerateHalfBlock(code, qrterminal.L, term.Out) }
	if err := session.Scan(ctx, show); err != nil {
		// A stop or a lost connection can arrive together with the scan. The
		// error is not wrapped: "setup was stopped" would hide this.
		if session.Linked() {
			return errors.New("the phone may be linked; run setup again to see")
		}
		return err
	}
	term.say("The phone scanned the code. Waiting for WhatsApp.")
	wait, stop := context.WithTimeout(ctx, confirmLimit)
	defer stop()
	if !wa.Confirm(wait, session, o.Log) {
		if session.State() == wa.LoggedOut {
			return refused(session)
		}
		return fmt.Errorf("the link is saved, but WhatsApp did not confirm it (%s); start the service and read its log", session.State())
	}
	term.say("WhatsApp is linked. Start the service.")
	return nil
}

// refused waits until the link is gone. The library reports a refusal first and
// deletes the link after it, with the context of the connection: to return at
// once would cancel that context and keep a dead link. That WhatsApp answers in
// this way is not confirmed by the trial.
func refused(session wa.Session) error {
	for end := time.After(deleteLimit); session.Linked(); time.Sleep(10 * time.Millisecond) {
		select {
		case <-end:
			return errors.New("WhatsApp refused the link, but it is still saved; delete session.db in the state folder, then run setup again")
		default:
		}
	}
	return errors.New("WhatsApp refused the link; run setup again")
}
