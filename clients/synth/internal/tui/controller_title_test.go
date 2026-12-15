package tui

import (
	"context"
	"os"
	"strings"
	"testing"
	"time"

	tea "github.com/charmbracelet/bubbletea"

	"synth.local/client/internal/factory"
)

func TestControllerIdentityInHeader(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	local, err := os.Hostname()
	if err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct{ server, override, want string }{
		{"https://controller.example:8011", "", "controller.example"},
		{"http://127.0.0.1:8000", "", local},
		{"http://localhost:8000", "", local},
		{"http://[::1]:8000", "", local},
		{"http://127.0.0.1:51749", "pi\x1b[31m-remote", "pi-remote"},
	} {
		c, err := factory.New(tc.server)
		if err != nil {
			t.Fatal(err)
		}
		m := New(context.Background(), c, factory.Query{}, 0, time.Second, tc.override, "dev")
		m, _ = m.Update(tea.WindowSizeMsg{Width: 140, Height: 20})
		line, _, _ := strings.Cut(m.View(), "\n")
		if !strings.HasPrefix(line, "SYNTH CITY · "+tc.want+" ") || !strings.Contains(line, "Connecting") {
			t.Errorf("%s: %q", tc.server, line)
		}
	}
}
