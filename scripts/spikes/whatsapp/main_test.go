package main

import (
	"context"
	"encoding/base64"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

const other = "15550009999@s.whatsapp.net"

// No test connects. A test of a real run sets its own library.
func TestMain(m *testing.M) {
	openReal = func(context.Context, *spike, bool) (library, error) { return nil, errors.New("no phone in tests") }
	os.Exit(m.Run())
}

// marked makes a folder for a test account, as a person does.
func marked(t *testing.T, dir string) string {
	t.Helper()
	typed = strings.NewReader(testSentence + "\n")
	if err := run(context.Background(), []string{"-new-test-folder", "-state", dir}); err != nil {
		t.Fatal(err)
	}
	return dir
}

// linked gives a folder the session file that an unlink needs.
func linked(t *testing.T, dir string) string {
	t.Helper()
	if err := os.WriteFile(filepath.Join(dir, sessionFile), nil, 0o600); err != nil {
		t.Fatal(err)
	}
	return dir
}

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
	if err := s.run(context.Background(), 2, true, false, 0); err != nil {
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
		"own chat":             {true, incoming{Chat: fakeSelf, Sender: fakeSelf, SentTo: fakeSelf, FromMe: true}, true},
		"own: other chat":      {true, incoming{Chat: other, Alt: fakeSelf, Sender: fakeSelf, SentTo: other, FromMe: true}, false},
		"own: not device-sent": {true, incoming{Chat: fakeSelf, Sender: fakeSelf, FromMe: true}, false},
		"own: not from me":     {true, incoming{Chat: fakeSelf, Sender: other, SentTo: fakeSelf}, false},
		"own: group":           {true, incoming{Chat: "1@g.us", Group: true, Sender: fakeSelf, SentTo: "1@g.us", FromMe: true}, false},
		"own: history":         {true, incoming{Chat: fakeSelf, Sender: fakeSelf, SentTo: fakeSelf, FromMe: true, Kind: "history"}, false},
		"own: protocol":        {true, incoming{Chat: fakeSelf, Sender: fakeSelf, SentTo: fakeSelf, FromMe: true, Kind: "protocol"}, false},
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
		if !dies(s, tc.point, func() { _ = s.run(context.Background(), 1, false, false, 0) }) || len(f.sent) != tc.sends {
			t.Fatalf("%s: died after %d sends, want %d", tc.point, len(f.sent), tc.sends)
		}
		var id string
		for id = range s.ours {
		}

		next, f2 := start(t, dir, true)
		next.message(incoming{ID: id, Chat: fakeSelf, Sender: fakeSelf, SentTo: fakeSelf, FromMe: true, Kind: "text", Text: "spike-1"})
		if next.seen[id] {
			t.Errorf("%s: our own reply was read as input", tc.point)
		}
		if err := next.run(context.Background(), 1, false, false, 0); err != nil {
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
	if _, err := os.Stat(filepath.Join(repo, "state")); err == nil {
		t.Error("the refused folder was created")
	}
	// Each case names its own refusal, so that no case passes for another reason.
	for want, args := range map[string][]string{
		"unknown kill point":     {"-dry", "-state", t.TempDir(), "-kill", "nowhere"},
		"for test accounts only": {"-own", "-event-buffer", "-state", t.TempDir()},
		"its own -state folder":  {"-dry"},
	} {
		if err := run(context.Background(), args); err == nil || !strings.Contains(err.Error(), want) {
			t.Errorf("%v: got %v, want %q", args, err, want)
		}
	}
	if _, err := os.Stat(filepath.Join(home, ".local")); err == nil {
		t.Error("a refused run wrote in the usual folder")
	}
	// An unlink without a session would start a new link.
	fresh := filepath.Join(home, "fresh")
	for _, args := range [][]string{{"-unlink", "-state", fresh}, {"-dry", "-unlink", "-state", fresh}} {
		if err := run(context.Background(), args); err == nil || !strings.Contains(err.Error(), "no session") {
			t.Errorf("%v: %v", args, err)
		}
	}
	if _, err := os.Stat(fresh); err == nil {
		t.Error("an unlink without a session created its folder")
	}
}

func TestPeerFileFaults(t *testing.T) {
	dir := t.TempDir()
	peer := filepath.Join(dir, peerFile)
	if err := os.WriteFile(peer, []byte(" \n"), 0o600); err != nil {
		t.Fatal(err)
	}
	s, _ := start(t, dir, false)
	select {
	case <-s.found:
		t.Error("an empty peer file chose a peer")
	default:
	}
	if err := errors.Join(os.Remove(peer), os.Mkdir(peer, 0o700)); err != nil { // cannot be written
		t.Fatal(err)
	}
	if s.message(incoming{ID: "A", Chat: fakeOwner, Kind: "text", Text: "spike-1"}) || s.peer != nil {
		t.Error("an unsaved chat choice was confirmed")
	}
	// The temporary file cannot be written.
	if err := errors.Join(os.Remove(peer), os.RemoveAll(peer+".tmp"), os.Mkdir(peer+".tmp", 0o700)); err != nil {
		t.Fatal(err)
	}
	if s.message(incoming{ID: "B", Chat: fakeOwner, Kind: "text", Text: "spike-1"}) || s.peer != nil {
		t.Error("a chat choice without its file was confirmed")
	}
}

func TestPeerFileIsReplaced(t *testing.T) {
	dir := t.TempDir()
	peer, witness := filepath.Join(dir, peerFile), filepath.Join(dir, "witness")
	if err := errors.Join(os.WriteFile(peer, nil, 0o600), os.Link(peer, witness)); err != nil {
		t.Fatal(err)
	}
	s, _ := start(t, dir, false)
	s.message(incoming{ID: "A", Chat: fakeOwner, Kind: "text", Text: "spike-1"})
	got, _ := os.ReadFile(peer)
	old, _ := os.ReadFile(witness) // the same file as peer before the choice
	if string(got) != fakeOwner || len(old) != 0 {
		t.Errorf("peer %q, written in place %q", got, old)
	}
}

func TestStateFolderKinds(t *testing.T) {
	home, links := t.TempDir(), t.TempDir()
	linked, alias := filepath.Join(links, "home"), filepath.Join(links, "alias")
	if err := errors.Join(os.Symlink(home, linked), os.Symlink(home, alias)); err != nil {
		t.Fatal(err)
	}
	t.Setenv("HOME", linked) // the usual folder is behind a link too
	for _, root := range []string{home, alias} {
		dir := filepath.Join(root, ".local", "state", "synth-whatsapp-spike")
		if err := run(context.Background(), []string{"-dry", "-state", dir}); err == nil {
			t.Error("another path to the usual folder was accepted:", dir)
		}
	}

	opened, saved := 0, openReal
	defer func() { openReal = saved }()
	openReal = func(_ context.Context, s *spike, _ bool) (library, error) {
		opened++
		return &fake{spike: s}, nil
	}
	stopped, cancel := context.WithCancel(context.Background())
	cancel() // a real run stays connected until this
	dry, real := t.TempDir(), t.TempDir()
	if err := run(stopped, []string{"-state", real}); err != nil {
		t.Fatal(err)
	}
	if err := run(context.Background(), []string{"-dry", "-state", real}); err == nil {
		t.Error("a dry run used a real folder")
	}
	if err := run(context.Background(), []string{"-dry", "-state", dry}); err != nil {
		t.Fatal(err)
	}
	if err := run(stopped, []string{"-state", dry}); err == nil || opened != 1 {
		t.Errorf("a real run used a dry folder: %v, opened %d", err, opened)
	}
}

type spy struct {
	*fake
	connected, unlinked, closed int
	fail                        error // of the logout
	bare                        bool  // a session file without a linked device
}

func (s *spy) Linked() bool { return !s.bare }

func (s *spy) Connect(ctx context.Context) error { s.connected++; return s.fake.Connect(ctx) }
func (s *spy) Close() error                      { s.closed++; return nil }
func (s *spy) Unlink(context.Context) error {
	s.unlinked++
	if s.connected == 0 {
		return errors.New("not connected")
	}
	return s.fail
}

func TestRealRunLifecycle(t *testing.T) {
	saved := openReal
	defer func() { openReal = saved }()
	var lib *spy
	opened, buffered := 0, false
	openReal = func(_ context.Context, s *spike, eventBuffer bool) (library, error) {
		opened, buffered = opened+1, eventBuffer
		if !strings.Contains(results(t, s), `"event":"run"`) {
			t.Error("the library opened before the folder was marked")
		}
		lib = &spy{fake: &fake{spike: s}, fail: errors.New("offline")}
		return lib, nil
	}
	soon := func() context.Context {
		ctx, cancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
		t.Cleanup(cancel)
		return ctx
	}
	ctx := soon()
	if err := run(ctx, []string{"-state", marked(t, t.TempDir()), "-event-buffer"}); err != nil || ctx.Err() == nil {
		t.Errorf("a real run must stay connected until it is stopped: %v", err)
	}
	if !buffered || lib.closed != 1 {
		t.Errorf("event buffer %v, closed %d", buffered, lib.closed)
	}
	err := run(soon(), []string{"-state", linked(t, t.TempDir()), "-unlink", "-send", "3", "-every", "0"})
	if err == nil || lib.unlinked != 1 || len(lib.sent) != 0 {
		t.Errorf("unlink: %v, called %d, sent %d", err, lib.unlinked, len(lib.sent))
	}
	dir := t.TempDir() // the result file cannot be saved: fsync fails on /dev/null
	if err := os.Symlink(os.DevNull, filepath.Join(dir, resultFile)); err != nil {
		t.Fatal(err)
	}
	if err := run(soon(), []string{"-state", dir}); err == nil || opened != 2 {
		t.Errorf("an unmarked folder: %v, opened %d", err, opened)
	}
}

func TestRecordsSurviveFaults(t *testing.T) {
	check := func(s *spike, event string) {
		t.Helper()
		if got := results(t, s); !strings.Contains(got, "\n{\"at\"") || !strings.Contains(got, `"`+event+`"}`) ||
			strings.Contains(got, `sen{`) || strings.Contains(got, `cu{`) {
			t.Errorf("%s joined a cut line:\n%s", event, got)
		}
	}
	dir := t.TempDir() // a kill cut the last line
	if err := os.WriteFile(filepath.Join(dir, resultFile), []byte(`{"event":"sen`), 0o600); err != nil {
		t.Fatal(err)
	}
	s, _ := start(t, dir, false)
	s.note("first", "", "")
	check(s, "first")

	s, _ = start(t, t.TempDir(), false) // a write fails half way
	good := s.file
	if _, err := good.WriteString(`{"event":"cu`); err != nil {
		t.Fatal(err)
	}
	s.file, _ = os.Open(good.Name()) // read only: the write fails
	s.note("lost", "", "")
	s.file = good
	s.note("second", "", "")
	check(s, "second")
}

func TestSendsFollowTheRecords(t *testing.T) {
	s, f := start(t, t.TempDir(), true)
	if err := s.run(context.Background(), 1, false, false, 0); err != nil {
		t.Fatal(err)
	}
	next, f2 := start(t, s.dir, true)
	if err := next.run(context.Background(), 0, false, false, 0); err != nil || len(f.sent) != 1 || len(f2.sent) != 0 {
		t.Errorf("a finished send went again: %v %v", f2.sent, err)
	}
	next.file.Close()
	next.send(context.Background(), fakeSelf, "B", 2, "")
	if len(f2.sent) != 0 {
		t.Error("sent without its record")
	}
}

func TestStopEndsThePause(t *testing.T) {
	s, f := start(t, t.TempDir(), true)
	ctx, cancel := context.WithTimeout(context.Background(), 50*time.Millisecond)
	defer cancel()
	begin := time.Now()
	if err := s.run(ctx, 2, true, false, 5*time.Second); err != nil || time.Since(begin) > 4*time.Second {
		t.Errorf("the pause did not stop: %v after %v", err, time.Since(begin))
	}
	if len(f.sent) != 1 {
		t.Errorf("sent %d messages, want 1: nothing after the stop", len(f.sent))
	}
	s.ours["unfinished"] = 9
	if err := s.run(ctx, 0, false, false, 0); err != nil || len(f.sent) != 1 {
		t.Errorf("a stopped run sent an unfinished message: %v %v", f.sent, err)
	}
}

// stopper is stopped during a send.
type stopper struct {
	*fake
	stop context.CancelFunc
}

func (s *stopper) Send(ctx context.Context, to, id, text string) (time.Time, error) {
	s.stop()
	return s.fake.Send(ctx, to, id, text)
}

func TestStopBetweenTheTwoSends(t *testing.T) {
	s, f := start(t, t.TempDir(), true)
	ctx, stop := context.WithCancel(context.Background())
	s.lib = &stopper{fake: f, stop: stop}
	if err := s.run(ctx, 0, true, false, 0); err != nil || len(f.sent) != 1 {
		t.Errorf("sent %d times, want 1: %v", len(f.sent), err)
	}
}

// realRuns runs the real-run path with a fake library, already stopped.
func realRuns(t *testing.T, fail *error) (func(args ...string) error, *spy, *bool) {
	t.Helper()
	saved := openReal
	t.Cleanup(func() { openReal = saved })
	lib, buffered := &spy{}, new(bool)
	openReal = func(_ context.Context, s *spike, eventBuffer bool) (library, error) {
		*lib, *buffered = spy{fake: &fake{spike: s}, fail: *fail}, eventBuffer
		return lib, nil
	}
	stopped, cancel := context.WithCancel(context.Background())
	cancel()
	return func(args ...string) error { return run(stopped, args) }, lib, buffered
}

func TestOwnModeStaysWithItsFolder(t *testing.T) {
	var fail error
	do, lib, buffered := realRuns(t, &fail)
	mine, theirs := t.TempDir(), t.TempDir()
	if err := errors.Join(do("-own", "-state", mine), do("-state", theirs)); err != nil {
		t.Fatal(err)
	}
	for _, args := range [][]string{{"-state", mine}, {"-own", "-state", theirs}} {
		if err := do(args...); err == nil || !strings.Contains(err.Error(), "other -own setting") {
			t.Errorf("%v: %v", args, err)
		}
	}
	// An unlink needs no -own. It keeps the folder's mode and opens no buffer.
	linked(t, mine)
	if err := do("-unlink", "-event-buffer", "-state", mine); err != nil || !lib.spike.own || *buffered {
		t.Errorf("unlink: %v, own %v, buffer %v", err, lib.spike.own, *buffered)
	}
	if err := do("-own", "-state", mine); err != nil {
		t.Error("the unlink changed the folder's mode:", err)
	}
}

func TestUnlinkRemovesTheChatOnlyAfterLogout(t *testing.T) {
	fail := errors.New("offline")
	do, lib, _ := realRuns(t, &fail)
	dir := linked(t, t.TempDir())
	peer := filepath.Join(dir, peerFile)
	for _, name := range []string{peer, peer + ".tmp"} {
		if err := os.WriteFile(name, []byte(other), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	kept := func() (n int) {
		for _, name := range []string{peer, peer + ".tmp"} {
			if _, err := os.Stat(name); err == nil {
				n++
			}
		}
		return n
	}
	if err := do("-unlink", "-state", dir); !errors.Is(err, fail) || kept() != 2 {
		t.Errorf("a failed logout: %v, %d files kept", err, kept())
	}
	fail = nil
	if err := do("-unlink", "-state", dir); err != nil || kept() != 0 || lib.connected != 1 {
		t.Errorf("unlink: %v, %d files left", err, kept())
	}
	if err := os.MkdirAll(filepath.Join(peer+".tmp", "x"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := do("-unlink", "-state", dir); err == nil {
		t.Error("a chat file that stays was not reported")
	}
	openReal = func(_ context.Context, s *spike, _ bool) (library, error) {
		*lib = spy{fake: &fake{spike: s}, bare: true}
		return lib, nil
	}
	if err := do("-unlink", "-state", dir); err == nil || lib.connected != 0 {
		t.Errorf("a session without a device was connected: it starts a new link: %v", err)
	}
}

// nothingPersonal searches every file of the folder for what the made files and replies hold.
func nothingPersonal(t *testing.T, when, dir string) {
	t.Helper()
	files, err := os.ReadDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	for _, file := range files {
		data, err := os.ReadFile(filepath.Join(dir, file.Name()))
		if err != nil {
			t.Fatal(err)
		}
		key := base64.StdEncoding.EncodeToString([]byte(marker + "-key")) // as JSON writes bytes
		for _, secret := range []string{marker, key, "spike-file", "%PDF"} {
			if strings.Contains(string(data), secret) {
				t.Errorf("%s: %s holds %q", when, file.Name(), secret)
			}
		}
	}
}

// watched searches the folder during the traffic, before each file leaves and after it came back.
type watched struct {
	*fake
	t *testing.T
}

func (w watched) SendFile(ctx context.Context, to, id string, file trial) (time.Time, error) {
	// No download runs beside a search: its file has no name, but a search can open the empty
	// file in the instant before that.
	search := func(when string) {
		w.spike.downloads.Wait()
		nothingPersonal(w.t, when+" "+file.Type, w.spike.dir)
	}
	search("before")
	defer search("after")
	return w.fake.SendFile(ctx, to, id, file)
}

func TestDryRunLeavesNothingPersonal(t *testing.T) {
	s, f := start(t, t.TempDir(), true)
	s.lib, s.receiver.lose = watched{f, t}, 1
	if err := s.run(context.Background(), 1, true, true, 0); err != nil {
		t.Fatal(err)
	}
	s.downloads.Wait()
	got := results(t, s)
	for want, count := range map[string]int{
		`"event":"sent"`:                    len(fileKinds) + 1 + 3, // the PDF twice; one text, and one twice
		`"event":"download"`:                len(fileKinds),         // the second PDF is a repeat
		`"result":"ok"`:                     len(fileKinds),
		`"receiver":"answer_lost"`:          1,
		`"quoted":true,"quoted_ours":true`:  len(fileKinds) + 1, // and the second PDF
		`"media":"picture"`:                 1,
		`"type":"application/json","size":`: 1,
	} {
		if n := strings.Count(got, want); n != count {
			t.Errorf("%s: %d, want %d\n%s", want, n, count, got)
		}
	}
	nothingPersonal(t, "at the end", s.dir)
}

func TestKilledFileSendGoesAgain(t *testing.T) {
	s, f := start(t, t.TempDir(), true)
	if !dies(s, "before-send", func() { _ = s.run(context.Background(), 0, false, true, 0) }) || len(f.sent) != 0 {
		t.Fatalf("not killed before the send: %v", f.sent)
	}
	nothingPersonal(t, "at the kill", s.dir)
	next, f2 := start(t, s.dir, true)
	if err := next.run(context.Background(), 0, false, false, 0); err != nil || len(f2.sent) != 1 {
		t.Fatalf("restart: %v %v", f2.sent, err)
	}
	next.downloads.Wait()
	if got := results(t, next); !strings.Contains(got, `"media":"picture"`) {
		t.Errorf("the file did not go again as a file:\n%s", got)
	}
	nothingPersonal(t, "after the restart", s.dir)
}

func TestDryRunCoversEachNewOption(t *testing.T) {
	dir := t.TempDir()
	err := run(context.Background(), []string{"-dry", "-state", dir, "-files", "-every", "0",
		"-lose-answer", "1", "-download-after", "1ms", "-max-download", "4096"})
	if err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(filepath.Join(dir, resultFile))
	if err != nil || strings.Count(string(data), `"result":"ok"`) != len(fileKinds) ||
		!strings.Contains(string(data), `"receiver":"answer_lost"`) {
		t.Errorf("%v\n%s", err, data)
	}
	nothingPersonal(t, "after the dry run", dir)
	if err := run(context.Background(), []string{"-dry", "-state", linked(t, dir), "-unlink"}); err != nil {
		t.Fatal(err)
	}
	nothingPersonal(t, "after the unlink", dir)
}

func TestStateFolderHoldsNoTextNameOrKey(t *testing.T) {
	s, _ := start(t, t.TempDir(), true)
	s.ours["mine"] = 1
	quote := &waE2E.ContextInfo{StanzaID: new("mine"), QuotedMessage: &waE2E.Message{Conversation: new("MARKER")}}
	s.message(convert(&events.Message{Info: types.MessageInfo{ID: "A",
		MessageSource:  types.MessageSource{Chat: selfID, Sender: selfID, IsFromMe: true},
		DeviceSentMeta: &types.DeviceSentMeta{DestinationJID: fakeSelf}},
		Message: &waE2E.Message{DocumentMessage: &waE2E.DocumentMessage{FileName: new("MARKER.txt"),
			Caption: new("MARKER"), MediaKey: []byte("MARKER"), ContextInfo: quote}}}))
	files, err := os.ReadDir(s.dir)
	if err != nil {
		t.Fatal(err)
	}
	for _, file := range files {
		data, err := os.ReadFile(filepath.Join(s.dir, file.Name()))
		if err != nil || strings.Contains(string(data), "MARKER") {
			t.Errorf("%s: %s %v", file.Name(), data, err)
		}
	}
	if got := results(t, s); !strings.Contains(got, `"quoted_ours":true`) || !strings.Contains(got, `"media":"document"`) {
		t.Errorf("results:\n%s", got)
	}
}

func TestDryRunLosesAnAnswer(t *testing.T) {
	dir := t.TempDir()
	if err := run(context.Background(), []string{"-dry", "-state", dir, "-send", "2", "-every", "0", "-lose-answer", "1"}); err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(filepath.Join(dir, resultFile))
	if err != nil || strings.Count(string(data), `"receiver":"answer_lost"`) != 1 ||
		strings.Count(string(data), `"receiver":"refused_repeat"`) != 1 {
		t.Errorf("%v\n%s", err, data)
	}
}
