package main

import (
	"context"
	"io"
	"log"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"synth.local/whatsapp/internal/config"
	"synth.local/whatsapp/internal/setup"
)

// stopped is a context that has ended, so that run stops at once.
func stopped() context.Context {
	ctx, stop := context.WithCancel(context.Background())
	stop()
	return ctx
}

func stateIn(dir string) func(string) string {
	return func(key string) string {
		if key == "STATE_DIRECTORY" {
			return dir
		}
		return ""
	}
}

func TestCommands(t *testing.T) {
	state := filepath.Join(t.TempDir(), "state")
	env := stateIn(state)
	check := func(args []string, code int, stdoutHas, stderrHas string) {
		t.Helper()
		var stdout, stderr strings.Builder
		got := run(stopped(), args, env, "", setup.Terminal{}, &stdout, &stderr)
		if got != code || !strings.Contains(stdout.String(), stdoutHas) || !strings.Contains(stderr.String(), stderrHas) {
			t.Errorf("run %q = %d, stdout %q, stderr %q; want %d, %q, %q",
				args, got, stdout.String(), stderr.String(), code, stdoutHas, stderrHas)
		}
	}

	check([]string{"version"}, 0, version, "")
	check([]string{"run"}, 0, "", "run synth-whatsapp setup")
	check([]string{"setup"}, 1, "", "needs a terminal")
	check([]string{"token"}, 1, "", "needs a terminal")
	check([]string{"status"}, 1, "", "status is not available yet")
	check([]string{"unlink"}, 1, "", "no link is saved")
	check([]string{"unlink", "--local-only"}, 0, "phone can still show the linked device", "")
	for _, args := range [][]string{nil, {"other"}, {"run", "extra"}, {"unlink", "--other"}, {"status", "--local-only"}} {
		check(args, 2, "", "usage: synth-whatsapp")
	}

	// run refuses a state folder that other users can read.
	if err := os.MkdirAll(state, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(state, 0o755); err != nil {
		t.Fatal(err)
	}
	check([]string{"run"}, 1, "", "mode 0755")
}

func TestSecondRunIsRefused(t *testing.T) {
	state := filepath.Join(t.TempDir(), "state")
	if err := config.Prepare(state, os.Geteuid()); err != nil {
		t.Fatal(err)
	}
	start := func(args ...string) (int, string) {
		var stderr strings.Builder
		code := run(stopped(), args, stateIn(state), "", setup.Terminal{}, io.Discard, &stderr)
		return code, stderr.String()
	}

	release, err := config.Lock(state)
	if err != nil {
		t.Fatal(err)
	}
	for _, args := range [][]string{{"run"}, {"setup"}, {"token"}, {"unlink"}, {"unlink", "--local-only"}} {
		code, text := start(args...)
		if code != 1 || !strings.Contains(text, "another synth-whatsapp") || !strings.Contains(text, "stop the service") {
			t.Fatalf("%q under a held lock = %d, %q", args, code, text)
		}
	}
	release()
	// A run that ends gives the lock back.
	for range 2 {
		if code, text := start("run"); code != 0 {
			t.Fatalf("run = %d, %q", code, text)
		}
	}

	// A link in place of the lock file is refused.
	lock := filepath.Join(state, "lock")
	if err := os.Remove(lock); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(filepath.Join(t.TempDir(), "elsewhere"), lock); err != nil {
		t.Fatal(err)
	}
	if code, text := start("run"); code != 1 || !strings.Contains(text, "symbolic link") {
		t.Fatalf("run with a linked lock file = %d, %q", code, text)
	}
}

// net/http quotes received bytes in the standard log, which slog uses too.
func TestStandardLogIsDiscarded(t *testing.T) {
	var written strings.Builder
	before := log.Writer()
	t.Cleanup(func() { log.SetOutput(before) })
	log.SetOutput(&written)

	run(stopped(), []string{"version"}, func(string) string { return "" }, "", setup.Terminal{}, io.Discard, io.Discard)
	log.Printf("zebra-marker")
	slog.Error("zebra-marker")
	if written.Len() != 0 {
		t.Errorf("the standard log wrote %q", written.String())
	}
}
