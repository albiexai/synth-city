package setup

import (
	"context"
	"errors"
	"strings"

	"synth.local/whatsapp/internal/config"
	"synth.local/whatsapp/internal/factory"
)

// ReplaceToken asks for a new connector token and saves it. It changes nothing
// else: it does not open the WhatsApp session, and it does not call the
// factory. The caller holds the lock of dir, which is a checked state folder.
func ReplaceToken(ctx context.Context, dir string, terminal Terminal) error {
	if err := terminal.check(); err != nil {
		return err
	}
	if !config.Saved(dir) {
		return errors.New("there is no saved configuration; run synth-whatsapp setup")
	}
	token, err := terminal.secret(ctx, "New connector token (hidden): ")
	if err != nil {
		return err
	}
	more, err := terminal.discard()
	if err != nil {
		return err
	}
	// Spaces only: a line break is refused, and not cut off.
	token = strings.Trim(token, " \t")
	if more || !factory.ValidToken(token) {
		return errors.New("the token is empty or has a character that a token cannot have; the old token stays")
	}
	if err := config.ReplaceToken(dir, token); err != nil {
		return err
	}
	terminal.say("The token is saved. Start the service.")
	return nil
}
