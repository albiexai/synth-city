package setup

import (
	"bufio"
	"context"
	"errors"
	"fmt"
	"os"
	"strings"

	"golang.org/x/term"
)

// Terminal is the administrator's terminal.
type Terminal struct{ In, Out *os.File }

// check refuses input or output that is not a terminal: the token would be
// echoed, or the QR code, which links a device, would go into a file.
func (t Terminal) check() error {
	if !term.IsTerminal(int(t.In.Fd())) || !term.IsTerminal(int(t.Out.Fd())) {
		return errors.New("setup needs a terminal for its input and output")
	}
	return nil
}

func (t Terminal) say(text string) { fmt.Fprintln(t.Out, text) }

// line asks a question and reads one line.
func (t Terminal) line(ctx context.Context, question string) (string, error) {
	return t.ask(ctx, question, func() (string, error) {
		// A terminal gives one line for each read, so no typed text is lost.
		text, err := bufio.NewReader(t.In).ReadString('\n')
		return strings.TrimRight(text, "\r\n"), err
	})
}

// secret is line with the typed text hidden.
func (t Terminal) secret(ctx context.Context, question string) (string, error) {
	fd := int(t.In.Fd()) // here: the read can outlive the file
	text, err := t.ask(ctx, question, func() (string, error) {
		typed, err := term.ReadPassword(fd)
		return string(typed), err
	})
	t.say("") // the hidden Enter
	return text, err
}

// ask writes the question and runs read. When ctx ends first, for a signal, it
// gives the terminal its old settings back.
func (t Terminal) ask(ctx context.Context, question string, read func() (string, error)) (string, error) {
	before, err := term.GetState(int(t.In.Fd()))
	if err != nil {
		return "", err
	}
	fmt.Fprint(t.Out, question)
	type result struct {
		text string
		err  error
	}
	done := make(chan result, 1)
	go func() {
		text, err := read()
		done <- result{text, err}
	}()
	select {
	case r := <-done:
		return r.text, r.err
	case <-ctx.Done():
		_ = term.Restore(int(t.In.Fd()), before)
		return "", ctx.Err()
	}
}
