// Command synth-whatsapp is the WhatsApp connector of Albiex Synth City. It is a
// separate program under GPL-3.0; see the LICENSE file of its folder.
package main

import (
	"context"
	"fmt"
	"io"
	"log"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"

	"synth.local/whatsapp/internal/config"
	"synth.local/whatsapp/internal/logx"
	"synth.local/whatsapp/internal/wa"
)

// version is set at build time.
var version = "dev"

const usage = "usage: synth-whatsapp setup|run|status|unlink|version"

func main() {
	// Without a home folder, config.Dir still takes the two variables.
	home, _ := os.UserHomeDir()
	os.Exit(run(context.Background(), os.Args[1:], os.Getenv, home, os.Stdout, os.Stderr))
}

// run does one command and returns the exit code.
func run(ctx context.Context, args []string, getenv func(string) string, home string, stdout, stderr io.Writer) int {
	// The standard log is outside logx, and net/http quotes received bytes in it.
	log.SetOutput(io.Discard)
	if len(args) == 1 {
		switch command := args[0]; command {
		case "version":
			fmt.Fprintln(stdout, version)
			return 0
		case "run":
			if err := keep(ctx, getenv, home, stderr); err != nil {
				fmt.Fprintln(stderr, "synth-whatsapp:", err)
				return 1
			}
			return 0
		case "setup", "status", "unlink":
			return unavailable(stderr, command)
		}
	}
	fmt.Fprintln(stderr, usage)
	return 2
}

// keep is the run command: it holds the WhatsApp session connected until ctx
// ends or a signal asks it to stop.
func keep(ctx context.Context, getenv func(string) string, home string, stderr io.Writer) error {
	dir, err := config.Dir(getenv, home)
	if err != nil {
		return err
	}
	if err := config.Prepare(dir, os.Geteuid()); err != nil {
		return err
	}
	release, err := config.Lock(dir)
	if err != nil {
		return err
	}
	defer release()
	ctx, stop := signal.NotifyContext(ctx, os.Interrupt, syscall.SIGTERM)
	defer stop()

	events := logx.New(stderr)
	// Opening reads a local file only, so a signal does not cut it short.
	session, err := wa.Open(context.Background(), filepath.Join(dir, "session.db"), events)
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
