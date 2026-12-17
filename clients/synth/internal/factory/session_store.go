package factory

import (
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"net"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
)

// ErrSessionFile marks a session file the client refuses to read or replace.
// Its message names the file and never holds a session value.
var ErrSessionFile = errors.New("session file refused")

// SessionStore keeps one user session for each controller origin. A session
// is a secret: no method and no error message may print it.
type SessionStore interface {
	Load(origin string) (session string, found bool, err error)
	Save(origin, session string) error
	Delete(origin string) error
	// DeleteIf deletes the origin's session only if it still equals session, in
	// one step. It says whether it deleted. A newer session is never lost.
	DeleteIf(origin, session string) (bool, error)
}

// originOf names the destination a session belongs to: scheme, host and port,
// with the default port written out.
func originOf(u *url.URL) string {
	scheme := strings.ToLower(u.Scheme)
	port := u.Port()
	if port == "" {
		port = map[string]string{"http": "80", "https": "443"}[scheme]
	}
	return scheme + "://" + net.JoinHostPort(strings.ToLower(u.Hostname()), port)
}

// DefaultSessionPath is $XDG_CONFIG_HOME/synth/sessions.json, or
// ~/.config/synth/sessions.json. It is empty when no home directory is known.
func DefaultSessionPath() string {
	if dir := os.Getenv("XDG_CONFIG_HOME"); filepath.IsAbs(dir) {
		return filepath.Join(dir, "synth", "sessions.json")
	}
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		return ""
	}
	return filepath.Join(home, ".config", "synth", "sessions.json")
}

type fileStore struct {
	path string
	mu   sync.Mutex
}

// FileSessionStore keeps sessions in one JSON file with mode 0600. It refuses
// a file that other users can read or write.
func FileSessionStore(path string) SessionStore { return &fileStore{path: path} }

type sessionFile struct {
	Sessions map[string]string `json:"sessions"`
}

func (s *fileStore) refuse(reason string) error {
	return fmt.Errorf("%w: %s %s", ErrSessionFile, s.path, reason)
}

func (s *fileStore) read() (map[string]string, error) {
	if s.path == "" {
		return map[string]string{}, nil
	}
	f, err := os.Open(s.path)
	if errors.Is(err, fs.ErrNotExist) {
		return map[string]string{}, nil
	}
	if err != nil {
		return nil, s.refuse("cannot be opened")
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil || !info.Mode().IsRegular() {
		return nil, s.refuse("is not a regular file")
	}
	if info.Mode().Perm()&0o077 != 0 {
		return nil, s.refuse("can be read by other users; run chmod 600 on it")
	}
	var data sessionFile
	if err := json.NewDecoder(f).Decode(&data); err != nil {
		return nil, s.refuse("is not valid; delete it and sign in again")
	}
	if data.Sessions == nil {
		data.Sessions = map[string]string{}
	}
	return data.Sessions, nil
}

func (s *fileStore) Load(origin string) (string, bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	sessions, err := s.read()
	if err != nil {
		return "", false, err
	}
	session, found := sessions[origin]
	return session, found && session != "", nil
}

func (s *fileStore) Save(origin, session string) error {
	if origin == "" || session == "" {
		return errors.New("session and origin must not be empty")
	}
	return s.update(func(sessions map[string]string) { sessions[origin] = session })
}

func (s *fileStore) Delete(origin string) error {
	return s.update(func(sessions map[string]string) { delete(sessions, origin) })
}

func (s *fileStore) DeleteIf(origin, session string) (deleted bool, err error) {
	err = s.update(func(sessions map[string]string) {
		if deleted = sessions[origin] == session; deleted {
			delete(sessions, origin)
		}
	})
	return deleted && err == nil, err
}

// update replaces the file in one step. A refused file is never overwritten.
func (s *fileStore) update(change func(map[string]string)) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.path == "" {
		return errors.New("no home directory for the session file; set XDG_CONFIG_HOME")
	}
	return withConfigLock(s.path, func() error { return s.replace(change) })
}

// Lock the directory because atomic replacement changes the file's inode.
// Both stores use this lock, including separate processes.
func withConfigLock(path string, update func() error) error {
	dir := filepath.Dir(path)
	if path == "" || os.MkdirAll(dir, 0o700) != nil {
		return errors.New("cannot create the synth configuration directory")
	}
	f, err := os.Open(dir)
	if err != nil {
		return errors.New("cannot open the synth configuration directory")
	}
	defer f.Close()
	if syscall.Flock(int(f.Fd()), syscall.LOCK_EX) != nil {
		return errors.New("cannot lock the synth configuration directory")
	}
	return update()
}

func (s *fileStore) replace(change func(map[string]string)) error {
	sessions, err := s.read()
	if err != nil {
		return err
	}
	change(sessions)
	body, err := json.Marshal(sessionFile{Sessions: sessions})
	if err != nil {
		return errors.New("cannot encode the session file")
	}
	return writePrivate(s.path, body)
}

func writePrivate(path string, body []byte) error {
	tmp, err := os.CreateTemp(filepath.Dir(path), "."+filepath.Base(path)+"-*")
	if err != nil {
		return errors.New("cannot write the private configuration file")
	}
	defer os.Remove(tmp.Name())
	if _, err := tmp.Write(body); err != nil {
		tmp.Close()
		return errors.New("cannot write the private configuration file")
	}
	if err := tmp.Close(); err != nil || os.Rename(tmp.Name(), path) != nil {
		return errors.New("cannot write the private configuration file")
	}
	return nil
}
