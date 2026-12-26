// Command synth-whatsapp is the WhatsApp connector of Albiex Synth City. It is a
// separate program under GPL-3.0; see the LICENSE file of its folder.
package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"

	"synth.local/whatsapp/internal/config"
	"synth.local/whatsapp/internal/logx"
	"synth.local/whatsapp/internal/setup"
	"synth.local/whatsapp/internal/unlink"
	"synth.local/whatsapp/internal/wa"
)

// version is set at build time.
var version = "dev"

const usage = "usage: synth-whatsapp setup|run|token|status|unlink [--local-only]|version"

func main() {
	// Without a home folder, config.Dir still takes the two variables.
	home, _ := os.UserHomeDir()
	terminal := setup.Terminal{In: os.Stdin, Out: os.Stdout}
	os.Exit(run(context.Background(), os.Args[1:], os.Getenv, home, terminal, os.Stdout, os.Stderr))
}

// run does one command and returns the exit code.
func run(ctx context.Context, args []string, getenv func(string) string, home string, terminal setup.Terminal, stdout, stderr io.Writer) int {
	// The standard log is outside logx, and net/http quotes received bytes in it.
	log.SetOutput(io.Discard)
	localOnly := len(args) == 2 && args[0] == "unlink" && args[1] == "--local-only"
	if len(args) == 1 || localOnly {
		switch command := args[0]; command {
		case "version":
			fmt.Fprintln(stdout, version)
			return 0
		case "run":
			return exit(stderr, keep(ctx, getenv, home, stderr))
		case "setup":
			return exit(stderr, link(ctx, getenv, home, terminal, stderr))
		case "token":
			return exit(stderr, newToken(ctx, getenv, home, terminal))
		case "unlink":
			return exit(stderr, drop(ctx, getenv, home, localOnly, stdout, stderr))
		case "status":
			return unavailable(stderr, command)
		}
	}
	fmt.Fprintln(stderr, usage)
	return 2
}

func exit(stderr io.Writer, err error) int {
	if err != nil {
		fmt.Fprintln(stderr, "synth-whatsapp:", err)
		return 1
	}
	return 0
}

// locked makes the state folder ready and takes its lock, which every command
// that uses the account holds.
func locked(getenv func(string) string, home string) (dir string, release func(), err error) {
	if dir, err = config.Dir(getenv, home); err != nil {
		return "", nil, err
	}
	if err := config.Prepare(dir, os.Geteuid()); err != nil {
		return "", nil, err
	}
	release, err = config.Lock(dir)
	return dir, release, err
}

// link is the setup command.
func link(ctx context.Context, getenv func(string) string, home string, terminal setup.Terminal, stderr io.Writer) error {
	dir, release, err := locked(getenv, home)
	if err != nil {
		return err
	}
	defer release() // after setup.Run has saved the link and closed the session
	ctx, stop := signal.NotifyContext(ctx, os.Interrupt, syscall.SIGTERM)
	defer stop()
	events := logx.New(stderr)
	err = setup.Run(ctx, setup.Options{Dir: dir, Version: version, Terminal: terminal, Log: events,
		Open: func(context.Context) (wa.Session, error) { return openSession(dir, events) }})
	if errors.Is(err, context.Canceled) {
		return errors.New("setup was stopped")
	}
	return err
}

// newToken is the token command. It takes the lock, so it cannot change the
// token under a running service.
func newToken(ctx context.Context, getenv func(string) string, home string, terminal setup.Terminal) error {
	dir, release, err := locked(getenv, home)
	if err != nil {
		return err
	}
	defer release()
	ctx, stop := signal.NotifyContext(ctx, os.Interrupt, syscall.SIGTERM)
	defer stop()
	err = setup.ReplaceToken(ctx, dir, terminal)
	if errors.Is(err, context.Canceled) {
		return errors.New("stopped; the old token stays")
	}
	return err
}

// drop is the unlink command.
func drop(ctx context.Context, getenv func(string) string, home string, localOnly bool, stdout, stderr io.Writer) error {
	dir, release, err := locked(getenv, home)
	if err != nil {
		return err
	}
	defer release()
	ctx, stop := signal.NotifyContext(ctx, os.Interrupt, syscall.SIGTERM)
	defer stop()
	events := logx.New(stderr)
	return unlink.Run(ctx, unlink.Options{Dir: dir, LocalOnly: localOnly, Out: stdout, Log: events,
		Open: func() (wa.Session, error) { return openSession(dir, events) }})
}

// openSession reads a local file only, so a signal does not cut it short.
func openSession(dir string, events *logx.Log) (wa.Session, error) {
	return wa.Open(context.Background(), filepath.Join(dir, "session.db"), events)
}

// keep is the run command: it holds the WhatsApp session connected until ctx
// ends or a signal asks it to stop.
func keep(ctx context.Context, getenv func(string) string, home string, stderr io.Writer) error {
	dir, release, err := locked(getenv, home)
	if err != nil {
		return err
	}
	defer release()
	ctx, stop := signal.NotifyContext(ctx, os.Interrupt, syscall.SIGTERM)
	defer stop()

	events := logx.New(stderr)
	session, err := openSession(dir, events)
	if err != nil {
		return err
	}
	defer func() { _ = session.Close() }()
	events.Write(logx.Started)
	defer events.Write(logx.Stopped)
	if !session.Linked() {
		events.Write(logx.NotLinked)
		fmt.Fprintln(stderr, "synth-whatsapp: WhatsApp is not linked. Stop the service, run synth-whatsapp setup, then start the service.")
	}
	wa.Keep(ctx, session, events)
	return nil
}

func unavailable(stderr io.Writer, command string) int {
	fmt.Fprintf(stderr, "synth-whatsapp: %s is not available yet\n", command)
	return 1
}
