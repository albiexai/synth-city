package main

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

const other = "15550009999@s.whatsapp.net"

func start(t *testing.T, dir string, own bool) (*spike, *fake) {
	t.Helper()
	s, err := open(dir, own)
	if err != nil {
		t.Fatal(err)
	}
	f := &fake{spike: s}
	s.lib = f
	return s, f
}

func results(t *testing.T, s *spike) string {
	t.Helper()
	data, err := os.ReadFile(filepath.Join(s.dir, resultFile))
	if err != nil {
		t.Fatal(err)
	}
	return string(data)
}

func TestResultFileHoldsNoTextOrAccount(t *testing.T) {
	s, _ := start(t, t.TempDir(), false)
	if err := s.run(context.Background(), 2, true, 0); err != nil {
		t.Fatal(err)
	}
	s.message(incoming{ID: "A", Chat: fakeOwner, Alt: "777000111@lid", Kind: "text", Text: "MARKER words", Forwarded: true})
	s.message(incoming{ID: "B", Chat: other, Kind: "text", Text: "MARKER words"})
	got := results(t, s)
	for _, secret := range []string{"MARKER", "spike-", "15550001111", "777000111", "15550009999"} {
		if strings.Contains(got, secret) {
			t.Errorf("result file holds %q:\n%s", secret, got)
		}
	}
	if clean := scrub("send to 15550001111@s.whatsapp.net failed"); strings.Contains(clean, "1555") {
		t.Errorf("error text holds the account: %q", clean)
	}
}

func TestOnlyTheChosenChatPasses(t *testing.T) {
	for name, tc := range map[string]struct {
		own  bool
		in   incoming
		pass bool
	}{
		"own chat":             {true, incoming{Chat: fakeSelf, FromMe: true}, true},
		"own: other chat":      {true, incoming{Chat: other, Alt: fakeSelf, FromMe: true}, false},
		"own: not from me":     {true, incoming{Chat: fakeSelf}, false},
		"own: group":           {true, incoming{Chat: fakeSelf, Group: true, FromMe: true}, false},
		"own: history":         {true, incoming{Chat: fakeSelf, FromMe: true, Kind: "history"}, false},
		"separate: peer":       {false, incoming{Chat: fakeOwner}, true},
		"separate: other":      {false, incoming{Chat: other}, false},
		"separate: group":      {false, incoming{Chat: fakeOwner, Group: true}, false},
		"separate: newsletter": {false, incoming{Chat: "1@newsletter"}, false},
		"separate: from me":    {false, incoming{Chat: fakeOwner, FromMe: true}, false},
	} {
		s, _ := start(t, t.TempDir(), tc.own)
		s.message(incoming{ID: "first", Chat: fakeOwner, Kind: "text", Text: "spike-0"})
		tc.in.ID = "probe"
		s.message(tc.in)
		if got := s.seen["probe"]; got != tc.pass {
			t.Errorf("%s: passed = %v, want %v", name, got, tc.pass)
		}
	}

	// Only a numbered message chooses the peer, and a restart keeps that choice.
	s, _ := start(t, t.TempDir(), false)
	s.message(incoming{ID: "N", Chat: "1@newsletter", Kind: "text", Text: "spike-1"})
	s.message(incoming{ID: "A", Chat: other, Kind: "text", Text: "hello"})
	s.message(incoming{ID: "B", Chat: fakeOwner, Kind: "text", Text: "spike-1"})
	next, _ := start(t, s.dir, false)
	next.message(incoming{ID: "C", Chat: other, Kind: "text", Text: "spike-2"})
	if s.seen["N"] || s.seen["A"] || !s.seen["B"] || next.seen["C"] {
		t.Error("the wrong chat was the peer")
	}
}

// dies runs act and reports whether the kill point ended it, as SIGKILL would.
func dies(s *spike, point string, act func()) (died bool) {
	s.killAt, s.die = point, func() { panic("dead") }
	defer func() { died = recover() != nil }()
	act()
	return false
}

func TestKillPointThenRestart(t *testing.T) {
	for _, tc := range []struct {
		point string
		sends int
	}{{"before-send", 0}, {"after-send", 1}} {
		dir := t.TempDir()
		s, f := start(t, dir, true)
		if !dies(s, tc.point, func() { _ = s.run(context.Background(), 1, false, 0) }) || len(f.sent) != tc.sends {
			t.Fatalf("%s: died after %d sends, want %d", tc.point, len(f.sent), tc.sends)
		}
		var id string
		for id = range s.ours {
		}

		next, f2 := start(t, dir, true)
		next.message(incoming{ID: id, Chat: fakeSelf, FromMe: true, Kind: "text", Text: "spike-1"})
		if next.seen[id] {
			t.Errorf("%s: our own reply was read as input", tc.point)
		}
		if err := next.run(context.Background(), 1, false, 0); err != nil {
			t.Fatal(err)
		}
		// The unfinished send goes again with the same id, then the next number.
		if len(f2.sent) != 2 || f2.sent[0] != id || next.ours[f2.sent[1]] != 2 {
			t.Errorf("%s: sent %v after the restart, first id was %s", tc.point, f2.sent, id)
		}
	}

	s, _ := start(t, t.TempDir(), false)
	in := incoming{ID: "A", Chat: fakeOwner, Kind: "text", Text: "spike-1"}
	if !dies(s, "in-handler", func() { s.message(in) }) {
		t.Fatal("in-handler did not fire")
	}
	next, _ := start(t, s.dir, false)
	next.message(in)
	if got := results(t, next); strings.Count(got, `"event":"input","id":"A"`) != 2 || !strings.Contains(got, `"repeat":true`) {
		t.Errorf("a second arrival is not marked:\n%s", got)
	}
}

func TestNoReceiptWhenTheRecordFails(t *testing.T) {
	s, _ := start(t, t.TempDir(), false)
	s.file.Close()
	if s.message(incoming{ID: "A", Chat: fakeOwner, Kind: "text", Text: "spike-1"}) {
		t.Error("the handler reported success without a record")
	}
}

func TestUnsafeSetupIsRefused(t *testing.T) {
	open755 := t.TempDir()
	if err := os.Chmod(open755, 0o755); err != nil {
		t.Fatal(err)
	}
	if _, err := open(open755, false); err != nil {
		t.Fatal(err)
	}
	if info, err := os.Stat(open755); err != nil || info.Mode().Perm() != 0o700 {
		t.Errorf("the state folder is not private: %v", info.Mode())
	}
	home := t.TempDir()
	t.Setenv("HOME", home)
	repo := t.TempDir()
	if err := os.Mkdir(filepath.Join(repo, ".git"), 0o700); err != nil {
		t.Fatal(err)
	}
	if _, err := open(filepath.Join(repo, "state"), false); err == nil {
		t.Error("a state folder inside a repository was accepted")
	}
	for name, args := range map[string][]string{
		"unknown kill point":      {"-dry", "-state", t.TempDir(), "-kill", "nowhere"},
		"no real library yet":     {"-state", t.TempDir()},
		"dry in the usual folder": {"-dry"},
	} {
		if err := run(context.Background(), args); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
	if _, err := os.Stat(filepath.Join(home, ".local")); err == nil {
		t.Error("a refused run wrote in the usual folder")
	}
}
