package factory

import (
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func newStore(t *testing.T) (SessionStore, string) {
	t.Helper()
	path := filepath.Join(t.TempDir(), "synth", "sessions.json")
	return FileSessionStore(path), path
}

func TestSessionStoreKeepsOneSessionPerOrigin(t *testing.T) {
	store, path := newStore(t)
	if _, found, err := store.Load("https://a.example:443"); found || err != nil {
		t.Fatalf("empty store: %v %v", found, err)
	}
	for origin, session := range map[string]string{"https://a.example:443": "one", "https://b.example:443": "two", "http://127.0.0.1:8000": "three"} {
		if err := store.Save(origin, session); err != nil {
			t.Fatal(err)
		}
	}
	for origin, want := range map[string]string{"https://a.example:443": "one", "https://b.example:443": "two", "http://127.0.0.1:8000": "three"} {
		if got, found, err := store.Load(origin); got != want || !found || err != nil {
			t.Errorf("%s: got %q %v %v", origin, got, found, err)
		}
	}
	if got, found, _ := store.Load("https://a.example:8443"); found || got != "" {
		t.Error("a different port shared a session")
	}
	if err := store.Delete("https://a.example:443"); err != nil {
		t.Fatal(err)
	}
	if _, found, _ := store.Load("https://a.example:443"); found {
		t.Error("deleted session still found")
	}
	if got, found, _ := store.Load("https://b.example:443"); got != "two" || !found {
		t.Error("delete removed another origin")
	}
	if err := store.Delete("https://never.example:443"); err != nil {
		t.Errorf("deleting an absent origin failed: %v", err)
	}
	if _, err := os.Stat(path); err != nil {
		t.Fatal(err)
	}
}

func TestSessionStoreCreatesPrivateFile(t *testing.T) {
	store, path := newStore(t)
	if err := store.Save("https://a.example:443", "one"); err != nil {
		t.Fatal(err)
	}
	file, _ := os.Stat(path)
	dir, _ := os.Stat(filepath.Dir(path))
	if file.Mode().Perm() != 0o600 || dir.Mode().Perm() != 0o700 {
		t.Errorf("modes: file %v, directory %v", file.Mode().Perm(), dir.Mode().Perm())
	}
	if err := store.Save("https://a.example:443", "two"); err != nil {
		t.Fatal(err)
	}
	if file, _ = os.Stat(path); file.Mode().Perm() != 0o600 {
		t.Errorf("mode after replace: %v", file.Mode().Perm())
	}
	if left, _ := filepath.Glob(filepath.Join(filepath.Dir(path), ".sessions-*")); len(left) != 0 {
		t.Errorf("temporary files left: %v", left)
	}
}

func TestSessionStoreRefusesFileOthersCanAccess(t *testing.T) {
	for _, mode := range []os.FileMode{0o644, 0o640, 0o620, 0o604} {
		store, path := newStore(t)
		os.MkdirAll(filepath.Dir(path), 0o700)
		const body = `{"sessions":{"https://a.example:443":"one"}}`
		if err := os.WriteFile(path, []byte(body), mode); err != nil {
			t.Fatal(err)
		}
		os.Chmod(path, mode)
		for name, run := range map[string]func() error{
			"load":   func() error { _, _, err := store.Load("https://a.example:443"); return err },
			"save":   func() error { return store.Save("https://b.example:443", "two") },
			"delete": func() error { return store.Delete("https://a.example:443") },
		} {
			err := run()
			if err == nil || !strings.Contains(err.Error(), path) || !strings.Contains(err.Error(), "chmod 600") || strings.Contains(err.Error(), "one") {
				t.Errorf("%v %s: got %v", mode, name, err)
			}
		}
		if got, _ := os.ReadFile(path); string(got) != body {
			t.Errorf("%v: a refused file was changed", mode)
		}
	}
}

func TestSessionStoreRefusesBrokenFileWithoutEchoingIt(t *testing.T) {
	store, path := newStore(t)
	os.MkdirAll(filepath.Dir(path), 0o700)
	os.WriteFile(path, []byte(`{"sessions":{"https://a.example:443":"secret-value"`), 0o600)
	if _, _, err := store.Load("https://a.example:443"); err == nil || strings.Contains(err.Error(), "secret-value") {
		t.Fatalf("got %v", err)
	}
}

func TestOriginNamesSchemeHostAndPort(t *testing.T) {
	for in, want := range map[string]string{
		"https://Controller.Example":  "https://controller.example:443",
		"http://controller.example/":  "http://controller.example:80",
		"https://controller.example:": "https://controller.example:443",
		"http://127.0.0.1:8000":       "http://127.0.0.1:8000",
		"http://[::1]:9000":           "http://[::1]:9000",
		"https://[::1]":               "https://[::1]:443",
	} {
		u, err := url.Parse(in)
		if err != nil {
			t.Fatal(err)
		}
		if got := originOf(u); got != want {
			t.Errorf("%s: got %s want %s", in, got, want)
		}
	}
}

func TestDefaultSessionPath(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", "/xdg")
	if got := DefaultSessionPath(); got != "/xdg/synth/sessions.json" {
		t.Errorf("got %s", got)
	}
	t.Setenv("XDG_CONFIG_HOME", "relative")
	t.Setenv("HOME", "/home/fixture")
	if got := DefaultSessionPath(); got != "/home/fixture/.config/synth/sessions.json" {
		t.Errorf("got %s", got)
	}
}

func TestDeleteIfDeletesOnlyTheSessionItWasGiven(t *testing.T) {
	store, _ := newStore(t)
	const origin = "https://a.example:443"
	store.Save(origin, "newer")
	if deleted, err := store.DeleteIf(origin, "older"); deleted || err != nil {
		t.Fatalf("deleted a different session: %v %v", deleted, err)
	}
	if got, found, _ := store.Load(origin); got != "newer" || !found {
		t.Fatal("the newer session was lost")
	}
	if deleted, err := store.DeleteIf(origin, "newer"); !deleted || err != nil {
		t.Fatalf("did not delete the matching session: %v %v", deleted, err)
	}
	if _, found, _ := store.Load(origin); found {
		t.Error("session kept")
	}
	if deleted, err := store.DeleteIf(origin, "newer"); deleted || err != nil {
		t.Errorf("an absent session: %v %v", deleted, err)
	}
}
