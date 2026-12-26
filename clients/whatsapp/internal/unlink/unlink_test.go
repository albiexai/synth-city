package unlink

import (
	"context"
	"errors"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"synth.local/whatsapp/internal/logx"
	"synth.local/whatsapp/internal/wa"
)

// phone is a simulated WhatsApp link. It has no Scan.
type phone struct {
	wa.Session
	unlinked  bool
	becomes   wa.State // after Connect
	refuses   error    // of Logout
	dir       string
	state     wa.State
	loggedOut bool // Logout succeeded while the files were there
	closed    bool // closed while the files were there
}

func (p *phone) Linked() bool             { return !p.unlinked }
func (p *phone) State() wa.State          { return p.state }
func (p *phone) Changes() <-chan struct{} { return nil }
func (p *phone) Disconnect()              {}
func (p *phone) Close() error             { p.closed = kept(p.dir); return nil }

func (p *phone) Connect(context.Context) error { p.state = p.becomes; return nil }

func (p *phone) Logout(ctx context.Context) error {
	p.loggedOut = p.refuses == nil && p.state == wa.Connected && ctx.Err() == nil && kept(p.dir)
	return p.refuses
}

var files = []string{"config.json", "token", "token.new", "session.db", "connector.db"}

func folder(t *testing.T) string {
	t.Helper()
	dir := t.TempDir()
	for _, name := range files {
		if err := os.WriteFile(filepath.Join(dir, name), nil, 0o600); err != nil {
			t.Fatal(err)
		}
	}
	return dir
}

// kept says whether every file is there.
func kept(dir string) bool {
	for _, name := range files {
		if _, err := os.Stat(filepath.Join(dir, name)); err != nil {
			return false
		}
	}
	return true
}

// leftOver says whether the temporary file of the token command is there. It can
// hold a whole token.
func leftOver(dir string) bool {
	_, err := os.Stat(filepath.Join(dir, "token.new"))
	return err == nil
}

func unlink(ctx context.Context, p *phone, localOnly bool, open error) (string, error) {
	var out strings.Builder
	err := Run(ctx, Options{Dir: p.dir, LocalOnly: localOnly, Out: &out, Log: logx.New(io.Discard),
		Open: func() (wa.Session, error) { return p, open }})
	return out.String(), err
}

// Only a logout that WhatsApp confirmed deletes the files.
func TestUnlinkKeepsFilesWhenOffline(t *testing.T) {
	before := reachLimit
	t.Cleanup(func() { reachLimit = before })
	reachLimit = 100 * time.Millisecond
	stopped, stop := context.WithCancel(context.Background())
	stop()
	for name, c := range map[string]struct {
		ctx   context.Context
		phone phone
		open  error
		want  []string
	}{
		"offline":       {phone: phone{becomes: wa.Disconnected}, want: []string{"not reached", "--local-only"}},
		"logout fails":  {phone: phone{becomes: wa.Connected, refuses: errors.New("zebra")}, want: []string{"did not succeed", "--local-only"}},
		"logged out":    {phone: phone{becomes: wa.LoggedOut}, want: []string{"refused this link", `"Linked devices"`, "--local-only"}},
		"banned":        {phone: phone{becomes: wa.Banned}, want: []string{"(banned)", "--local-only"}},
		"no saved link": {phone: phone{unlinked: true}, want: []string{"no link is saved", "--local-only"}},
		"stopped":       {ctx: stopped, phone: phone{becomes: wa.Disconnected}, want: []string{"was stopped"}},
		"damaged file":  {open: errors.New("the session file is damaged"), want: []string{"damaged", "--local-only"}},
	} {
		t.Run(name, func(t *testing.T) {
			if c.ctx == nil {
				c.ctx = context.Background()
			}
			p := c.phone
			p.dir = folder(t)
			out, err := unlink(c.ctx, &p, false, c.open)
			if err == nil || out != "" || !kept(p.dir) || p.closed != (c.open == nil) {
				t.Fatalf("error %v, output %q, files kept %v, closed %v", err, out, kept(p.dir), p.closed)
			}
			for _, want := range c.want {
				if !strings.Contains(err.Error(), want) || strings.Contains(err.Error(), "zebra") {
					t.Errorf("error %q, want %q", err, want)
				}
			}
		})
	}
}

func TestUnlinkLogsOutThenDeletes(t *testing.T) {
	p := &phone{becomes: wa.Connected, dir: folder(t)}
	out, err := unlink(context.Background(), p, false, nil)
	if err != nil || !strings.Contains(out, "removed this device") {
		t.Fatalf("output %q, error %v", out, err)
	}
	if !p.loggedOut || !p.closed || kept(p.dir) || leftOver(p.dir) {
		t.Errorf("logged out first %v, closed first %v, files kept %v", p.loggedOut, p.closed, kept(p.dir))
	}
}

func TestUnlinkLocalOnlySkipsWhatsApp(t *testing.T) {
	p := &phone{dir: folder(t)}
	out, err := unlink(context.Background(), p, true, errors.New("the session is opened"))
	if err != nil || !strings.Contains(out, "phone can still show the linked device") || kept(p.dir) || leftOver(p.dir) {
		t.Fatalf("output %q, error %v, files kept %v", out, err, kept(p.dir))
	}
}

// A file that cannot be deleted is an error. A folder with a file in it stands
// for such a file.
func TestUnlinkReportsAFileThatStays(t *testing.T) {
	p := &phone{dir: folder(t)}
	if err := os.MkdirAll(filepath.Join(p.dir, "session.db-journal", "kept"), 0o700); err != nil {
		t.Fatal(err)
	}
	if out, err := unlink(context.Background(), p, true, nil); err == nil || out != "" {
		t.Fatalf("output %q, error %v", out, err)
	}
}
