package setup

import (
	"context"
	"errors"
	"fmt"

	"synth.local/whatsapp/internal/config"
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
	token, err := terminal.token(ctx, "New connector token (hidden): ")
	if err != nil {
		return fmt.Errorf("%w; the old token stays", err)
	}
	if err := config.ReplaceToken(dir, token); err != nil {
		return err
	}
	terminal.say("The token is saved. Start the service.")
	return nil
}
