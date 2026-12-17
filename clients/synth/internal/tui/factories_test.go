package tui

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	tea "charm.land/bubbletea/v2"

	"synth.local/client/internal/factory"
)

// factoriesViewPicker is the input of the factories_view golden: two factories, the second selected.
func factoriesViewPicker() *FactoryPicker {
	north := factory.KnownFactory{Origin: "https://north.example:443", Name: "Workshop", SignedIn: true}
	south := factory.KnownFactory{Origin: "http://127.0.0.1:8080", Name: "127.0.0.1"}
	p := NewFactoryPicker(context.Background(), nil)
	p.width = 64
	p.rows = []factory.KnownFactory{north, south}
	p.index = 1
	p.input = south.Origin
	p.target = south
	return p
}

func TestFactoriesGolden(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	north := factory.KnownFactory{Origin: "https://north.example:443", Name: "Workshop", SignedIn: true}
	south := factory.KnownFactory{Origin: "http://127.0.0.1:8080", Name: "127.0.0.1"}
	p := NewFactoryPicker(t.Context(), nil)
	p.width = 64
	assertGolden(t, "factories_empty", p.view())
	p.rows = []factory.KnownFactory{north, south}
	p.index = 1
	p.input = south.Origin
	p.target = south
	for _, mode := range []string{"", "input", "checking", "add", "remove", "old", "removing", "warning"} {
		p.mode = mode
		assertGolden(t, "factories_"+mode+"view", p.view())
	}
	p.mode = "add"
	p.previous = &north
	assertGolden(t, "factories_move", p.view())
	p.target = north
	for _, mode := range []string{"remove", "old"} {
		p.mode = mode
		assertGolden(t, "factories_"+mode+"_signed_in", p.view())
		p.width, p.height = 52, 6 // Only the sign-out explanation wraps.
		if p.fits() {
			t.Fatal("allowed confirmation with an incomplete prompt")
		}
		p.width, p.height = 64, 24
	}
}

func TestFactoryPickerConfirmsAndOffersRemoval(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	server := func() *httptest.Server {
		s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Method != "GET" || r.URL.Path != "/api/v1/auth/status" {
				t.Error("unexpected request")
			}
			fmt.Fprint(w, `{"instance_id":"536d0825-ffd2-400e-8aa1-a8efe1451cc5","signin_enabled":false}`)
		}))
		t.Cleanup(s.Close)
		return s
	}
	a, b := server(), server()
	p := NewFactoryPicker(t.Context(), nil)
	key := func(k string) {
		if _, cmd := p.Update(tea.KeyPressMsg{Code: []rune(k)[0], Text: k}); cmd != nil {
			p.Update(cmd())
		}
	}
	enter := func() tea.Cmd { _, cmd := p.Update(tea.KeyPressMsg{Code: tea.KeyEnter}); return cmd }
	add := func(raw string) {
		key("a")
		key(raw)
		p.Update(enter()())
		if !strings.Contains(p.view(), raw) {
			t.Fatal("missing full origin")
		}
	}
	add(a.URL)
	key("n")
	if rows, _ := factory.KnownFactories(); len(rows) != 0 {
		t.Fatal("saved after cancel")
	}
	add(a.URL)
	key("y")
	add(b.URL)
	p.Update(tea.WindowSizeMsg{Width: 20, Height: 6})
	key("y")
	if rows, _ := factory.KnownFactories(); len(rows) != 1 {
		t.Fatal("confirmed a clipped origin")
	}
	p.Update(tea.WindowSizeMsg{Width: 80, Height: 24})
	key("y")
	if !strings.Contains(p.view(), a.URL) || len(p.rows) != 2 {
		t.Fatal("did not offer old address removal")
	}
	key("n")
	key("k")
	key("r")
	key("y")
	if len(p.rows) != 1 || p.rows[0].Origin != b.URL {
		t.Fatal("removed wrong origin")
	}
	p.Update(enter()())
	if p.Selected == nil || p.Name != b.URL {
		t.Fatal("did not open remaining board")
	}
}

func TestPickerWarnsAfterLocalRemovalWhenSignOutFails(t *testing.T) {
	for _, tc := range []struct {
		mode    string
		offline bool
	}{{"remove", false}, {"old", true}} {
		t.Run(tc.mode, func(t *testing.T) {
			t.Setenv("XDG_CONFIG_HOME", t.TempDir())
			const session = "private-session-fixture"
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				http.Error(w, session, http.StatusServiceUnavailable)
			}))
			defer server.Close()
			if tc.offline {
				server.Close()
			}
			row := factory.KnownFactory{Origin: server.URL, ID: "536d0825-ffd2-400e-8aa1-a8efe1451cc5", Name: "Workshop"}
			store := factory.FileSessionStore(factory.DefaultSessionPath())
			if row.Add(nil) != nil || store.Save(row.Origin, session) != nil {
				t.Fatal("setup failed")
			}
			p := NewFactoryPicker(t.Context(), nil)
			p.reload(nil)
			p.target, p.mode = p.rows[0], tc.mode
			yes := tea.KeyPressMsg{Code: 'y', Text: "y"}
			output := p.view()
			_, cmd := p.Update(yes)
			output += p.view()
			if _, duplicate := p.Update(yes); duplicate != nil || cmd == nil {
				t.Fatal("expected one removal")
			}
			p.Update(cmd())
			output += p.view()
			if _, ok, err := store.Load(row.Origin); ok || err != nil || len(p.rows) != 0 {
				t.Fatal("local removal failed")
			}
			p.Update(tea.WindowSizeMsg{Width: 20, Height: 6})
			warning := p.view()
			if strings.Contains(output+warning, session) || strings.Count(warning, "\n") >= 6 ||
				!strings.Contains(strings.Join(strings.Fields(warning), " "), "The controller session stays valid until it expires.") {
				t.Fatal("missing, clipped or unsafe warning")
			}
			p.Update(tea.KeyPressMsg{Code: tea.KeyEnter})
			if p.mode != "" {
				t.Error("did not return to the list")
			}
		})
	}
}

func TestCancelledFactoryCheckCannotConfirmLater(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	p := NewFactoryPicker(context.Background(), nil)
	p.check(false)
	old := p.checking
	p.Update(tea.KeyPressMsg{Code: tea.KeyEscape})
	p.Update(factoryChecked{ctx: old, entry: factory.KnownFactory{Origin: "https://old.example:443"}})
	if old.Err() == nil || p.mode != "" || strings.Contains(p.view(), "old.example") {
		t.Fatal("stale confirmation")
	}
}
