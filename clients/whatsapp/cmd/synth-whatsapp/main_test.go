package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestCommands(t *testing.T) {
	state := filepath.Join(t.TempDir(), "state")
	env := func(key string) string {
		if key == "STATE_DIRECTORY" {
			return state
		}
		return ""
	}
	check := func(args []string, code int, stdoutHas, stderrHas string) {
		t.Helper()
		var stdout, stderr strings.Builder
		got := run(args, env, "", &stdout, &stderr)
		if got != code || !strings.Contains(stdout.String(), stdoutHas) || !strings.Contains(stderr.String(), stderrHas) {
			t.Errorf("run %q = %d, stdout %q, stderr %q; want %d, %q, %q",
				args, got, stdout.String(), stderr.String(), code, stdoutHas, stderrHas)
		}
	}

	check([]string{"version"}, 0, version, "")
	for _, command := range []string{"setup", "run", "status", "unlink"} {
		check([]string{command}, 1, "", command+" is not available yet")
	}
	for _, args := range [][]string{nil, {"other"}, {"run", "extra"}} {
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
