package wa

import (
	"context"
	"io"
	"net"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"

	"synth.local/whatsapp/internal/logx"
)

// openFile opens a real session file. Opening connects to nothing.
func openFile(t *testing.T, path string) *session {
	t.Helper()
	opened, err := Open(context.Background(), path, logx.New(io.Discard))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = opened.Close() })
	return opened.(*session)
}

func checkQuiet(t *testing.T, client *whatsmeow.Client) {
	t.Helper()
	for name, ok := range map[string]bool{
		"ManualHistorySyncDownload on":   client.ManualHistorySyncDownload,
		"SynchronousAck on":              client.SynchronousAck,
		"EnableDecryptedEventBuffer off": !client.EnableDecryptedEventBuffer,
		"UseRetryMessageStore off":       !client.UseRetryMessageStore,
		"EnableAutoReconnect off":        !client.EnableAutoReconnect,
		"DisableLoginAutoReconnect on":   client.DisableLoginAutoReconnect,
	} {
		if !ok {
			t.Errorf("want %s", name)
		}
	}
}

func TestHistoryOptionsAreOff(t *testing.T) {
	// Every option starts at the wrong value.
	client := &whatsmeow.Client{EnableDecryptedEventBuffer: true, UseRetryMessageStore: true, EnableAutoReconnect: true}
	quiet(client)
	checkQuiet(t, client)

	checkQuiet(t, openFile(t, filepath.Join(t.TempDir(), "session.db")).client)
}

// The events go through the real client, which has no socket.
func TestLibraryEventsReachTheSession(t *testing.T) {
	s := openFile(t, filepath.Join(t.TempDir(), "session.db"))
	send := s.client.DangerousInternals().DispatchEvent
	send(&events.Connected{})
	if s.State() != Disconnected {
		t.Fatalf("state %s without a socket", s.State())
	}
	send(&events.TemporaryBan{})
	if s.State() != Banned {
		t.Fatalf("state %s after a ban", s.State())
	}
}

func TestUnlinkedSessionDoesNotConnect(t *testing.T) {
	s := openFile(t, filepath.Join(t.TempDir(), "session.db"))
	s.dial = func(context.Context) error { t.Error("an unlinked session dialled"); return nil }
	if err := s.Connect(context.Background()); s.Linked() || err != ErrNotLinked || s.State() != LoggedOut {
		t.Fatalf("linked %v, Connect %v, state %s", s.Linked(), err, s.State())
	}
}

// Logout asks WhatsApp. Without a connection it fails, so unlink keeps the files.
func TestLogoutNeedsAConnection(t *testing.T) {
	s := openFile(t, filepath.Join(t.TempDir(), "session.db"))
	// A made-up link, so that the library takes it for a linked device.
	s.client.Store.ID = &types.JID{User: "1000", Server: types.DefaultUserServer}
	if err := s.Logout(context.Background()); err == nil || !s.Linked() {
		t.Fatalf("Logout = %v, linked %v", err, s.Linked())
	}
}

// A port on this host stands in for WhatsApp. It takes the TCP connection and
// never answers the WebSocket request.
func TestDialThatGetsNoAnswerEnds(t *testing.T) {
	before := dialLimit
	t.Cleanup(func() { dialLimit = before })
	dialLimit = 200 * time.Millisecond
	silent, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = silent.Close() })

	// The library has one HTTP client for a linked device and one for the QR link.
	for name, attempt := range map[string]func(context.Context, *session) error{
		"linked": func(ctx context.Context, s *session) error {
			// A made-up link, so that the library takes it for a linked device.
			s.client.Store.ID = &types.JID{User: "1000", Server: types.DefaultUserServer}
			return s.Connect(ctx)
		},
		"QR link": func(ctx context.Context, s *session) error { return s.Scan(ctx, func(string) {}) },
	} {
		t.Run(name, func(t *testing.T) {
			s := openFile(t, filepath.Join(t.TempDir(), "session.db"))
			// The library takes the local address from here. Without it the dial
			// would go to WhatsApp.
			s.client.MessengerConfig = &whatsmeow.MessengerConfig{WebsocketURL: "ws://" + silent.Addr().String()}
			// The cleanup ends a dial that hangs, so that Close can run.
			ctx, stop := context.WithCancel(context.Background())
			t.Cleanup(stop)
			ended := make(chan error, 1)
			go func() { ended <- attempt(ctx, s) }()
			select {
			case err := <-ended:
				if err != ErrNotReached || s.State() != Disconnected {
					t.Fatalf("error %v, state %s", err, s.State())
				}
			case <-time.After(5 * time.Second):
				t.Fatal("the dial did not end")
			}
		})
	}
}

// A library client with no socket notes that a disconnect was asked for.
func TestDisconnectReachesTheLibrary(t *testing.T) {
	s := openFile(t, filepath.Join(t.TempDir(), "session.db"))
	library := s.client.DangerousInternals()
	if library.IsExpectedDisconnect() {
		t.Fatal("a new client already expects a disconnect")
	}
	s.Disconnect()
	if !library.IsExpectedDisconnect() {
		t.Fatal("Disconnect did not reach the library")
	}
}

func TestDamagedSessionIsRefused(t *testing.T) {
	// A good file, then zeros over its last page: a table that opening does not
	// read. Only the check of the whole file finds this.
	damagedPage := func(t *testing.T, path string) {
		openFile(t, path).Close()
		data, err := os.ReadFile(path)
		if err != nil {
			t.Fatal(err)
		}
		size := int(data[16])<<8 | int(data[17])
		clear(data[len(data)-size:])
		if err := os.WriteFile(path, data, 0o600); err != nil {
			t.Fatal(err)
		}
	}
	notADatabase := func(t *testing.T, path string) {
		if err := os.WriteFile(path, []byte(strings.Repeat("not a database ", 100)), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	for name, damage := range map[string]func(*testing.T, string){"page": damagedPage, "file": notADatabase} {
		t.Run(name, func(t *testing.T) {
			path := filepath.Join(t.TempDir(), "session.db")
			damage(t, path)
			opened, err := Open(context.Background(), path, logx.New(io.Discard))
			if err == nil {
				opened.Close()
				t.Fatal("a damaged session was reported as ready")
			}
			if want := "the session file " + path + " is damaged or cannot be read"; err.Error() != want {
				t.Fatalf("error %q, want %q", err, want)
			}
		})
	}
}
