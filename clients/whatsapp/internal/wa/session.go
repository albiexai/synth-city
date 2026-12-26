// Package wa keeps the WhatsApp library behind a small interface. The names of
// the library's options and events come from the source of the pinned version.
// The trial has not confirmed them.
package wa

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"net/http"
	"sync"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/store/sqlstore"
	waLog "go.mau.fi/whatsmeow/util/log"

	"synth.local/whatsapp/internal/logx"
	"synth.local/whatsapp/internal/store"
)

// Session is the WhatsApp link of one account. Tests of its users use a fake.
type Session interface {
	// Linked says whether the session file holds a link to a phone.
	Linked() bool
	// Connect starts to connect. ctx lasts as long as the connection does.
	// Without a link, the state becomes logged_out.
	Connect(ctx context.Context) error
	// Scan links a session that has no link, by QR code. show gets each code.
	Scan(ctx context.Context, show func(code string)) error
	// Logout removes the link at WhatsApp, then from the session file. Call it
	// on a connected session. Its error quotes the library: do not show it.
	Logout(ctx context.Context) error
	// Disconnect closes the connection and keeps the link.
	Disconnect()
	// State is the state now.
	State() State
	// Changes gets a signal after a change of the state. Then read State.
	Changes() <-chan struct{}
	// Close disconnects and closes the session file.
	Close() error
}

// The errors of Connect.
var (
	ErrNotLinked  = errors.New("WhatsApp is not linked")
	ErrNotReached = errors.New("WhatsApp is not reached")
	ErrFinal      = errors.New("the WhatsApp session cannot connect again")
)

type session struct {
	client  *whatsmeow.Client
	db      *sql.DB
	mu      sync.Mutex
	state   State
	changed chan struct{}

	// The calls of the library. Tests replace them.
	linked func() bool
	online func() bool // has a socket
	dial   func(context.Context) error
	hangUp func()
	codes  func(context.Context) (<-chan whatsmeow.QRChannelItem, error)
	logout func(context.Context) error
	now    func() time.Time
}

func newSession() *session {
	return &session{state: Disconnected, changed: make(chan struct{}, 1), now: time.Now}
}

// dialLimit ends a dial that gets no answer. The library has no limit for the
// answer to the WebSocket request, so Connect might never return. The limit is
// for the dial only, and a connection lives longer. Tests shorten it.
var dialLimit = 30 * time.Second

// Open opens the session file at the absolute path, and makes a missing one. It
// connects to nothing.
func Open(ctx context.Context, path string, log *logx.Log) (Session, error) {
	db, err := store.Open(path)
	if err != nil {
		return nil, err
	}
	s, err := open(ctx, db, libraryLog{log.Library()})
	if err != nil {
		_ = db.Close()
		// The cause can quote the content of the file, so it is left out.
		return nil, fmt.Errorf("the session file %s is damaged or cannot be read", path)
	}
	return s, nil
}

func open(ctx context.Context, db *sql.DB, log waLog.Logger) (*session, error) {
	// store.Open reads nothing. This is the first read of the file.
	var check string
	if err := db.QueryRowContext(ctx, "PRAGMA quick_check").Scan(&check); err != nil {
		return nil, err
	}
	if check != "ok" {
		return nil, errors.New("the check of the file failed")
	}
	box := sqlstore.NewWithDB(db, "sqlite3", log)
	if err := box.Upgrade(ctx); err != nil {
		return nil, err
	}
	device, err := box.GetFirstDevice(ctx)
	if err != nil {
		return nil, err
	}
	client := whatsmeow.NewClient(device, log)
	quiet(client)
	// The library has one client for a linked device and one for the QR link.
	limited := &http.Client{
		Transport: http.DefaultTransport.(*http.Transport).Clone(),
		Timeout:   dialLimit,
	}
	client.SetWebsocketHTTPClient(limited)
	client.SetPreLoginHTTPClient(limited)
	s := newSession()
	s.client, s.db = client, db
	s.linked = func() bool { return client.Store.ID != nil }
	s.dial, s.hangUp = client.ConnectContext, client.Disconnect
	s.online, s.codes = client.IsConnected, client.GetQRChannel
	s.logout = client.Logout
	client.AddEventHandlerWithSuccessStatus(s.handle)
	return s, nil
}

// quiet keeps history off, leaves the library's message stores off and leaves
// the reconnect to the connector, which has its own waiting times.
func quiet(client *whatsmeow.Client) {
	client.ManualHistorySyncDownload = true   // no history download
	client.SynchronousAck = true              // the receipt waits for the handler
	client.EnableDecryptedEventBuffer = false // no store of received messages
	client.UseRetryMessageStore = false       // no store of sent messages
	client.EnableAutoReconnect = false
	// Without this the library still reconnects when the server asks for a
	// restart, and it sends no event if that attempt fails.
	client.DisableLoginAutoReconnect = true
}

func (s *session) Linked() bool { return s.linked() }

func (s *session) Connect(ctx context.Context) error {
	if !s.linked() {
		s.set(LoggedOut)
		return ErrNotLinked
	}
	if s.State().Final() {
		return ErrFinal
	}
	s.hangUp() // a socket can be left, for example after a restart request
	s.set(Connecting)
	if err := s.dial(ctx); err != nil {
		s.set(Disconnected)
		return ErrNotReached
	}
	return nil
}

func (s *session) Logout(ctx context.Context) error { return s.logout(ctx) }

func (s *session) Disconnect() {
	s.hangUp()
	s.set(Disconnected)
}

func (s *session) State() State {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.state
}

func (s *session) Changes() <-chan struct{} { return s.changed }

// set changes the state. A final state stays.
func (s *session) set(state State) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.state.Final() || s.state == state {
		return
	}
	s.state = state
	select {
	case s.changed <- struct{}{}:
	default: // a signal already waits
	}
}

func (s *session) Close() error {
	s.hangUp()
	return s.db.Close()
}

// libraryLog gives the library the connector's log, which drops its texts.
type libraryLog struct{ logx.Library }

func (l libraryLog) Sub(string) waLog.Logger { return l }
