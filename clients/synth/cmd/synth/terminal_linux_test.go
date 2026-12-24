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
func terminal(t *testing.T) (*os.File, int) {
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
	t.Cleanup(func() { syscall.Close(fd) })
	t.Cleanup(func() { keys.Close() }) // runs first, and ends a read that is still waiting
	return keys, fd
}

func TestHiddenReadLeavesTheTerminalAsItWas(t *testing.T) {
	for name, tc := range map[string]struct {
		act  func(keys *os.File)
		want string
		ok   bool
	}{
		"a typed line": {func(keys *os.File) { keys.WriteString("typed\n") }, "typed", true},
		"an interrupt": {func(*os.File) { syscall.Kill(os.Getpid(), syscall.SIGINT) }, "", false},
	} {
		t.Run(name, func(t *testing.T) {
			keys, fd := terminal(t)
			before, err := term.GetState(fd)
			if err != nil {
				t.Fatal(err)
			}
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
			typed, err := readWithoutEcho(fd)
			if typed != tc.want || (err == nil) != tc.ok {
				t.Errorf("read %q, error %v", typed, err)
			}
			if after, _ := term.GetState(fd); !reflect.DeepEqual(after, before) {
				t.Error("the terminal was not restored")
			}
		})
	}
}
