package main

import (
	"fmt"
	"os"
	"reflect"
	"syscall"
	"testing"
	"time"
	"unsafe"

	"golang.org/x/term"
)

// terminal opens a pseudo-terminal: what a person types, and the program's end.
func terminal(t *testing.T) (*os.File, *os.File) {
	t.Helper()
	keys, err := os.OpenFile("/dev/ptmx", os.O_RDWR, 0)
	if err != nil {
		t.Skip("no pseudo-terminal here")
	}
	var unlock, number int32
	for request, value := range map[uintptr]*int32{syscall.TIOCSPTLCK: &unlock, syscall.TIOCGPTN: &number} {
		if _, _, errno := syscall.Syscall(syscall.SYS_IOCTL, keys.Fd(), request, uintptr(unsafe.Pointer(value))); errno != 0 {
			t.Fatal(errno)
		}
	}
	fd, err := syscall.Open(fmt.Sprintf("/dev/pts/%d", number), syscall.O_RDWR|syscall.O_NOCTTY, 0)
	if err != nil {
		t.Fatal(err)
	}
	tty := os.NewFile(uintptr(fd), "pty")
	t.Cleanup(func() { tty.Close() })
	t.Cleanup(func() { keys.Close() }) // runs first, and ends a read that is still waiting
	return keys, tty
}

func state(t *testing.T, tty *os.File) *term.State {
	t.Helper()
	s, err := term.GetState(int(tty.Fd()))
	if err != nil {
		t.Fatal(err)
	}
	return s
}

func TestHiddenReadLeavesTheTerminalAsItWas(t *testing.T) {
	typing := func(text string) func(*os.File) { return func(keys *os.File) { keys.WriteString(text) } }
	for name, tc := range map[string]struct {
		act  func(keys *os.File)
		want string
		ok   bool
	}{
		"a typed line":            {typing("typed\r"), "typed", true},
		"editing keys":            {typing("oops\x15tx\x7fyped\r"), "typed", true},
		"an interrupt":            {func(*os.File) { syscall.Kill(os.Getpid(), syscall.SIGINT) }, "", false},
		"a typed Ctrl+C":          {typing("ty\x03"), "", false},
		"Ctrl+D on an empty line": {typing("\x04"), "", false},
	} {
		t.Run(name, func(t *testing.T) {
			keys, tty := terminal(t)
			before, fd := state(t, tty), int(tty.Fd())
			go func() {
				// Act only after echo is off, when the interrupt is caught.
				for range 500 {
					if now, _ := term.GetState(fd); !reflect.DeepEqual(now, before) {
						tc.act(keys)
						return
					}
					time.Sleep(10 * time.Millisecond)
				}
				keys.WriteString("echo stayed on\n")
			}()
			typed, err := readWithoutEcho(tty)
			if typed != tc.want || (err == nil) != tc.ok {
				t.Errorf("read %q, error %v", typed, err)
			}
			if !reflect.DeepEqual(state(t, tty), before) {
				t.Error("the terminal was not restored")
			}
		})
	}
}

// The reader goroutine can start at any time, also after an interrupt has ended
// the read. Echo must be off before it exists, and it must leave the terminal alone.
func TestALateReaderCannotLeaveEchoOff(t *testing.T) {
	keys, tty := terminal(t)
	before := state(t, tty)
	start := startReader
	t.Cleanup(func() { startReader = start })
	release, done := make(chan struct{}), make(chan struct{})
	startReader = func(read func()) {
		if reflect.DeepEqual(state(t, tty), before) {
			t.Error("echo was still on when the reader started")
		}
		syscall.Kill(os.Getpid(), syscall.SIGINT)
		go func() {
			defer close(done)
			<-release // the reader starts after the terminal is restored
			read()
		}()
	}
	if _, err := readWithoutEcho(tty); err == nil {
		t.Error("the interrupt did not end the read")
	}
	if !reflect.DeepEqual(state(t, tty), before) {
		t.Error("the terminal was not restored")
	}
	close(release)
	for range 20 { // the reader now runs with nobody waiting for it
		time.Sleep(5 * time.Millisecond)
		if !reflect.DeepEqual(state(t, tty), before) {
			t.Fatal("the late reader changed the terminal")
		}
	}
	keys.WriteString("\n")
	<-done
	if !reflect.DeepEqual(state(t, tty), before) {
		t.Error("the late reader changed the terminal")
	}
}
