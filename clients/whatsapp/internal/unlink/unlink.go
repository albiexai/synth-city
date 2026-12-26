// Package unlink removes the link to WhatsApp and the connector's files.
package unlink

import (
	"context"
	"errors"
	"fmt"
	"io"
	"time"

	"synth.local/whatsapp/internal/config"
	"synth.local/whatsapp/internal/logx"
	"synth.local/whatsapp/internal/wa"
)

// reachLimit ends the wait for WhatsApp. Tests shorten it.
var reachLimit = time.Minute

// What the administrator can do after a failure.
const (
	retry = "Try again, or run synth-whatsapp unlink --local-only"
	look  = `Check "Linked devices" on the phone. When the device is not in the list, run synth-whatsapp unlink --local-only`
)

// Options are what unlink needs.
type Options struct {
	Dir       string // a checked state folder; the caller holds its lock
	LocalOnly bool   // delete the files and do not ask WhatsApp
	Out       io.Writer
	Open      func() (wa.Session, error)
	Log       *logx.Log
}

// Run deletes the files after a logout that WhatsApp confirmed in this run, or
// with LocalOnly. Every other result keeps them and is an error.
func Run(ctx context.Context, o Options) error {
	done := `The files are deleted. WhatsApp was not asked, so the phone can still show the linked device. If it is under "Linked devices", remove it there.`
	if !o.LocalOnly {
		if err := logout(ctx, o); err != nil {
			return err
		}
		done = "WhatsApp removed this device. The files are deleted."
	}
	if err := config.Remove(o.Dir); err != nil {
		return err
	}
	fmt.Fprintln(o.Out, done)
	return nil
}

// logout removes the link at WhatsApp. It closes the session before it returns.
func logout(ctx context.Context, o Options) error {
	session, err := o.Open()
	if err != nil {
		return fmt.Errorf("%w; the files are kept. To delete them without WhatsApp, run synth-whatsapp unlink --local-only", err)
	}
	defer func() { _ = session.Close() }()
	if !session.Linked() {
		return errors.New("no link is saved, so WhatsApp was not asked; the files are kept. " + look)
	}
	// The logout needs the connection, so one limit covers both.
	wait, stop := context.WithTimeout(ctx, reachLimit)
	defer stop()
	if !wa.Confirm(wait, session, o.Log) {
		err = notConnected(session.State())
	} else if session.Logout(wait) != nil {
		// The error of the library is left out.
		err = errors.New("the logout did not succeed; the files are kept. " + retry)
	}
	if err != nil && ctx.Err() != nil {
		return errors.New("unlink was stopped; the files are kept")
	}
	return err
}

// notConnected says why there was no connection to log out from.
func notConnected(state wa.State) error {
	switch {
	case state == wa.LoggedOut:
		// Nobody has seen what WhatsApp answers for a link that the phone removed.
		return errors.New("WhatsApp refused this link, perhaps because the phone already removed it; the files are kept. " + look)
	case state.Final():
		return fmt.Errorf("WhatsApp refused the connection (%s); the files are kept. %s", state, look)
	}
	return errors.New("WhatsApp is not reached; the files are kept. " + retry)
}
