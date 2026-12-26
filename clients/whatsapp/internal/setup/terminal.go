package setup

import (
	"bufio"
	"context"
	"errors"
	"fmt"
	"os"
	"strings"

	"golang.org/x/sys/unix"
	"golang.org/x/term"

	"synth.local/whatsapp/internal/factory"
)

// Terminal is the administrator's terminal.
type Terminal struct{ In, Out *os.File }

// check refuses input or output that is not a terminal: the token would be
// echoed, or the QR code, which links a device, would go into a file.
func (t Terminal) check() error {
	if !term.IsTerminal(int(t.In.Fd())) || !term.IsTerminal(int(t.Out.Fd())) {
		return errors.New("this command needs a terminal for its input and output")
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

// token asks for a connector token with the hidden prompt, for setup and for
// the token command. It refuses an empty token and pasted text with a line
// break, and leaves none of that text for the shell.
func (t Terminal) token(ctx context.Context, question string) (string, error) {
	typed, err := t.secret(ctx, question)
	if err != nil {
		return "", err
	}
	more, err := t.discard()
	if err != nil {
		return "", err
	}
	token := strings.TrimSpace(typed)
	if more || !factory.ValidToken(token) {
		return "", errors.New("the token is empty or has a character that a token cannot have")
	}
	return token, nil
}

// discard drops the typed text that follows the line that was read, and says
// that there was some: the shell would read it, and show it.
func (t Terminal) discard() (bool, error) {
	fd := int(t.In.Fd())
	before, err := term.MakeRaw(fd) // so that a line without its end counts too
	if err != nil {
		return false, err
	}
	defer func() { _ = term.Restore(fd, before) }()
	// The read of a stopped prompt still runs, and can take the text first. So
	// the read here must not wait for more.
	if err := unix.SetNonblock(fd, true); err != nil {
		return false, err
	}
	defer func() { _ = unix.SetNonblock(fd, false) }()
	ready, part := []unix.PollFd{{Fd: int32(fd), Events: unix.POLLIN}}, make([]byte, 4096)
	for more := false; ; {
		// A moment, for the next part of a paste.
		count, err := unix.Poll(ready, 100)
		if err == nil && count > 0 {
			count, err = unix.Read(fd, part)
		}
		if errors.Is(err, unix.EINTR) || errors.Is(err, unix.EAGAIN) { // a new window size, or no text
			continue
		}
		if err != nil || count == 0 {
			return more, err
		}
		more = true
	}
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
		// Typed text without its Enter is unread, and the shell would show it.
		_, _ = t.discard()
		_ = term.Restore(int(t.In.Fd()), before)
		return "", ctx.Err()
	}
}
