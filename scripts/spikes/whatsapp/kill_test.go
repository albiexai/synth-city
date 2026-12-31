package main

// The kill points around the buffer. A test that ends a process starts that process itself,
// and only that process sends the signal, to itself.

import (
	"context"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"testing"

	waBinary "go.mau.fi/whatsmeow/binary"
)

// TestKillChild does nothing by itself: the kill tests run it in a process of its own.
func TestKillChild(t *testing.T) {
	if args := os.Getenv("SPIKE_ARGS"); args != "" {
		t.Fatal(run(context.Background(), strings.Split(args, "\n")), ": not killed")
	}
	dir := os.Getenv("SPIKE_DIR")
	if dir == "" {
		return
	}
	p := adapter(t, dir, true, true, os.Getenv("SPIKE_KILL"))
	packed, err := os.ReadFile(filepath.Join(dir, "stanza"))
	if err != nil {
		t.Fatal(err)
	}
	data, err := waBinary.Unpack(packed)
	if err != nil {
		t.Fatal(err)
	}
	n, err := waBinary.Unmarshal(data)
	if err != nil {
		t.Fatal(err)
	}
	receive(p, n)
	t.Fatal("not killed")
}

// killed runs TestKillChild until its SIGKILL.
func killed(t *testing.T, env ...string) {
	t.Helper()
	child := exec.Command(os.Args[0], "-test.run=^TestKillChild$")
	child.Env = append(os.Environ(), env...)
	out, err := child.CombinedOutput()
	var exit *exec.ExitError
	if !errors.As(err, &exit) || exit.Sys().(syscall.WaitStatus).Signal() != syscall.SIGKILL {
		t.Fatalf("%v: %v\n%s", env, err, out)
	}
}

func TestKillPointsAroundTheBuffer(t *testing.T) {
	for point, want := range map[string]struct {
		rows, received int
		then           string
	}{"before-commit": {0, 0, "stored"}, "after-commit": {1, 0, "stored"}, "before-clear": {1, 1, "refused_repeat"}} {
		dir := t.TempDir()
		p := adapter(t, dir, true, true, "")
		n := encrypted(t, p, "K", ownPhone, deviceSent(ownPhone, text("spike-1")))
		packed, err := waBinary.Marshal(*n)
		if err == nil {
			err = os.WriteFile(filepath.Join(dir, "stanza"), packed, 0o600)
		}
		if err != nil {
			t.Fatal(err)
		}
		p.db.Close()
		killed(t, "SPIKE_DIR="+dir, "SPIKE_KILL="+point)
		p = adapter(t, dir, true, true, "")
		rows := func() (n int) {
			if err := p.db.QueryRow(`SELECT count(*) FROM whatsmeow_event_buffer WHERE plaintext IS NOT NULL`).Scan(&n); err != nil {
				t.Fatal(err)
			}
			return n
		}
		if got := rows(); got != want.rows || len(p.spike.receiver.have) != want.received {
			t.Errorf("%s: after the kill %d rows with text, %d received", point, got, len(p.spike.receiver.have))
		}
		receive(p, n)
		if got := results(t, p.spike); !strings.Contains(got, `"receiver":"`+want.then+`"`) || rows() != 0 {
			t.Errorf("%s: after the restart %d rows with text:\n%s", point, rows(), got)
		}
	}
}

// A message without a number reaches no kill point. The kill is only noted here.
func TestKillPointsNeedANumberedMessage(t *testing.T) {
	for _, point := range commitPoints {
		p := adapter(t, t.TempDir(), true, true, point)
		kills := 0
		p.spike.die = func() { kills++ }
		receive(p, encrypted(t, p, "N", ownPhone, deviceSent(ownPhone, text("a note"))))
		if got := results(t, p.spike); kills != 0 || !strings.Contains(got, `"receiver":"stored"`) {
			t.Errorf("%s: %d kills:\n%s", point, kills, got)
		}
		receive(p, encrypted(t, p, "M", ownPhone, deviceSent(ownPhone, text("spike-1"))))
		if kills != 1 {
			t.Errorf("%s: a numbered message gave %d kills", point, kills)
		}
	}
}

// The dry run takes each buffer option through each kill point and the restart.
func TestDryRunCoversTheBufferOptions(t *testing.T) {
	for _, options := range [][]string{{"-own", "-own-store"}, {"-event-buffer"}} {
		for _, point := range append([]string{"before-store"}, commitPoints...) {
			dir := t.TempDir()
			if options[0] == "-event-buffer" {
				marked(t, dir)
			}
			args := append([]string{"-dry", "-state", dir, "-send", "1", "-every", "0"}, options...)
			killed(t, "SPIKE_ARGS="+strings.Join(append(args, "-kill", point), "\n"))
			// The receiver has the message only when the kill came after it took it.
			if stored := files(t, dir)[filepath.Join(dir, receiverFile)] != ""; stored != (point == "before-clear") {
				t.Errorf("%v %s: the receiver has it: %v", options, point, stored)
			}
			if err := run(context.Background(), args); err != nil {
				t.Fatal(err)
			}
			want := `"receiver":"stored"`
			if point == "before-clear" {
				want = `"receiver":"refused_repeat"`
			}
			got := files(t, dir)[filepath.Join(dir, resultFile)]
			_, after, _ := strings.Cut(got, `kill= `) // the run after the kill
			first, _, _ := strings.Cut(after, `"event":"sending"`)
			if !strings.Contains(first, want) {
				t.Errorf("%v %s: want %s after the restart:\n%s", options, point, want, got)
			}
		}
	}
}

// A kill during an upload: the next run sends the same file again with the same id.
func TestKillDuringAnUpload(t *testing.T) {
	dir := t.TempDir()
	args := []string{"-dry", "-state", dir, "-files", "-every", "0"}
	killed(t, "SPIKE_ARGS="+strings.Join(append(args, "-kill", "during-upload"), "\n"))
	before := files(t, dir)[filepath.Join(dir, resultFile)]
	_, sending, found := strings.Cut(before, `"event":"sending","id":"`)
	id, _, _ := strings.Cut(sending, `"`)
	if !found || strings.Contains(before, `"event":"sent"`) {
		t.Fatalf("after the kill:\n%s", before)
	}
	if err := run(context.Background(), []string{"-dry", "-state", dir}); err != nil {
		t.Fatal(err)
	}
	if got := files(t, dir)[filepath.Join(dir, resultFile)]; !strings.Contains(got, `"event":"sent","id":"`+id+`"`) {
		t.Errorf("after the restart:\n%s", got)
	}
}
