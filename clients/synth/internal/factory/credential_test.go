package factory

import (
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
)

// TestMain keeps every test away from the real session file.
func TestMain(m *testing.M) {
	dir, err := os.MkdirTemp("", "synth-config-")
	if err != nil {
		panic(err)
	}
	os.Setenv("XDG_CONFIG_HOME", dir)
	code := m.Run()
	os.RemoveAll(dir)
	os.Exit(code)
}

const signInOffBody = `{"signin_enabled":false,"device_flow_enabled":false,"instance_id":"00000000-0000-4000-8000-000000000000"}`

// v46Health is what /health of a v4.6 controller with sign-in off says.
const v46Health = `{"name":"Albiex Synth City","version":"4.6.1","status":"running"}`

// signInOff answers as a v4.6 controller with sign-in off and leaves other paths to h.
func signInOff(h http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == statusPath {
			io.WriteString(w, signInOffBody)
			return
		}
		if r.URL.Path == healthPath {
			io.WriteString(w, v46Health)
			return
		}
		h(w, r)
	}
}

func serveSignInOff(t *testing.T, h http.HandlerFunc) *Client { return serve(t, signInOff(h)) }

func signInOffTransport(next func(*http.Request) (*http.Response, error)) transportFunc {
	return func(r *http.Request) (*http.Response, error) {
		if body, ok := map[string]string{statusPath: signInOffBody, healthPath: v46Health}[r.URL.Path]; ok {
			return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(body)), Header: http.Header{}, Request: r}, nil
		}
		return next(r)
	}
}

func fixedCredential(header, value string) credentialSource {
	return func(context.Context) (string, string, error) { return header, value, nil }
}

func TestMissingCredentialKeepsEndpointErrors(t *testing.T) {
	c := serve(t, func(http.ResponseWriter, *http.Request) { t.Error("sent request without credential") })
	// The configured source is authoritative even if the old environment variable exists.
	t.Setenv("SYNTH_CITY_OPERATOR_TOKEN", "unused-fixture")
	c.credential = fixedCredential("", "")
	if _, err := c.Supervisor(t.Context(), 1); !errors.Is(err, ErrSupervisorAuth) {
		t.Error("missing Supervisor authentication not reported")
	}
	if _, err := c.OpenAgentTerminal(t.Context(), AgentPane{Pane: "%1"}, true); err == nil || err.Error() != "set SYNTH_CITY_OPERATOR_TOKEN for an interactive terminal" {
		t.Error("missing interactive terminal authentication not reported")
	}
}

func TestOtherCredentialHeaderCannotBypassTransportRule(t *testing.T) {
	c, err := New("http://example.invalid")
	if err != nil {
		t.Fatal(err)
	}
	c.credential = fixedCredential("Authorization", "test-marker")
	c.http.Transport = transportFunc(func(*http.Request) (*http.Response, error) {
		t.Error("sent credential over insecure transport")
		return nil, errors.New("unexpected request")
	})
	if _, err := c.Supervisor(t.Context(), 1); err == nil || err.Error() != "operator credentials require HTTPS or a loopback controller" {
		t.Error("transport refusal changed")
	}
}

func TestRejectedCredentialKeepsSupervisorAndGrantErrors(t *testing.T) {
	for _, status := range []int{http.StatusUnauthorized, http.StatusForbidden} {
		c := serve(t, func(w http.ResponseWriter, r *http.Request) {
			if r.Header.Get("Authorization") != "test-marker" || r.Header.Get("X-Synth-City-Operator-Token") != "" {
				t.Error("did not use only the configured header")
			}
			http.Error(w, "private response detail", status)
		})
		c.credential = fixedCredential("Authorization", "test-marker")
		if _, err := c.Supervisor(t.Context(), 1); err != ErrSupervisorAuth {
			t.Errorf("unexpected Supervisor error for status %d", status)
		}
		_, err := c.OpenAgentTerminal(t.Context(), AgentPane{Pane: "%1"}, true)
		var he *HTTPError
		if !errors.As(err, &he) || he.Status != status || err.Error() != "Agent Bridge terminal grant: "+he.Error() {
			t.Errorf("unexpected terminal grant error for status %d", status)
		}
	}
}

// controller records every request. The test can change what it says about sign-in and health.
type controller struct {
	mu         sync.Mutex
	statusCode int
	statusBody string
	healthCode int
	healthBody string
	seen       []seenRequest
}

type seenRequest struct{ path, operator, session string }

func (k *controller) setStatus(code int, body string) {
	k.mu.Lock()
	defer k.mu.Unlock()
	k.statusCode, k.statusBody = code, body
}

func (k *controller) setHealth(code int, body string) {
	k.mu.Lock()
	defer k.mu.Unlock()
	k.healthCode, k.healthBody = code, body
}

func (k *controller) requests() []seenRequest {
	k.mu.Lock()
	defer k.mu.Unlock()
	return append([]seenRequest(nil), k.seen...)
}

func (k *controller) reads() (n int) {
	for _, r := range k.requests() {
		if r.path == statusPath {
			n++
		}
	}
	return n
}

func (k *controller) dataRequests() (out []seenRequest) {
	for _, r := range k.requests() {
		if r.path != statusPath && r.path != healthPath {
			out = append(out, r)
		}
	}
	return out
}

// signInController serves a client whose session file lives in its own directory.
func signInController(t *testing.T, code int, body string) (*Client, *controller, SessionStore) {
	t.Helper()
	k := &controller{statusCode: code, statusBody: body, healthCode: 200, healthBody: v46Health}
	c := serve(t, func(w http.ResponseWriter, r *http.Request) {
		k.mu.Lock()
		k.seen = append(k.seen, seenRequest{r.URL.Path, r.Header.Get(operatorHeader), r.Header.Get(sessionHeader)})
		code, body := k.statusCode, k.statusBody
		healthCode, healthBody := k.healthCode, k.healthBody
		k.mu.Unlock()
		if r.URL.Path == healthPath {
			w.WriteHeader(healthCode)
			io.WriteString(w, healthBody)
			return
		}
		if r.URL.Path == statusPath {
			if code == http.StatusFound {
				http.Redirect(w, r, "/elsewhere", code)
				return
			}
			w.WriteHeader(code)
			io.WriteString(w, body)
			return
		}
		io.WriteString(w, `{}`)
	})
	store := FileSessionStore(filepath.Join(t.TempDir(), "sessions.json"))
	c.sessions = store
	return c, k, store
}

func post(c *Client) error {
	_, _, err := c.postJSON(context.Background(), "/api/v1/probe", map[string]string{"k": "v"}, true)
	return err
}

func TestStoredSessionNeverSendsOperatorToken(t *testing.T) {
	t.Setenv("SYNTH_CITY_OPERATOR_TOKEN", "operator-secret")
	for _, body := range []string{signInOffBody, `{"signin_enabled":true}`} {
		c, k, store := signInController(t, 200, body)
		if err := store.Save(c.origin, "session-secret"); err != nil {
			t.Fatal(err)
		}
		if err := post(c); err != nil {
			t.Fatal(err)
		}
		got := k.requests()
		if len(got) != 1 || got[0].session != "session-secret" || got[0].operator != "" {
			t.Errorf("session request wrong: %+v", got)
		}
	}
}

func TestSignInOffReadsStatusBeforeEveryOperatorRequest(t *testing.T) {
	t.Setenv("SYNTH_CITY_OPERATOR_TOKEN", "operator-secret")
	c, k, _ := signInController(t, 200, signInOffBody)
	for range 2 {
		if err := post(c); err != nil {
			t.Fatal(err)
		}
	}
	round := []seenRequest{{path: statusPath}, {path: healthPath}, {path: "/api/v1/probe", operator: "operator-secret"}}
	if got := k.requests(); !slices.Equal(got, append(round, round...)) {
		t.Errorf("want status, health and data with the token, twice; got %+v", got)
	}
}

// Only a 4.6 controller with sign-in off gets the token. Every other answer of
// /health keeps it here, and the question itself carries no credential.
func TestOperatorTokenGoesOnlyToAV46Controller(t *testing.T) {
	for name, tc := range map[string]struct {
		code int
		body string
		want error
	}{
		"4.6.1":          {200, v46Health, nil},
		"4.6.0":          {200, `{"version":"4.6.0"}`, nil},
		"4.7.0":          {200, `{"version":"4.7.0"}`, ErrSignInNeeded},
		"4.60.0":         {200, `{"version":"4.60.0"}`, ErrSignInNeeded},
		"5.6.0":          {200, `{"version":"5.6.0"}`, ErrSignInNeeded},
		"no version":     {200, `{"status":"running"}`, ErrSignInNeeded},
		"not a release":  {200, `{"version":"dev"}`, ErrSignInNeeded},
		"not text":       {200, `{"version":4.6}`, ErrSignInNeeded},
		"not an object":  {200, `null`, ErrSignInUnknown},
		"a web page":     {200, `<!doctype html>`, ErrSignInUnknown},
		"health refused": {503, v46Health, ErrSignInUnknown},
	} {
		t.Run(name, func(t *testing.T) {
			t.Setenv("SYNTH_CITY_OPERATOR_TOKEN", "operator-secret")
			c, k, _ := signInController(t, 200, signInOffBody)
			k.setHealth(tc.code, tc.body)
			if err := post(c); !errors.Is(err, tc.want) {
				t.Fatalf("got %v; want %v", err, tc.want)
			}
			if got := c.OperatorTokenIgnored(t.Context()); got != (tc.want == ErrSignInNeeded) {
				t.Errorf("token ignored: %v", got)
			}
			sent := 0
			for _, r := range k.requests() {
				if r.operator == "operator-secret" && r.path == "/api/v1/probe" {
					sent++
				} else if r.operator != "" || r.session != "" {
					t.Errorf("credential on %+v", r)
				}
			}
			if (sent == 1) != (tc.want == nil) || len(k.dataRequests()) != sent {
				t.Errorf("data requests wrong: %+v", k.requests())
			}
			// Without a token the same controllers are treated the same.
			t.Setenv("SYNTH_CITY_OPERATOR_TOKEN", "")
			if err := post(c); tc.want != nil && !errors.Is(err, tc.want) {
				t.Errorf("without a token: %v", err)
			}
		})
	}
}

func TestSignInTurningOnStopsOperatorTokenAtOnce(t *testing.T) {
	t.Setenv("SYNTH_CITY_OPERATOR_TOKEN", "operator-secret")
	c, k, _ := signInController(t, 200, signInOffBody)
	if err := post(c); err != nil {
		t.Fatal(err)
	}
	k.setStatus(200, `{"signin_enabled":true}`)
	for range 3 {
		if err := post(c); !errors.Is(err, ErrSignInNeeded) {
			t.Fatalf("got %v; want Sign in needed", err)
		}
	}
	if sent := k.dataRequests(); len(sent) != 1 {
		t.Errorf("a data request followed sign-in turning on: %+v", sent)
	}
	if k.reads() != 2 {
		t.Errorf("sign-in on must be kept: %d status reads", k.reads())
	}
}

func TestSignInOnWithoutSessionSendsNoCredential(t *testing.T) {
	t.Setenv("SYNTH_CITY_OPERATOR_TOKEN", "operator-secret")
	c, k, _ := signInController(t, 200, `{"signin_enabled":true}`)
	if err := post(c); !errors.Is(err, ErrSignInNeeded) {
		t.Fatalf("got %v", err)
	}
	for _, r := range k.requests() {
		if r.operator != "" || r.session != "" {
			t.Errorf("credential sent: %+v", r)
		}
	}
	if len(k.dataRequests()) != 0 {
		t.Error("data request sent without a session")
	}
}

func TestUnknownSignInStateFailsClosedAndIsNotKept(t *testing.T) {
	t.Setenv("SYNTH_CITY_OPERATOR_TOKEN", "operator-secret")
	for name, tc := range map[string]struct {
		code int
		body string
	}{
		"missing route":    {404, `{"detail":"Not Found"}`},
		"server error":     {500, ``},
		"redirect":         {302, ``},
		"not json":         {200, `sign-in`},
		"no field":         {200, `{}`},
		"null":             {200, `{"signin_enabled":null}`},
		"text":             {200, `{"signin_enabled":"false"}`},
		"number":           {200, `{"signin_enabled":0}`},
		"array not object": {200, `[false]`},
	} {
		t.Run(name, func(t *testing.T) {
			c, k, _ := signInController(t, tc.code, tc.body)
			if err := post(c); !errors.Is(err, ErrSignInUnknown) || errors.Is(err, ErrSignInNeeded) {
				t.Fatalf("got %v; want Sign-in state unknown", err)
			}
			if len(k.dataRequests()) != 0 {
				t.Fatal("data request sent with unknown sign-in state")
			}
			k.setStatus(200, signInOffBody)
			if err := post(c); err != nil || k.reads() != 2 {
				t.Fatalf("unknown state was kept: %v after %d reads", err, k.reads())
			}
		})
	}
	t.Run("network error", func(t *testing.T) {
		c, _ := New("https://controller.example")
		c.sessions = FileSessionStore(filepath.Join(t.TempDir(), "sessions.json"))
		c.http.Transport = transportFunc(func(r *http.Request) (*http.Response, error) {
			if r.Header.Get(operatorHeader) != "" {
				t.Error("operator token sent with unknown state")
			}
			return nil, errors.New("down")
		})
		if err := post(c); !errors.Is(err, ErrSignInUnknown) {
			t.Fatalf("got %v", err)
		}
	})
}

func TestRefusedSessionFileFailsClosed(t *testing.T) {
	t.Setenv("SYNTH_CITY_OPERATOR_TOKEN", "operator-secret")
	c, k, _ := signInController(t, 200, signInOffBody)
	path := filepath.Join(t.TempDir(), "sessions.json")
	body := `{"sessions":{"` + c.origin + `":"session-secret"}}`
	if err := os.WriteFile(path, []byte(body), 0o644); err != nil {
		t.Fatal(err)
	}
	c.sessions = FileSessionStore(path)
	err := post(c)
	if !errors.Is(err, ErrSessionFile) || strings.Contains(err.Error(), "session-secret") || !strings.Contains(err.Error(), path) {
		t.Fatalf("got %v", err)
	}
	if len(k.requests()) != 0 {
		t.Errorf("request sent with a refused session file: %+v", k.requests())
	}
}

func TestSessionGoesOnlyToItsOwnOrigin(t *testing.T) {
	t.Setenv("SYNTH_CITY_OPERATOR_TOKEN", "operator-secret")
	t.Run("another origin", func(t *testing.T) {
		c, k, store := signInController(t, 200, signInOffBody)
		if err := store.Save("http://other.example:80", "other-session"); err != nil {
			t.Fatal(err)
		}
		if err := post(c); err != nil {
			t.Fatal(err)
		}
		for _, r := range k.requests() {
			if r.session != "" {
				t.Errorf("session of another origin sent: %+v", r)
			}
		}
	})
	t.Run("redirect", func(t *testing.T) {
		target := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			t.Errorf("followed redirect with headers %v", r.Header)
		}))
		defer target.Close()
		c := serve(t, func(w http.ResponseWriter, r *http.Request) {
			http.Redirect(w, r, target.URL, http.StatusTemporaryRedirect)
		})
		store := FileSessionStore(filepath.Join(t.TempDir(), "sessions.json"))
		c.sessions = store
		store.Save(c.origin, "session-secret")
		err := post(c)
		var he *HTTPError
		if !errors.As(err, &he) || he.Status != http.StatusTemporaryRedirect || strings.Contains(err.Error(), "session-secret") {
			t.Fatalf("got %v", err)
		}
	})
}

func TestSessionRefusedOverPlainHTTPToRemoteHost(t *testing.T) {
	c, err := New("http://controller.example")
	if err != nil {
		t.Fatal(err)
	}
	store := FileSessionStore(filepath.Join(t.TempDir(), "sessions.json"))
	c.sessions = store
	store.Save(c.origin, "session-secret")
	c.http.Transport = transportFunc(func(*http.Request) (*http.Response, error) {
		t.Error("session escaped over plain HTTP")
		return nil, errors.New("unexpected request")
	})
	err = post(c)
	if err == nil || !strings.Contains(err.Error(), "HTTPS") || strings.Contains(err.Error(), "session-secret") {
		t.Fatalf("got %v", err)
	}
}

func TestOperatorTokenIgnoredOnlyWhenTheClientWillNotSendIt(t *testing.T) {
	const token = "operator-secret"
	t.Setenv("SYNTH_CITY_OPERATOR_TOKEN", token)
	for name, tc := range map[string]struct {
		code  int
		body  string
		saved bool
		want  bool
		reads int
	}{
		"sign-in on":          {200, `{"signin_enabled":true}`, false, true, 1},
		"sign-in off":         {200, signInOffBody, false, false, 1},
		"stored session":      {200, signInOffBody, true, true, 0},
		"route missing":       {404, `{"detail":"Not Found"}`, false, false, 1},
		"bad body":            {200, `sign-in`, false, false, 1},
		"state not a boolean": {200, `{"signin_enabled":"true"}`, false, false, 1},
	} {
		t.Run(name, func(t *testing.T) {
			c, k, store := signInController(t, tc.code, tc.body)
			if tc.saved {
				store.Save(c.origin, "session-secret")
			}
			if got := c.OperatorTokenIgnored(t.Context()); got != tc.want || k.reads() != tc.reads {
				t.Fatalf("got %v after %d status reads; want %v after %d", got, k.reads(), tc.want, tc.reads)
			}
			for _, r := range k.requests() {
				if r.operator != "" || strings.Contains(r.path, token) {
					t.Errorf("the token went out: %+v", r)
				}
			}
		})
	}
	t.Setenv("SYNTH_CITY_OPERATOR_TOKEN", "")
	c, k, _ := signInController(t, 200, `{"signin_enabled":true}`)
	if c.OperatorTokenIgnored(t.Context()) || len(k.requests()) != 0 {
		t.Error("without a token the client must say nothing and ask nothing")
	}
}

func TestOperatorTokenNoticeSaysNothingWhenTheSessionFileIsRefused(t *testing.T) {
	t.Setenv("SYNTH_CITY_OPERATOR_TOKEN", "operator-secret")
	c, k, _ := signInController(t, 200, `{"signin_enabled":true}`)
	path := filepath.Join(t.TempDir(), "sessions.json")
	if err := os.WriteFile(path, []byte(`{}`), 0o644); err != nil {
		t.Fatal(err)
	}
	c.sessions = FileSessionStore(path)
	if c.OperatorTokenIgnored(t.Context()) || len(k.requests()) != 0 {
		t.Error("said something about a refused session file")
	}
}
