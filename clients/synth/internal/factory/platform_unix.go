//go:build !windows

package factory

import (
	"errors"
	"os"
	"syscall"
)

// openNoFollow opens a file for reading. It refuses a symbolic link.
func openNoFollow(path string) (*os.File, error) {
	return os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
}

// lockDirectory takes an exclusive lock. Closing the directory releases it.
func lockDirectory(dir *os.File) error {
	if syscall.Flock(int(dir.Fd()), syscall.LOCK_EX) != nil {
		return errors.New("cannot lock the synth configuration directory")
	}
	return nil
}
