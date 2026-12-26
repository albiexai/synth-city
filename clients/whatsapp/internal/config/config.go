// Package config finds the connector's state folder and refuses one that
// another user could read or change. The folder holds the factory token and the
// session, and the session gives access to the whole WhatsApp account.
package config

import (
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"syscall"
)

const folderName = "synth-whatsapp"

// The lock file.
const lockName = "lock"

// Files are the state files that Check looks at.
var Files = []string{"config.json", "token", "session.db", "connector.db", lockName}

// Dir returns the state folder: STATE_DIRECTORY, else the folder below
// XDG_STATE_HOME, else the folder below the home folder.
func Dir(getenv func(string) string, home string) (string, error) {
	if dir := getenv("STATE_DIRECTORY"); dir != "" {
		if !filepath.IsAbs(dir) {
			return "", errors.New("STATE_DIRECTORY must be an absolute path")
		}
		return filepath.Clean(dir), nil
	}
	// The XDG specification says to ignore a relative path.
	if base := getenv("XDG_STATE_HOME"); filepath.IsAbs(base) {
		return filepath.Join(base, folderName), nil
	}
	if !filepath.IsAbs(home) {
		return "", errors.New("the home folder is not known")
	}
	return filepath.Join(home, ".local", "state", folderName), nil
}

// Prepare makes a missing state folder with mode 0700, and then checks it.
func Prepare(dir string, uid int) error {
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	return Check(dir, uid)
}

// Check refuses a state folder or a state file that is a symbolic link, has the
// wrong type, has another owner than uid or is open to other users. A state
// file that does not exist yet passes.
func Check(dir string, uid int) error {
	// A trailing slash would make Lstat follow a link.
	dir = filepath.Clean(dir)
	if err := private(dir, uid, fs.ModeDir); err != nil {
		return err
	}
	for _, name := range Files {
		err := private(filepath.Join(dir, name), uid, 0)
		if err != nil && !errors.Is(err, fs.ErrNotExist) {
			return err
		}
	}
	return nil
}

// Settings is what setup writes to config.json.
type Settings struct {
	Factory   string `json:"factory"`
	OwnNumber bool   `json:"own_number"`
}

// writeFile is os.WriteFile. Tests make it fail.
var writeFile = os.WriteFile

// Save writes the settings and the factory token to a checked state folder. The
// old token goes first: after a failed save it cannot go to the new address.
func Save(dir string, settings Settings, token string) error {
	data, err := json.Marshal(settings)
	if err != nil {
		return err
	}
	tokenFile := filepath.Join(dir, "token")
	if err := os.Remove(tokenFile); err != nil && !errors.Is(err, fs.ErrNotExist) {
		return err
	}
	if err := writeFile(filepath.Join(dir, "config.json"), append(data, '\n'), 0o600); err != nil {
		return err
	}
	return writeFile(tokenFile, []byte(token), 0o600)
}

// made are the files that the connector and its database make. The lock file
// stays: see Lock.
var made = []string{"config.json", "token", "session.db", "session.db-journal", "connector.db", "connector.db-journal"}

// Remove deletes the connector's files from a state folder, by name. It follows
// no link and leaves every other file.
func Remove(dir string) error {
	var failed []error
	for _, name := range made {
		if err := os.Remove(filepath.Join(dir, name)); err != nil && !errors.Is(err, fs.ErrNotExist) {
			failed = append(failed, err)
		}
	}
	return errors.Join(failed...)
}

// ErrLocked says that another process holds the lock of the state folder.
var ErrLocked = errors.New("another synth-whatsapp uses this state folder; stop the service first")

// Lock takes the lock of a checked state folder, so that one process at a time
// uses its account. The lock ends with release or with the process. The file
// stays: a second process could lock a new file while the first holds the old.
func Lock(dir string) (release func(), err error) {
	file, err := os.OpenFile(filepath.Join(dir, lockName), os.O_RDWR|os.O_CREATE, 0o600)
	if err != nil {
		return nil, err
	}
	if err := syscall.Flock(int(file.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		_ = file.Close()
		if errors.Is(err, syscall.EWOULDBLOCK) {
			return nil, ErrLocked
		}
		return nil, fmt.Errorf("lock the state folder %s: %w", dir, err)
	}
	return func() { _ = file.Close() }, nil
}

// private checks one path. kind is fs.ModeDir for a folder and 0 for a file.
func private(path string, uid int, kind fs.FileMode) error {
	info, err := os.Lstat(path)
	if err != nil {
		return err
	}
	if info.Mode()&fs.ModeSymlink != 0 {
		return fmt.Errorf("%s is a symbolic link", path)
	}
	if info.Mode().Type() != kind {
		return fmt.Errorf("%s has the wrong type", path)
	}
	if stat, ok := info.Sys().(*syscall.Stat_t); !ok || int(stat.Uid) != uid {
		return fmt.Errorf("%s belongs to another user", path)
	}
	widest := fs.FileMode(0o600)
	if kind == fs.ModeDir {
		widest = 0o700
	}
	if mode := info.Mode().Perm(); mode&^widest != 0 {
		return fmt.Errorf("%s has mode %04o; use %04o", path, mode, widest)
	}
	return nil
}
