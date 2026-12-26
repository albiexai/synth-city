package setup

import (
	"context"
	"errors"
	"io"
	"maps"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"golang.org/x/sys/unix"
	"golang.org/x/term"

	"synth.local/whatsapp/internal/config"
)

// linked is a state folder after a setup, with a link and its other files.
func linked(t *testing.T) string {
	t.Helper()
	dir := t.TempDir()
	settings := config.Settings{Factory: "http://127.0.0.1:8000", OwnNumber: true}
	if err := config.Save(dir, settings, "fake-old-token"); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"session.db", "connector.db", "lock"} {
		if err := os.WriteFile(filepath.Join(dir, name), []byte("fake "+name), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	return dir
}

// files are the names, modes and contents of a folder.
func files(t *testing.T, dir string) map[string]string {
	t.Helper()
	entries, err := os.ReadDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	found := map[string]string{}
	for _, entry := range entries {
		data, err := os.ReadFile(filepath.Join(dir, entry.Name()))
		info, statErr := entry.Info()
		if err := errors.Join(err, statErr); err != nil {
			t.Fatal(err)
		}
		found[entry.Name()] = info.Mode().String() + " " + string(data)
	}
	return found
}

// replacing is one token command on a screen.
func replacing(t *testing.T, dir string) *run {
	t.Helper()
	ctx, stop := context.WithCancel(context.Background())
	t.Cleanup(stop)
	r := &run{screen: newScreen(t), dir: dir, stop: stop, ended: make(chan error, 1)}
	go func() { r.ended <- ReplaceToken(ctx, dir, Terminal{In: r.slave, Out: r.slave}) }()
	return r
}

// typed waits for the hidden prompt and types the text, in one piece.
func (r *run) typed(text string) {
	r.t.Helper()
	r.until("hidden prompt", func() bool { return strings.Contains(r.text(), "token (hidden)") && !r.echoes() })
	if _, err := r.master.WriteString(text); err != nil {
		r.t.Fatal(err)
	}
}

// unread counts the typed bytes that the shell would read next.
func (r *run) unread() int {
	r.t.Helper()
	fd := int(r.slave.Fd())
	before, err := term.MakeRaw(fd)
	if err != nil {
		r.t.Fatal(err)
	}
	defer func() { _ = term.Restore(fd, before) }()
	count, err := unix.IoctlGetInt(fd, unix.TIOCINQ)
	if err != nil {
		r.t.Fatal(err)
	}
	return count
}

func TestTokenIsReplacedAndReadHidden(t *testing.T) {
	dir := linked(t)
	name := filepath.Join(dir, "token")
	if err := os.Chmod(name, 0o400); err != nil {
		t.Fatal(err)
	}
	want := files(t, dir)
	want["token"] = "-r-------- " + fakeToken
	old, err := os.Open(name)
	if err != nil {
		t.Fatal(err)
	}
	defer old.Close()

	r := replacing(t, dir)
	r.typed(" " + fakeToken + " \n")
	if err := r.end(); err != nil {
		t.Fatal(err)
	}
	r.until("the last line", func() bool { return strings.Contains(r.text(), "The token is saved") })
	if strings.Contains(r.text(), fakeToken) {
		t.Error("the screen shows the token")
	}
	if got := files(t, dir); !maps.Equal(got, want) {
		t.Errorf("files %q, want %q", got, want)
	}
	// The old file is replaced, and never written over.
	if data, err := io.ReadAll(old); err != nil || string(data) != "fake-old-token" {
		t.Errorf("the old file has %q, %v", data, err)
	}
}

func TestRefusedTokenKeepsTheOldOne(t *testing.T) {
	for _, text := range []string{"\n", "   \n", "fake token\n", "fake\x01token\n", "f\u00e4ke\n", "fake\nrest\n", "fake\nrest"} {
		dir := linked(t)
		want := files(t, dir)
		r := replacing(t, dir)
		r.typed(text)
		if err := r.end(); err == nil || !strings.Contains(err.Error(), "the old token stays") {
			t.Errorf("%q: error %v", text, err)
		}
		if got := files(t, dir); !maps.Equal(got, want) {
			t.Errorf("%q: files %q", text, got)
		}
		if count := r.unread(); count != 0 {
			t.Errorf("%q: %d bytes are left for the shell", text, count)
		}
	}
}

func TestTokenNeedsASavedConfiguration(t *testing.T) {
	for _, text := range []string{"", "{", "{}"} {
		dir := t.TempDir()
		if text != "" {
			if err := os.WriteFile(filepath.Join(dir, "config.json"), []byte(text), 0o600); err != nil {
				t.Fatal(err)
			}
		}
		want := files(t, dir)
		r := replacing(t, dir)
		if err := r.end(); err == nil || !strings.Contains(err.Error(), "run synth-whatsapp setup") || r.text() != "" {
			t.Errorf("%q: error %v, screen %q", text, err, r.text())
		}
		if got := files(t, dir); !maps.Equal(got, want) {
			t.Errorf("%q: files %q", text, got)
		}
	}
}

func TestStoppedTokenCommandKeepsTheOldOne(t *testing.T) {
	// Many times: the stopped read and the clean-up run beside each other.
	for range 30 {
		dir := linked(t)
		want := files(t, dir)
		r := replacing(t, dir)
		r.typed("fake-new")               // without its Enter
		time.Sleep(50 * time.Millisecond) // for the text to arrive
		r.stop()
		if err := r.end(); !errors.Is(err, context.Canceled) || !r.echoes() {
			t.Errorf("error %v, echo %v", err, r.echoes())
		}
		if count := r.unread(); count != 0 {
			t.Errorf("%d bytes are left for the shell", count)
		}
		if got := files(t, dir); !maps.Equal(got, want) {
			t.Errorf("files %q", got)
		}
	}
}
