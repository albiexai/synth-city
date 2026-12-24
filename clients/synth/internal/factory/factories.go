package factory

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
)

type KnownFactory struct {
	Origin   string `json:"origin"`
	Name     string `json:"display_name"`
	ID       string `json:"instance_id"`
	SignedIn bool   `json:"-"`
	// Detect a new sign-in between display and confirmation.
	sessionHash [sha256.Size]byte
}

var (
	badAddress  = errors.New("Enter an HTTPS origin or a loopback HTTP origin without credentials, path, query or fragment.")
	badList     = errors.New("Cannot use factories.json. Check the file contents and set permissions to 0600.")
	listChanged = errors.New("The factory list changed. Select the factory again.")
	noStorage   = errors.New("Synth cannot save sign-ins or factories on Windows.")
	address     = regexp.MustCompile(`(?i)^https?://([a-z0-9.-]+|\[[0-9a-f:.]+\])(:[0-9]+)?/?$`)
	dnsLabel    = regexp.MustCompile(`^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$`)
)

// Check the input before URL parsing can discard empty delimiters or escapes.
func parseAddress(raw string) (*url.URL, error) {
	raw = strings.TrimSpace(raw)
	if len(raw) > 280 || !address.MatchString(raw) {
		return nil, badAddress
	}
	u, err := url.Parse(raw)
	if err != nil {
		return nil, badAddress
	}
	host := strings.ToLower(u.Hostname())
	ip := net.ParseIP(host)
	if strings.HasPrefix(u.Host, "[") {
		if !strings.Contains(host, ":") || ip == nil {
			return nil, badAddress
		}
	} else if ip == nil {
		if len(host) > 253 || strings.Trim(host, "0123456789.") == "" {
			return nil, badAddress
		}
		for _, part := range strings.Split(host, ".") {
			if !dnsLabel.MatchString(part) {
				return nil, badAddress
			}
		}
	}
	if u.Scheme == "http" && host != "localhost" && !ip.IsLoopback() {
		return nil, badAddress
	}
	if port := u.Port(); port != "" {
		n, err := strconv.ParseUint(port, 10, 16)
		if err != nil || n == 0 {
			return nil, badAddress
		}
		u.Host = net.JoinHostPort(host, strconv.Itoa(int(n)))
	}
	return u, nil
}

// ProbeFactory sends only the public status request, even for a saved origin.
func ProbeFactory(ctx context.Context, raw string) (KnownFactory, error) {
	u, err := parseAddress(raw)
	if err != nil {
		return KnownFactory{}, err
	}
	c, err := New(originOf(u))
	if err != nil {
		return KnownFactory{}, badAddress
	}
	c.sessions = FileSessionStore("")
	body, err := c.get(ctx, statusPath, nil)
	if err != nil {
		return KnownFactory{}, errors.New("Cannot read factory sign-in status. Check the address and connection.")
	}
	var status struct {
		ID      string `json:"instance_id"`
		Enabled *bool  `json:"signin_enabled"`
	}
	if json.Unmarshal(body, &status) != nil || status.Enabled == nil || !instanceID.MatchString(status.ID) {
		return KnownFactory{}, errors.New("The factory did not report a valid identity.")
	}
	if !*status.Enabled && !net.ParseIP(u.Hostname()).IsLoopback() && !strings.EqualFold(u.Hostname(), "localhost") {
		return KnownFactory{}, errors.New("This factory has sign-in off.")
	}
	return KnownFactory{Origin: c.origin, Name: strings.ToLower(u.Hostname()), ID: strings.ToLower(status.ID)}, nil
}

func (f KnownFactory) Open(ctx context.Context) (*Client, error) {
	current, err := ProbeFactory(ctx, f.Origin)
	if err != nil {
		return nil, err
	}
	if current.ID != f.ID {
		return nil, errors.New("This address now points to a different factory.")
	}
	c, err := New(f.Origin)
	if err != nil {
		return nil, err
	}
	c.expectedID = f.ID
	// A public instance ID is only a hint. Check a stored session before
	// starting the board. An expired session can sign in again there.
	if _, _, err := c.Identity(ctx); err != nil && !errors.Is(err, ErrSignInNeeded) {
		return nil, errors.New("Cannot verify the saved factory identity.")
	}
	return c, nil
}

func factoryPath() string {
	if path := DefaultSessionPath(); path != "" {
		return filepath.Join(filepath.Dir(path), "factories.json")
	}
	return ""
}

func readFactories(path string) ([]KnownFactory, error) {
	if path == "" {
		return nil, nil
	}
	f, err := openNoFollow(path)
	if errors.Is(err, os.ErrNotExist) {
		return nil, nil
	}
	if errors.Is(err, noStorage) {
		return nil, err
	}
	if err != nil {
		return nil, badList
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil || !info.Mode().IsRegular() || info.Mode().Perm()&0077 != 0 || info.Size() > 1<<20 {
		return nil, badList
	}
	var list []KnownFactory
	dec := json.NewDecoder(f)
	dec.DisallowUnknownFields()
	if dec.Decode(&list) != nil || list == nil || dec.Decode(new(any)) != io.EOF {
		return nil, badList
	}
	seen := map[string]bool{}
	for _, v := range list {
		u, err := parseAddress(v.Origin)
		if err != nil || originOf(u) != v.Origin || seen[v.Origin] || !instanceID.MatchString(v.ID) || strings.ToLower(v.ID) != v.ID || v.Name == "" || len(v.Name) > 512 || Plain(v.Name) != v.Name {
			return nil, badList
		}
		seen[v.Origin] = true
	}
	return list, nil
}

// KnownFactories reads local state only. No session value enters a picker row.
func KnownFactories() ([]KnownFactory, error) {
	list, err := readFactories(factoryPath())
	if err != nil || len(list) == 0 {
		return list, err
	}
	sessions, err := (&fileStore{path: DefaultSessionPath()}).read()
	if err != nil {
		return nil, err
	}
	for i, v := range list {
		list[i].SignedIn = sessions[v.Origin] != ""
		if list[i].SignedIn {
			list[i].sessionHash = sha256.Sum256([]byte(sessions[v.Origin]))
		} else {
			u, _ := url.Parse(v.Origin)
			list[i].Name = u.Hostname()
		}
	}
	return list, nil
}

func editFactories(edit func(*[]KnownFactory) error) error {
	path := factoryPath()
	return withConfigLock(path, func() error {
		list, err := readFactories(path)
		if err != nil {
			return err
		}
		if err = edit(&list); err != nil {
			return err
		}
		body, err := json.Marshal(list)
		if err != nil || len(body) > 1<<20 {
			return badList
		}
		return writePrivate(path, body)
	})
}

// PreviousAddress identifies a possible move, never a source of credentials.
func (f KnownFactory) PreviousAddress(list []KnownFactory) *KnownFactory {
	for _, v := range list {
		if v.ID == f.ID && v.Origin != f.Origin {
			return &v
		}
	}
	return nil
}

func deleteLocal(origin string) error {
	return (&fileStore{path: DefaultSessionPath()}).replace(func(sessions map[string]string) { delete(sessions, origin) })
}

func (f KnownFactory) Add(previous *KnownFactory) error {
	return editFactories(func(list *[]KnownFactory) error {
		for _, v := range *list {
			if v.Origin == f.Origin {
				return errors.New("This address is already in Factories.")
			}
		}
		old := f.PreviousAddress(*list)
		if old != nil {
			if previous == nil || old.Origin != previous.Origin {
				return listChanged
			}
			if err := deleteLocal(f.Origin); err != nil {
				return err
			}
		} else if previous != nil {
			return listChanged
		}
		*list = append(*list, f)
		return nil
	})
}

// Remove attempts sign-out before local removal. A remote failure is a warning.
// Never hold the configuration lock while waiting for the controller.
func (f KnownFactory) Remove(ctx context.Context) (signOutFailed bool, err error) {
	list, err := readFactories(factoryPath())
	if err != nil {
		return false, err
	}
	i := slices.IndexFunc(list, func(v KnownFactory) bool { return v.Origin == f.Origin && v.ID == f.ID })
	if i < 0 {
		return false, listChanged
	}
	selected := list[i]
	store := FileSessionStore(DefaultSessionPath())
	session, found, err := store.Load(f.Origin)
	if err != nil {
		return false, err
	}
	if found != f.SignedIn || (found && (selected.Name != f.Name || sha256.Sum256([]byte(session)) != f.sessionHash)) {
		return false, listChanged
	}
	if found {
		c, err := New(f.Origin)
		signOutFailed = err != nil || c.signOutSession(ctx, session) != nil
	}
	err = editFactories(func(rows *[]KnownFactory) error {
		i := slices.Index(*rows, selected)
		if i < 0 {
			return listChanged
		}
		current, _, err := store.Load(f.Origin)
		if err != nil {
			return err
		}
		if current != session {
			return listChanged
		}
		if found {
			if err := deleteLocal(f.Origin); err != nil {
				return err
			}
		}
		*rows = slices.Delete(*rows, i, i+1)
		return nil
	})
	return signOutFailed, err
}

func (c *Client) rememberName(name string) {
	if name == "" || len(name) > 512 {
		return
	}
	// An optional label must never prevent sign-in or recreate a removed entry.
	_ = editFactories(func(list *[]KnownFactory) error {
		for i, v := range *list {
			if v.Origin == c.origin && v.ID == c.expectedID && v.Name != name {
				(*list)[i].Name = name
				return nil
			}
		}
		return listChanged
	})
}
