package tui

import (
	"os"
	"testing"
)

// Lip Gloss v2 always emits ANSI, so the many tests that assert plain text run
// with NO_COLOR set. Tests that check colour unset it themselves.
func TestMain(m *testing.M) {
	if _, set := os.LookupEnv("NO_COLOR"); !set {
		os.Setenv("NO_COLOR", "1")
	}
	os.Exit(m.Run())
}
