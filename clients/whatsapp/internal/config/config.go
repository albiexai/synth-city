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

// Saved says that a checked state folder has complete settings.
func Saved(dir string) bool {
	var settings Settings
	data, err := os.ReadFile(filepath.Join(dir, "config.json"))
	return err == nil && json.Unmarshal(data, &settings) == nil && settings.Factory != ""
}

// A new token waits under this name until it takes the place of the old one.
const newTokenName = "token.new"

// syncFile is (*os.File).Sync. Tests make it fail.
var syncFile = (*os.File).Sync

// ReplaceToken puts a new token in a checked state folder in one step: after a
// failed write or a crash the file has the old token or the new one, complete.
// The caller holds the lock of the folder.
func ReplaceToken(dir, token string) error {
	name, next := filepath.Join(dir, "token"), filepath.Join(dir, newTokenName)
	// The new file keeps the mode of the old one. Its owner is the same user:
	// Check refuses a file of another one.
	mode := fs.FileMode(0o600)
	info, err := os.Lstat(name)
	if err == nil {
		mode = info.Mode().Perm()
	} else if !errors.Is(err, fs.ErrNotExist) {
		return fmt.Errorf("the old token stays: %w", err)
	}
	// An interrupted run can leave a file behind.
	if err := os.Remove(next); err != nil && !errors.Is(err, fs.ErrNotExist) {
		return fmt.Errorf("the old token stays: %w", err)
	}
	err = writeNew(next, token, mode)
	if err == nil {
		err = os.Rename(next, name)
	}
	if err != nil {
		_ = os.Remove(next)
		return fmt.Errorf("the old token stays: %w", err)
	}
	folder, err := os.Open(dir)
	if err == nil {
		err = errors.Join(syncFile(folder), folder.Close())
	}
	if err != nil {
		return fmt.Errorf("the new token is saved, but a crash can bring back the old one: %w", err)
	}
	return nil
}

// writeNew makes a file that is not there yet, and puts it on the disk.
func writeNew(path, text string, mode fs.FileMode) error {
	file, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o600)
	if err != nil {
		return err
	}
	_, err = file.WriteString(text)
	// Chmod, because the umask narrows the mode of a new file.
	return errors.Join(err, file.Chmod(mode), syncFile(file), file.Close())
}

// made are the files that the connector and its database make. The lock file
// stays: see Lock.
var made = []string{"config.json", "token", newTokenName, "session.db", "session.db-journal", "connector.db", "connector.db-journal"}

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
