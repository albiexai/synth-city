package tui

import (
	"strings"
	"testing"

	"synth.local/client/internal/factory"
)

func TestVersionDisplay(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	for _, tc := range []struct {
		name, build, controller, want string
		follow                        int64
		width                         int
	}{
		{"old", "4.6.1", "4.4.0", "Update the controller", 0, 80},
		{"new", "4.6.1", "4.7.0", "Update the TUI", 7, 42},
		{"supported", "4.6.1", "4.5.0", "4.5 or 4.6", 0, 80},
		{"unknown", "4.6.1", "Unknown", "Controller Unknown", 0, 80},
		{"dev", "dev", "4.1.0", "advisory only", 0, 80},
	} {
		t.Run(tc.name, func(t *testing.T) {
			m, _ := testModel(t, tc.follow)
			m.query.Team = 0
			m.width, m.height = tc.width, 9
			resource := board
			if tc.follow != 0 {
				resource = item
			}
			reply(m, resource, factory.Page{}, factory.Work{}, factory.ErrSchema, epoch)
			m.Update(factory.Versions{TUI: tc.build, Controller: tc.controller})
			warning := tc.name == "old" || tc.name == "new"
			frame := render(m.screen(epoch))
			if strings.Contains(frame, "incompatible Factory") == warning {
				t.Fatal(frame)
			}
			if !warning {
				m.key("?", epoch)
				frame = render(m.screen(epoch))
				if strings.Contains(frame, "too old") || strings.Contains(frame, "too new") {
					t.Fatal(frame)
				}
			}
			if !strings.Contains(strings.Join(strings.Fields(frame), " "), tc.want) {
				t.Fatal(frame)
			}
			assertGolden(t, "version_"+tc.name, frame)
			if warning {
				reply(m, resource, factory.Page{}, factory.Work{}, factory.ErrUnavailable, epoch)
				if !strings.Contains(m.screen(epoch).Status, factory.ErrUnavailable.Error()) {
					t.Fatal("version notice hid a connection error")
				}
			}
		})
	}
}
