package factory

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
)

func TestVersionRange(t *testing.T) {
	for _, tc := range []struct{ build, server, action string }{
		{"4.6.1", "4.5.0", ""}, {"v4.6.2-rc.1+build", "4.6.99", ""},
		{"4.6", "4.4.99", "Update the controller"}, {"4.6", "4.7", "Update the TUI"},
		{"4.10.0", "4.9", ""}, {"4.10", "4.8", "Update the controller"},
		{"5.0", "4.99", "Update the controller"}, {"5.0", "5.0", ""}, {"5.0", "6.0", "Update the TUI"},
		{"dev", "1.1", ""}, {"4.6", "dev", ""}, {"4.6", "Unknown", ""},
	} {
		v := Versions{tc.build, tc.server}
		got := v.Warning()
		if (got == "") != (tc.action == "") || !strings.Contains(got, tc.action) ||
			got != "" && (!strings.Contains(got, tc.server) || !strings.Contains(got, v.Supported())) {
			t.Errorf("%v: %q", v, got)
		}
	}
}

func TestControllerVersionSources(t *testing.T) {
	t.Setenv("XDG_CACHE_HOME", t.TempDir())
	for _, tc := range []struct {
		health, me, want string
		signed           bool
	}{
		{`{"version":"4.6.1","other":"ignored"}`, "", "4.6.1", false},
		{`{"status":"running"}`, "", "Unknown", false},
		{`{"version":"4.1\u001b[0m"}`, "", "Unknown", false},
		{`{"version":42}`, "", "Unknown", false},
		{`{"version":"4.1-` + strings.Repeat("x", 61) + `"}`, "", "Unknown", false},
		{`{"controller_version":"4.8"}`, "", "4.8", true},
		{`{}`, `{"controller_version":"4.2"}`, "4.2", true},
		{`{}`, `{"version":"4.1"}`, "Unknown", true},
		{`{}`, "unauthorized", "Unknown", true},
		{`{"version":"dev"}`, "", "dev", false},
	} {
		server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Method != "GET" || (r.Header.Get(sessionHeader) != "") != tc.signed || r.Header.Get("X-Synth-City-Operator-Token") != "" {
				t.Error("wrong version request")
			}
			switch r.URL.RequestURI() {
			case "/health":
				fmt.Fprint(w, tc.health)
			case "/api/v1/auth/me":
				if tc.me == "unauthorized" {
					w.WriteHeader(http.StatusUnauthorized)
					return
				}
				if tc.me == "" {
					t.Error("unexpected identity request")
				}
				fmt.Fprint(w, tc.me)
			default:
				t.Error("unexpected endpoint")
			}
		}))
		c, _ := New(server.URL)
		c.sessions, _ = newStore(t)
		if tc.signed {
			if err := c.sessions.Save(c.origin, "fixture"); err != nil {
				t.Fatal(err)
			}
		}
		got := c.CheckVersions(t.Context(), "4.6")
		server.Close()
		if _, found, err := c.sessions.Load(c.origin); err != nil || found != tc.signed {
			t.Fatal("optional read changed stored session")
		}
		if got.Controller != tc.want || (tc.want == "Unknown" && got.Warning() != "") {
			t.Fatalf("expected %s, got %+v", tc.want, got)
		}
	}
}

func TestLastVersionNeverDrivesLiveWarnings(t *testing.T) {
	t.Setenv("XDG_CACHE_HOME", t.TempDir())
	c, _ := New("https://a.example")
	other, _ := New("https://a.example:8080")
	c.sessions, _ = newStore(t)
	c.rememberVersion("1.2")
	if c.LastVersion() != "1.2" || other.LastVersion() != "Unknown" {
		t.Fatal("version cache crossed origins")
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if v := c.CheckVersions(ctx, "4.6"); v.Controller != "Unknown" || v.Warning() != "" || c.LastVersion() != "1.2" {
		t.Fatal(v)
	}
	if err := os.WriteFile(c.versionPath(), []byte("4.1\nextra"), 0600); err != nil {
		t.Fatal(err)
	}
	if c.LastVersion() != "Unknown" {
		t.Fatal("invalid cache displayed")
	}
}
