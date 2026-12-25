// Command synth-whatsapp is the WhatsApp connector of Albiex Synth City. It is a
// separate program under GPL-3.0; see the LICENSE file of its folder.
package main

import (
	"fmt"
	"io"
	"log"
	"os"

	"synth.local/whatsapp/internal/config"
)

// version is set at build time.
var version = "dev"

const usage = "usage: synth-whatsapp setup|run|status|unlink|version"

func main() {
	// Without a home folder, config.Dir still takes the two variables.
	home, _ := os.UserHomeDir()
	os.Exit(run(os.Args[1:], os.Getenv, home, os.Stdout, os.Stderr))
}

// run does one command and returns the exit code.
func run(args []string, getenv func(string) string, home string, stdout, stderr io.Writer) int {
	// The standard log is outside logx, and net/http quotes received bytes in it.
	log.SetOutput(io.Discard)
	if len(args) == 1 {
		switch command := args[0]; command {
		case "version":
			fmt.Fprintln(stdout, version)
			return 0
		case "run":
			if err := prepareState(getenv, home); err != nil {
				fmt.Fprintln(stderr, "synth-whatsapp:", err)
				return 1
			}
			return unavailable(stderr, command)
		case "setup", "status", "unlink":
			return unavailable(stderr, command)
		}
	}
	fmt.Fprintln(stderr, usage)
	return 2
}

func prepareState(getenv func(string) string, home string) error {
	dir, err := config.Dir(getenv, home)
	if err != nil {
		return err
	}
	return config.Prepare(dir, os.Geteuid())
}

func unavailable(stderr io.Writer, command string) int {
	fmt.Fprintf(stderr, "synth-whatsapp: %s is not available yet\n", command)
	return 1
}
