package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"os/signal"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"synth.local/client/internal/factory"
)

// emptyPage is a work list with one field this client does not know.
const emptyPage = `{"schema_version":1,"generated_at":"2026-01-02T03:04:05Z","items":[],"total":0,"has_more":false,"next_cursor":null,"counts":{"total":0,"queued":0,"active":0,"review":0,"attention":0,"finished":0,"unknown":0},"future_field":{"answer":42}}`

// isolatedConfig is the temporary directory every test in this package uses for
// configuration and cache. No test may read or write the real user's session
// file or version cache.
var isolatedConfig string

func TestMain(m *testing.M) {
	dir, err := os.MkdirTemp("", "synth-config-")
	if err != nil {
		panic(err)
	}
	isolatedConfig = dir
	os.Setenv("XDG_CONFIG_HOME", dir)
	os.Setenv("XDG_CACHE_HOME", filepath.Join(dir, "cache"))
	code := m.Run()
	os.RemoveAll(dir)
	os.Exit(code)
}

func TestCommandTestsUseAnIsolatedSessionDirectory(t *testing.T) {
	// No t.Setenv here: this checks what TestMain set for every test.
	path := factory.DefaultSessionPath()
	if !strings.HasPrefix(path, isolatedConfig+string(filepath.Separator)) {
		t.Fatalf("the session file %q is outside the test directory %q", path, isolatedConfig)
	}
	if cache, err := os.UserCacheDir(); err != nil || !strings.HasPrefix(cache, isolatedConfig+string(filepath.Separator)) {
		t.Fatalf("the version cache %q is outside the test directory %q (%v)", cache, isolatedConfig, err)
	}
	var session string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		session = r.Header.Get("X-Synth-City-User-Session")
		fmt.Fprint(w, emptyPage)
	}))
	defer server.Close()
	if err := run(context.Background(), []string{"--server", server.URL, "work", "list", "--json"}, io.Discard); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(path); !os.IsNotExist(err) || session != "" {
		t.Errorf("a plain command used a session file: stat %v, header %q", err, session)
	}
}

func TestListKeepsUnknownWireFieldsInJSON(t *testing.T) {
	body := emptyPage
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/health" {
			fmt.Fprint(w, `{"status":"running"}`)
			return
		}
		if r.Method != "GET" || r.URL.Path != "/api/v1/factory/work-items" || r.URL.Query().Get("team_id") != "7" || r.URL.Query().Get("category") != "attention" || r.URL.Query().Get("cursor") != "a/b=c" {
			t.Errorf("unexpected request: %s %s", r.Method, r.URL)
		}
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprint(w, body)
	}))
	defer server.Close()
	var out bytes.Buffer
	err := run(context.Background(), []string{"--server", server.URL, "work", "list", "--team", "7", "--attention", "--json", "--cursor", "a/b=c"}, &out)
	if err != nil {
		t.Fatal(err)
	}
	var envelope struct {
		Future struct{ Answer int } `json:"future_field"`
	}
	if err := json.Unmarshal(out.Bytes(), &envelope); err != nil || envelope.Future.Answer != 42 {
		t.Fatalf("not a preserved JSON envelope: %v, %s", err, out.String())
	}
}

func TestWatchDistinguishesAnExplicitDefaultOrigin(t *testing.T) {
	for _, args := range [][]string{nil, {"watch"}, {"--server", "http://127.0.0.1:8000", "watch"}, {"watch", "--server=https://example.invalid"}} {
		o, err := parse(args)
		if err != nil || o.explicitServer != (len(args) > 1) {
			t.Fatalf("incorrect server selection for %v", args)
		}
	}
}

func TestWatchNeverRendersIntoAPipe(t *testing.T) {
	var out bytes.Buffer
	err := run(context.Background(), nil, &out)
	if err == nil || !strings.Contains(err.Error(), "work list --json") || out.Len() != 0 {
		t.Fatalf("unexpected pipe behavior: %v, %q", err, &out)
	}
}

func TestVersionAfterSchemaError(t *testing.T) {
	t.Setenv("XDG_CACHE_HOME", t.TempDir())
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	before := version
	version = "4.6.1"
	defer func() { version = before }()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/health":
			fmt.Fprint(w, `{"version":"4.7.0"}`)
		case "/api/v1/factory/work-items":
			fmt.Fprint(w, `{"schema_version":2}`)
		default:
			t.Error("unexpected request")
		}
	}))
	defer server.Close()
	var out bytes.Buffer
	report := func(want string) {
		t.Helper()
		if err := run(t.Context(), []string{"--version", "--server", server.URL}, &out); err != nil || !strings.Contains(out.String(), "synth 4.6.1") || !strings.Contains(out.String(), "Controller (last seen): "+want) {
			t.Fatalf("version: %q, %v", out.String(), err)
		}
		out.Reset()
	}
	report("Unknown")
	err := run(t.Context(), []string{"--server", server.URL, "work", "list", "--json"}, &out)
	if err == nil || !strings.Contains(err.Error(), "Update the TUI") || strings.Contains(err.Error(), "incompatible Factory") || out.Len() != 0 {
		t.Fatalf("schema error: %v, %q", err, out.String())
	}
	server.Close()
	report("4.7.0")
}

func TestRejectsAmbiguousOrUnsafeArguments(t *testing.T) {
	for _, input := range []string{"work show 0", "watch work -1", "watch --interval 0s", "work list --team 0", "watch work 3 --team 1", "work list --category active --attention", "watch --json", "work list --category garbage"} {
		t.Run(input, func(t *testing.T) {
			if _, err := parse(strings.Fields(input)); err == nil {
				t.Fatal("invalid arguments accepted")
			}
		})
	}
}

const (
	instance = "11111111-1111-4111-8111-111111111111"
	secret   = "cli-session-secret"
)

// signInServer is a controller that approves the second poll.
func signInServer(t *testing.T, factoryID string) (*httptest.Server, *[]string) {
	t.Helper()
	var seen []string
	polls := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		seen = append(seen, r.Method+" "+r.URL.Path)
		switch r.URL.Path {
		case "/api/v1/auth/status":
			fmt.Fprintf(w, `{"signin_enabled":true,"device_flow_enabled":true,"instance_id":%q}`, instance)
		case "/api/v1/auth/github/device/start":
			fmt.Fprint(w, `{"user_code":"WDJB-MJHT","verification_uri":"https://evil.example","handle":"h","interval":5,"expires_in":900}`)
		case "/api/v1/auth/github/device/poll":
			if polls++; polls == 1 {
				w.WriteHeader(http.StatusAccepted)
				return
			}
			fmt.Fprintf(w, `{"session_token":%q,"user":{}}`, secret)
		case "/api/v1/auth/me":
			fmt.Fprintf(w, `{"display_name":"Ada","role":"member","instance_id":%q}`, factoryID)
		case "/api/v1/auth/sign-out":
			w.WriteHeader(http.StatusNoContent)
		}
	}))
	t.Cleanup(server.Close)
	return server, &seen
}

func fastClock(t *testing.T) {
	t.Helper()
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	oldWait, oldNow := wait, now
	wait = func(context.Context, time.Duration) error { return nil }
	t.Cleanup(func() { wait, now = oldWait, oldNow })
}

func TestSignInOffersALocalCodeOnlyAtATerminal(t *testing.T) {
	const code = "K3Xv9q-Lm2Pz_7RtYbNc4Hd8Wf1Js0A"
	for _, tc := range []struct {
		name             string
		device, terminal bool
		typed, want      string // want lists the requests that change the controller's sessions
		interrupt        string // the request during which Ctrl+C arrives
	}{
		{"both, a typed code", true, true, code, "local/complete", ""},
		{"both, Enter alone", true, true, "", "github/device/start", ""},
		{"both, no terminal", true, false, code, "github/device/start", ""},
		{"local only", false, true, code, "local/complete", ""},
		{"local only, Enter alone", false, true, "", "", ""},
		{"local only, no terminal", false, false, code, "", ""},
		{"both, Ctrl+C during the redeem", true, true, code, "local/complete sign-out", "/local/complete"},
		{"both, Ctrl+C during the identity read", true, true, code, "local/complete sign-out", "/auth/me"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			fastClock(t)
			oldTerminal, oldRead := isTerminal, readHidden
			t.Cleanup(func() { isTerminal, readHidden = oldTerminal, oldRead })
			reads := 0
			isTerminal = func() bool { return tc.terminal }
			readHidden = func() (string, error) { reads++; return tc.typed, nil }
			var made []string
			// Catch it here too, so that a client that does not cannot end the tests.
			caught := make(chan os.Signal, 1)
			signal.Notify(caught, os.Interrupt)
			defer signal.Stop(caught)
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if tc.interrupt != "" && strings.HasSuffix(r.URL.Path, tc.interrupt) {
					self, _ := os.FindProcess(os.Getpid())
					self.Signal(os.Interrupt)
					time.Sleep(100 * time.Millisecond) // the client sees it before the answer
				}
				switch r.URL.Path {
				case "/api/v1/auth/status":
					fmt.Fprintf(w, `{"signin_enabled":true,"device_flow_enabled":%t,"local_signin_available":true,"instance_id":%q}`, tc.device, instance)
				case "/api/v1/auth/local/complete":
					made = append(made, "local/complete")
					fmt.Fprintf(w, `{"session_token":%q,"user":{}}`, secret)
				case "/api/v1/auth/sign-out":
					made = append(made, "sign-out")
				case "/api/v1/auth/github/device/start":
					made = append(made, "github/device/start")
					fmt.Fprint(w, `{"user_code":"WDJB-MJHT","handle":"h","interval":5,"expires_in":900}`)
				case "/api/v1/auth/github/device/poll":
					fmt.Fprintf(w, `{"session_token":%q,"user":{}}`, secret)
				case "/api/v1/auth/me":
					fmt.Fprintf(w, `{"display_name":"Ada","role":"admin","instance_id":%q}`, instance)
				}
			}))
			defer server.Close()
			var out bytes.Buffer
			err := run(context.Background(), []string{"--server", server.URL, "sign", "in"}, &out)
			if got := strings.Join(made, " "); got != tc.want || (err == nil) != (tc.want != "" && tc.interrupt == "") {
				t.Fatalf("made %q, want %q, error %v:\n%s", got, tc.want, err, out.String())
			}
			stored, _ := os.ReadFile(filepath.Join(os.Getenv("XDG_CONFIG_HOME"), "synth", "sessions.json"))
			if saved := strings.Contains(string(stored), secret); saved != (err == nil) {
				t.Errorf("session saved %t, error %v", saved, err)
			}
			if (reads > 0) != tc.terminal || strings.Contains(out.String(), code) || strings.Contains(out.String(), secret) {
				t.Errorf("reads %d, output:\n%s", reads, out.String())
			}
			if tc.terminal && !strings.Contains(out.String(), "Run synth-city sign-in on the factory's computer, then type the code.") {
				t.Errorf("no instruction:\n%s", out.String())
			}
		})
	}
}

func TestSignInAndOutWithoutEverPrintingTheSession(t *testing.T) {
	fastClock(t)
	server, seen := signInServer(t, instance)
	var out bytes.Buffer
	if err := run(context.Background(), []string{"--server", server.URL, "sign", "in"}, &out); err != nil {
		t.Fatal(err)
	}
	for _, want := range []string{"Open https://github.com/login/device", "Enter the code WDJB-MJHT", "Signed in as Ada (member)"} {
		if !strings.Contains(out.String(), want) {
			t.Errorf("output lacks %q:\n%s", want, out.String())
		}
	}
	if strings.Contains(out.String(), secret) || strings.Contains(out.String(), "evil.example") {
		t.Errorf("printed a session or the controller's address:\n%s", out.String())
	}
	stored, _ := os.ReadFile(filepath.Join(os.Getenv("XDG_CONFIG_HOME"), "synth", "sessions.json"))
	if !strings.Contains(string(stored), secret) {
		t.Error("the session was not saved")
	}
	out.Reset()
	if err := run(context.Background(), []string{"--server", server.URL, "sign", "out"}, &out); err != nil || out.String() != "Signed out\n" {
		t.Fatalf("sign out: %q %v", out.String(), err)
	}
	if stored, _ = os.ReadFile(filepath.Join(os.Getenv("XDG_CONFIG_HOME"), "synth", "sessions.json")); strings.Contains(string(stored), secret) {
		t.Error("the session was kept after sign out")
	}
	if got := strings.Join(*seen, ","); !strings.Contains(got, "POST /api/v1/auth/sign-out") {
		t.Errorf("requests: %s", got)
	}
}

func TestSignInRefusesAnotherFactory(t *testing.T) {
	fastClock(t)
	server, _ := signInServer(t, "22222222-2222-4222-8222-222222222222")
	var out bytes.Buffer
	err := run(context.Background(), []string{"--server", server.URL, "sign", "in"}, &out)
	if err == nil || !strings.Contains(err.Error(), "not the factory the code described") {
		t.Fatalf("got %v", err)
	}
	if stored, _ := os.ReadFile(filepath.Join(os.Getenv("XDG_CONFIG_HOME"), "synth", "sessions.json")); strings.Contains(string(stored), secret) {
		t.Error("saved a session from another factory")
	}
	if strings.Contains(out.String(), secret) || strings.Contains(err.Error(), secret) {
		t.Error("printed a session")
	}
}

func TestSignInEndsAtExpiryAndOutWithoutSessionIsQuiet(t *testing.T) {
	fastClock(t)
	server, _ := signInServer(t, instance)
	clock := time.Unix(0, 0)
	now = func() time.Time { clock = clock.Add(10 * time.Minute); return clock } // two reads pass the 15 minute lifetime
	var out bytes.Buffer
	if err := run(context.Background(), []string{"--server", server.URL, "sign", "in"}, &out); err == nil || !strings.Contains(err.Error(), "expired") {
		t.Fatalf("got %v", err)
	}
	out.Reset()
	if err := run(context.Background(), []string{"--server", server.URL, "sign", "out"}, &out); err != nil || out.String() != "Signed out\n" {
		t.Errorf("sign out without a session: %q %v", out.String(), err)
	}
}

func TestSignCommandsTakeNoFlagsMeantForOtherCommands(t *testing.T) {
	for _, args := range [][]string{{"sign"}, {"sign", "up"}, {"sign", "in", "--team", "1"}, {"sign", "out", "--json"}} {
		if err := run(context.Background(), args, io.Discard); err == nil {
			t.Errorf("accepted %v", args)
		}
	}
}
