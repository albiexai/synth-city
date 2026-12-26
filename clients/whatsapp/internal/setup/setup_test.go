package setup

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	"golang.org/x/sys/unix"

	"synth.local/whatsapp/internal/logx"
	"synth.local/whatsapp/internal/wa"
)

const fakeToken = "fake-token-zebra"

// phone is a simulated WhatsApp link.
type phone struct {
	linked  bool
	scanErr error
	links   bool          // Scan saves the link, also when it then fails
	becomes wa.State      // after Connect
	deleted chan struct{} // set: closed when a refused link is deleted

	state        wa.State
	scanned      bool
	closed       bool
	closedLinked bool // closed while the link was still there
}

func (p *phone) Linked() bool {
	select {
	case <-p.deleted:
		return false
	default:
		return p.linked
	}
}

func (p *phone) State() wa.State          { return p.state }
func (p *phone) Changes() <-chan struct{} { return nil }
func (p *phone) Disconnect()              {}
func (p *phone) Logout(context.Context) error {
	return errors.New("setup does not log out")
}
func (p *phone) Close() error { p.closed, p.closedLinked = true, p.Linked(); return nil }

func (p *phone) Connect(ctx context.Context) error {
	p.state = p.becomes
	if p.deleted != nil {
		// As the library: it deletes the link after its answer, with this context.
		go func() {
			time.Sleep(50 * time.Millisecond)
			if ctx.Err() == nil {
				close(p.deleted)
			}
		}()
	}
	return nil
}

func (p *phone) Scan(_ context.Context, show func(string)) error {
	p.scanned, p.linked = true, p.links
	show("fake-code")
	return p.scanErr
}

// screen is a pseudo-terminal: the test types on one side, setup has the other.
type screen struct {
	t             *testing.T
	master, slave *os.File
	mu            sync.Mutex
	shown         strings.Builder
}

func newScreen(t *testing.T) *screen {
	t.Helper()
	master, err := os.OpenFile("/dev/ptmx", os.O_RDWR|syscall.O_NOCTTY, 0)
	if err != nil {
		t.Fatal(err)
	}
	if err := unix.IoctlSetPointerInt(int(master.Fd()), unix.TIOCSPTLCK, 0); err != nil {
		t.Fatal(err)
	}
	number, err := unix.IoctlGetInt(int(master.Fd()), unix.TIOCGPTN)
	if err != nil {
		t.Fatal(err)
	}
	slave, err := os.OpenFile(fmt.Sprintf("/dev/pts/%d", number), os.O_RDWR|syscall.O_NOCTTY, 0)
	if err != nil {
		t.Fatal(err)
	}
	s := &screen{t: t, master: master, slave: slave}
	done := make(chan struct{})
	go func() {
		defer close(done)
		part := make([]byte, 4096)
		for {
			n, err := master.Read(part)
			s.mu.Lock()
			s.shown.Write(part[:n])
			s.mu.Unlock()
			if err != nil {
				return
			}
		}
	}()
	// A stopped setup leaves a read of the slave behind, which the Enter ends.
	// Then closing the slave ends the read of the master.
	t.Cleanup(func() { _, _ = master.WriteString("\n"); _ = slave.Close(); <-done; _ = master.Close() })
	return s
}

func (s *screen) text() string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.shown.String()
}

func (s *screen) until(what string, ok func() bool) {
	s.t.Helper()
	for end := time.Now().Add(5 * time.Second); !ok(); time.Sleep(time.Millisecond) {
		if time.Now().After(end) {
			s.t.Fatalf("no %s; the screen shows %q", what, s.text())
		}
	}
}

func (s *screen) echoes() bool {
	termios, err := unix.IoctlGetTermios(int(s.slave.Fd()), unix.TCGETS)
	if err != nil {
		s.t.Fatal(err)
	}
	return termios.Lflag&unix.ECHO != 0
}

// reply waits for the question and types the answer.
func (s *screen) reply(question, answer string) {
	s.t.Helper()
	s.until(question, func() bool { return strings.Contains(s.text(), question) })
	if _, err := s.master.WriteString(answer + "\n"); err != nil {
		s.t.Fatal(err)
	}
}

// run is one setup on a screen.
type run struct {
	*screen
	phone *phone
	dir   string
	log   strings.Builder
	stop  context.CancelFunc
	ended chan error
}

func start(t *testing.T, p *phone, own bool) (*run, string) {
	t.Helper()
	factory := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer "+fakeToken {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		fmt.Fprintf(w, `{"own_number":%t,"account_bound":false}`, own)
	}))
	t.Cleanup(factory.Close)
	ctx, stop := context.WithCancel(context.Background())
	t.Cleanup(stop)
	r := &run{screen: newScreen(t), phone: p, dir: t.TempDir(), stop: stop, ended: make(chan error, 1)}
	go func() {
		r.ended <- Run(ctx, Options{
			Dir: r.dir, Version: "test", Terminal: Terminal{In: r.slave, Out: r.slave}, Log: logx.New(&r.log),
			Open: func(context.Context) (wa.Session, error) { return p, nil },
		})
	}()
	return r, factory.URL
}

func (r *run) end() error {
	r.t.Helper()
	select {
	case err := <-r.ended:
		return err
	case <-time.After(5 * time.Second):
		r.t.Fatalf("setup did not end; the screen shows %q", r.text())
		return nil
	}
}

// token waits for the hidden prompt and types the token.
func (r *run) token() {
	r.t.Helper()
	r.until("hidden prompt", func() bool { return strings.Contains(r.text(), "token") && !r.echoes() })
	r.reply("token", fakeToken)
}

func (r *run) saved(name string) string {
	data, err := os.ReadFile(filepath.Join(r.dir, name))
	if errors.Is(err, os.ErrNotExist) {
		return ""
	}
	if info, _ := os.Stat(filepath.Join(r.dir, name)); err != nil || info.Mode().Perm() != 0o600 {
		r.t.Errorf("%s is not a private file: %v", name, err)
	}
	return string(data)
}

func TestSetupReadsTokenHidden(t *testing.T) {
	r, address := start(t, &phone{becomes: wa.Connected}, false)
	r.reply("Address of Synth City", address)
	r.token()
	if err := r.end(); err != nil {
		t.Fatal(err)
	}
	r.until("result", func() bool { return strings.Contains(r.text(), "WhatsApp is linked") })
	if strings.Contains(r.text(), "zebra") || strings.Contains(r.log.String(), "zebra") {
		t.Errorf("the token is shown: %q %q", r.text(), r.log.String())
	}
	if got := r.saved("token"); got != fakeToken {
		t.Errorf("token file %q", got)
	}
	if got, want := r.saved("config.json"), `{"factory":"`+address+`","own_number":false}`+"\n"; got != want {
		t.Errorf("config.json %q, want %q", got, want)
	}
	if !r.phone.scanned || !r.phone.closed || !r.echoes() {
		t.Errorf("scanned %v, closed %v, echo %v", r.phone.scanned, r.phone.closed, r.echoes())
	}
}

func TestOwnNumberNeedsATypedYes(t *testing.T) {
	for answer, want := range map[string]bool{"yes": true, "y": false, "": false} {
		t.Run("answer "+answer, func(t *testing.T) {
			r, address := start(t, &phone{becomes: wa.Connected}, true)
			r.reply("Address of Synth City", address)
			r.token()
			r.until("warning", func() bool { return strings.Contains(r.text(), "your whole WhatsApp account") })
			r.reply("Type yes", answer)
			err := r.end()
			if (err == nil) != want || r.phone.scanned != want || (r.saved("token") != "") != want {
				t.Fatalf("error %v, scanned %v, token saved %v", err, r.phone.scanned, r.saved("token") != "")
			}
			if got := r.saved("config.json"); strings.Contains(got, `"own_number":true`) != want {
				t.Errorf("config.json %q", got)
			}
		})
	}
}

func TestSetupThatFails(t *testing.T) {
	before := deleteLimit
	t.Cleanup(func() { deleteLimit = before })
	deleteLimit = time.Second
	for name, c := range map[string]struct {
		phone phone
		want  string
	}{
		"the code is not scanned": {phone{scanErr: wa.ErrNotScanned}, wa.ErrNotScanned.Error()},
		"stopped with the scan":   {phone{scanErr: context.Canceled, links: true}, "may be linked"},
		"WhatsApp bans":           {phone{becomes: wa.Banned}, "did not confirm it (banned)"},
		"the link is refused":     {phone{links: true, becomes: wa.LoggedOut, deleted: make(chan struct{})}, "refused the link; run setup again"},
		"the refused link stays":  {phone{links: true, becomes: wa.LoggedOut}, "delete session.db"},
	} {
		t.Run(name, func(t *testing.T) {
			p := c.phone
			r, address := start(t, &p, false)
			r.reply("Address of Synth City", address)
			r.token()
			if err := r.end(); err == nil || !strings.Contains(err.Error(), c.want) || !p.closed {
				t.Fatalf("error %v, closed %v", err, p.closed)
			}
			if p.deleted != nil && p.closedLinked {
				t.Error("closed before the refused link was deleted")
			}
		})
	}
	t.Run("refused token", func(t *testing.T) {
		r, address := start(t, &phone{}, false)
		r.reply("Address of Synth City", address)
		r.until("hidden prompt", func() bool { return !r.echoes() })
		r.reply("token", "wrong-token")
		if err := r.end(); err == nil || r.phone.scanned || r.saved("token")+r.saved("config.json") != "" {
			t.Fatalf("error %v, scanned %v", err, r.phone.scanned)
		}
	})
	t.Run("pasted line break", func(t *testing.T) {
		for _, text := range []string{"\n", fakeToken + "\nrest\n", fakeToken + "\nrest"} {
			r, address := start(t, &phone{}, false)
			r.reply("Address of Synth City", address)
			r.typed(text)
			err := r.end()
			if err == nil || !strings.Contains(err.Error(), "a token cannot have") || r.phone.scanned ||
				r.saved("token")+r.saved("config.json") != "" || r.unread() != 0 {
				t.Errorf("%q: error %v, scanned %v", text, err, r.phone.scanned)
			}
		}
	})
	t.Run("already linked", func(t *testing.T) {
		p := &phone{linked: true}
		r, _ := start(t, p, false)
		if err := r.end(); err == nil || !strings.Contains(err.Error(), "already linked") || !strings.Contains(err.Error(), "synth-whatsapp token") || !p.closed || r.text() != "" {
			t.Fatalf("error %v, closed %v, screen %q", err, p.closed, r.text())
		}
	})
	// A signal ends the context. The terminal must echo again.
	t.Run("stopped at the token", func(t *testing.T) {
		r, address := start(t, &phone{}, false)
		r.reply("Address of Synth City", address)
		r.until("hidden prompt", func() bool { return !r.echoes() })
		r.stop()
		if err := r.end(); !errors.Is(err, context.Canceled) || !r.echoes() {
			t.Fatalf("error %v, echo %v", err, r.echoes())
		}
	})
	t.Run("no terminal", func(t *testing.T) {
		null, err := os.Open(os.DevNull)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = null.Close() })
		s := newScreen(t)
		// A token would be echoed, or a QR code would go into a file.
		for _, terminal := range []Terminal{{In: null, Out: s.slave}, {In: s.slave, Out: null}} {
			err := Run(context.Background(), Options{Terminal: terminal, Log: logx.New(io.Discard),
				Open: func(context.Context) (wa.Session, error) { t.Fatal("the session is opened"); return nil, nil }})
			if err == nil || !strings.Contains(err.Error(), "needs a terminal") {
				t.Fatalf("error %v", err)
			}
		}
	})
}
