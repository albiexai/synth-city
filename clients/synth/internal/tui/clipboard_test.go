package tui

import (
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	"synth.local/client/internal/factory"
)

func TestCopyIssueURL(t *testing.T) {
	if runtime.GOOS != "linux" {
		t.Skip("exercises Linux clipboard helper discovery")
	}
	dir := t.TempDir()
	t.Setenv("PATH", dir)
	t.Setenv("WAYLAND_DISPLAY", "wayland-test")
	t.Setenv("DISPLAY", ":test")
	clip := filepath.Join(dir, "clipboard")
	t.Setenv("TEST_CLIP", clip)
	helper := func(name, script string) {
		t.Helper()
		if err := os.WriteFile(filepath.Join(dir, name), []byte("#!/bin/sh\n"+script), 0700); err != nil {
			t.Fatal(err)
		}
	}
	helper("wl-copy", `[ "$*" = "--type text/plain" ] && exec /bin/cat > "$TEST_CLIP"`)
	const url = "https://github.com/team/repo/issues/12"
	m, _ := testModel(t, 0)
	m.width, m.height = 100, 18
	work := factory.Work{ID: 91, IssueNumber: 12, GitHubOwner: "team", GitHubRepo: "repo"}
	sendPage(m, epoch, work)
	copyAndCheck := func() {
		t.Helper()
		m.Update(m.key("y", epoch)())
		data, err := os.ReadFile(clip)
		if err != nil || string(data) != url || !strings.Contains(m.View(), "Copied issue URL: "+url) {
			t.Fatalf("clipboard %q, err %v, view: %s", data, err, m.View())
		}
		if err := os.Remove(clip); err != nil {
			t.Fatal(err)
		}
	}
	copyAndCheck()
	m.key("enter", epoch)
	m.selected.work = factory.Work{}
	copyAndCheck()
	m.key("i", epoch)
	m.inspect.work = factory.Work{}
	copyAndCheck()
	m.key("c", epoch)
	helper("wl-copy", "exit 1")
	helper("xsel", `[ "$*" = "--clipboard --input" ] && exec /bin/cat > "$TEST_CLIP"`)
	copyAndCheck()
	t.Setenv("DISPLAY", "")
	m.Update(m.key("y", epoch)())
	if !strings.Contains(m.View(), "Clipboard unavailable: "+url) {
		t.Fatal(m.View())
	}
	m.key("esc", epoch)
	if m.key("y", epoch) != nil || !strings.Contains(m.note, "No GitHub issue reference") {
		t.Fatal("copied a missing reference")
	}
}
