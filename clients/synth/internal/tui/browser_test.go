package tui

import (
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	"synth.local/client/internal/factory"
)

func TestBrowserOpensSelectedInspectedAndPinnedIssue(t *testing.T) {
	if runtime.GOOS != "linux" && runtime.GOOS != "darwin" {
		t.Skip("uses a POSIX desktop opener fixture")
	}
	dir := t.TempDir()
	name := "xdg-open"
	if runtime.GOOS == "darwin" {
		name = "open"
	}
	log := filepath.Join(dir, "urls")
	t.Setenv("URL_LOG", log)
	t.Setenv("PATH", dir)
	if err := os.WriteFile(filepath.Join(dir, name), []byte("#!/bin/sh\n[ \"$#\" = 1 ] || exit 1\nprintf '%s\\n' \"$1\" >>\"$URL_LOG\"\n"), 0700); err != nil {
		t.Fatal(err)
	}
	m, _ := testModel(t, 0)
	a := factory.Work{ID: 91, IssueNumber: 7, GitHubOwner: "first", GitHubRepo: "notes"}
	b := factory.Work{ID: 92, IssueNumber: 12, GitHubOwner: "second", GitHubRepo: "review"}
	sendPage(m, epoch, a, b)
	const first = "https://github.com/first/notes/issues/7\n"
	const second = "https://github.com/second/review/issues/12\n"
	open := func() {
		t.Helper()
		cmd := m.key("o", epoch)
		if cmd == nil {
			t.Fatal("no browser action")
		}
		if msg := cmd(); msg != nil {
			t.Fatal(msg)
		}
	}
	open()
	m.key("enter", epoch)
	m.selected.work = b
	open()
	m.key("i", epoch)
	m.inspect.work = b
	open()
	m.key("c", epoch)
	open()
	m.key("esc", epoch)
	open()
	got, err := os.ReadFile(log)
	if err != nil || string(got) != strings.Repeat(first, 4)+second {
		t.Fatalf("urls: %q, err: %v", got, err)
	}
}

func TestBrowserUnavailableAndInvalidReference(t *testing.T) {
	t.Setenv("PATH", t.TempDir())
	m, _ := testModel(t, 0)
	m.width, m.height = 96, 12
	work := factory.Work{ID: 91, IssueNumber: 7, GitHubOwner: "owner", GitHubRepo: "notes"}
	sendPage(m, epoch, work)
	for _, reader := range []bool{false, true} {
		if reader {
			m.key("i", epoch)
		}
		msg := m.key("o", epoch)()
		m.Update(msg)
		if !strings.Contains(m.View(), "Browser unavailable: https://github.com/owner/notes/issues/7") {
			t.Fatal(m.View())
		}
	}
	m.key("esc", epoch)
	for _, repo := range []string{"", "../foreign"} {
		m.selected.work.GitHubRepo = repo
		if m.key("o", epoch) != nil || !strings.Contains(m.note, "No GitHub issue reference") {
			t.Fatalf("opened invalid repo %q", repo)
		}
	}
}
