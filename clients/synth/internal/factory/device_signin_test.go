package factory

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
	"testing"
	"time"
)

const (
	factoryA   = "11111111-1111-4111-8111-111111111111"
	factoryB   = "22222222-2222-4222-8222-222222222222"
	newSession = "new-session-secret"
	startBody  = `{"user_code":"WDJB-MJHT","verification_uri":"https://evil.example/device","handle":"opaque-handle","interval":5,"expires_in":900}`
)

type reply struct {
	code    int
	body    string
	headers map[string]string
}

// deviceController is a fake controller that answers each path from a script.
type deviceController struct {
	mu       sync.Mutex
	status   string
	start    reply
	polls    []reply // answered in order; the last one repeats
	me       map[string]reply
	signOut  reply
	requests []seenCall
}

type seenCall struct{ method, path, session, operator, body string }

func (d *deviceController) handler(w http.ResponseWriter, r *http.Request) {
	body, _ := io.ReadAll(r.Body)
	d.mu.Lock()
	d.requests = append(d.requests, seenCall{r.Method, r.URL.Path, r.Header.Get(sessionHeader), r.Header.Get(operatorHeader), string(body)})
	var out reply
	switch r.URL.Path {
	case statusPath:
		out = reply{code: 200, body: d.status}
	case "/api/v1/auth/github/device/start":
		out = d.start
	case "/api/v1/auth/github/device/poll":
		out = d.polls[0]
		if len(d.polls) > 1 {
			d.polls = d.polls[1:]
		}
	case "/api/v1/auth/me":
		out = d.me[r.Header.Get(sessionHeader)]
		if out.code == 0 {
			out = reply{code: 401, body: `{"detail":"user_session_invalid"}`}
		}
	case "/api/v1/auth/sign-out":
		out = d.signOut
		if out.code == 0 {
			out.code = 204
		}
	default:
		out = reply{code: 200, body: `{"presets":[]}`}
	}
	d.mu.Unlock()
	for k, v := range out.headers {
		w.Header().Set(k, v)
	}
	w.WriteHeader(out.code)
	io.WriteString(w, out.body)
}

func (d *deviceController) calls(path string) (out []seenCall) {
	d.mu.Lock()
	defer d.mu.Unlock()
	for _, c := range d.requests {
		if c.path == path {
			out = append(out, c)
		}
	}
	return out
}

func statusJSON(signin, device bool, instance string) string {
	return fmt.Sprintf(`{"signin_enabled":%t,"device_flow_enabled":%t,"instance_id":%q}`, signin, device, instance)
}

func meJSON(instance string) string {
	return fmt.Sprintf(`{"user_id":7,"github_login":"ada","display_name":"\u001b[31mAda","role":"member","credential":"session","directed_preset_ids":[3],"github_avatar_url":null,"instance_id":%q,"factory_name":null}`, instance)
}

func newDevice(t *testing.T) (*Client, *deviceController, SessionStore) {
	t.Helper()
	d := &deviceController{
		status: statusJSON(true, true, factoryA),
		start:  reply{code: 200, body: startBody},
		polls:  []reply{{code: 202, body: `{"status":"pending"}`}},
		me:     map[string]reply{newSession: {code: 200, body: meJSON(factoryA)}},
	}
	c := serve(t, d.handler)
	store := FileSessionStore(filepath.Join(t.TempDir(), "sessions.json"))
	c.sessions = store
	return c, d, store
}

// beginSignIn reads the options, then starts the device flow, as a client with that one way does.
func beginSignIn(ctx context.Context, c *Client) (Challenge, error) {
	o, err := c.SignInOptions(ctx)
	if err != nil {
		return Challenge{}, err
	}
	return c.StartDevice(ctx, o)
}

func TestDeviceSignInFlowSavesSessionAfterInstanceCheck(t *testing.T) {
	t.Setenv("SYNTH_CITY_OPERATOR_TOKEN", "operator-secret")
	c, d, store := newDevice(t)
	d.polls = []reply{{code: 202, body: `{"status":"pending"}`}, {code: 200, body: `{"session_token":"` + newSession + `","user":{}}`}}
	ch, err := beginSignIn(t.Context(), c)
	if err != nil || ch.Code != "WDJB-MJHT" || ch.Interval != 5*time.Second || ch.ExpiresIn != 900*time.Second {
		t.Fatalf("challenge: %+v %v", ch, err)
	}
	if got := d.calls("/api/v1/auth/github/device/start")[0].body; got != `{"client":"device"}` {
		t.Errorf("start body %s", got)
	}
	out, err := c.PollSignIn(t.Context(), ch, ch.Interval)
	if err != nil || out.Kind != PollPending || out.Interval != 5*time.Second || out.Wait != 5*time.Second {
		t.Fatalf("first poll: %+v %v", out, err)
	}
	if got := d.calls("/api/v1/auth/github/device/poll")[0].body; got != `{"handle":"opaque-handle"}` {
		t.Errorf("poll body %s", got)
	}
	out, err = c.PollSignIn(t.Context(), ch, ch.Interval)
	if err != nil || out.Kind != PollApproved {
		t.Fatalf("second poll: %+v %v", out, err)
	}
	if _, found, _ := store.Load(c.origin); found {
		t.Fatal("saved before the instance check")
	}
	id, err := c.FinishSignIn(t.Context(), factoryA, out.Session)
	if err != nil || id.Name != "Ada" || id.Role != "member" || id.Login != "ada" {
		t.Fatalf("identity: %+v %v", id, err)
	}
	if got, found, _ := store.Load(c.origin); !found || got != newSession {
		t.Error("session not saved")
	}
	if me := d.calls("/api/v1/auth/me"); len(me) != 1 || me[0].session != newSession {
		t.Errorf("identity read: %+v", me)
	}
	for _, r := range d.requests {
		if r.operator != "" {
			t.Errorf("operator token sent to %s", r.path)
		}
	}
}

func TestBeginSignInRefusesWhatItCannotUse(t *testing.T) {
	for name, tc := range map[string]struct {
		status, start string
		want          error
	}{
		"sign-in off":         {statusJSON(false, false, factoryA), startBody, ErrSignInOff},
		"device flow off":     {statusJSON(true, false, factoryA), startBody, ErrSignInOff},
		"status not boolean":  {`{"signin_enabled":"yes","device_flow_enabled":true,"instance_id":"` + factoryA + `"}`, startBody, ErrSchema},
		"instance not a UUID": {statusJSON(true, true, "factory"), startBody, ErrSchema},
		"code with a space":   {statusJSON(true, true, factoryA), `{"user_code":"AB CD","handle":"h","interval":5,"expires_in":9}`, ErrSchema},
		"escape in the code":  {statusJSON(true, true, factoryA), `{"user_code":"AB\u001b-CDEF","handle":"h","interval":5,"expires_in":9}`, ErrSchema},
		"blank handle":        {statusJSON(true, true, factoryA), `{"user_code":"ABCD-EFGH","handle":" ","interval":5,"expires_in":9}`, ErrSchema},
		"zero interval":       {statusJSON(true, true, factoryA), `{"user_code":"ABCD-EFGH","handle":"h","interval":0,"expires_in":9}`, ErrSchema},
		"text lifetime":       {statusJSON(true, true, factoryA), `{"user_code":"ABCD-EFGH","handle":"h","interval":5,"expires_in":"9"}`, ErrSchema},
	} {
		t.Run(name, func(t *testing.T) {
			c, d, _ := newDevice(t)
			d.status, d.start = tc.status, reply{code: 200, body: tc.start}
			if _, err := beginSignIn(t.Context(), c); !errors.Is(err, tc.want) {
				t.Fatalf("got %v", err)
			}
		})
	}
}

func TestPollIntervalRules(t *testing.T) {
	const sec = time.Second
	retry := func(v string) map[string]string { return map[string]string{"Retry-After": v} }
	tooMany := `{"detail":"too_many_signin_attempts"}`
	for name, tc := range map[string]struct {
		poll                  reply
		start, interval, wait time.Duration
	}{
		"202 without a body":                {reply{code: 202}, 5 * sec, 5 * sec, 5 * sec},
		"202 slow_down raises the interval": {reply{code: 202, body: `{"status":"slow_down","interval_seconds":12}`}, 5 * sec, 12 * sec, 12 * sec},
		"202 slow_down below the interval":  {reply{code: 202, body: `{"status":"slow_down","interval_seconds":3}`}, 10 * sec, 15 * sec, 15 * sec},
		"202 slow_down without a number":    {reply{code: 202, body: `{"status":"slow_down"}`}, 10 * sec, 15 * sec, 15 * sec},
		"429 slow_down adds five seconds":   {reply{code: 429, body: `{"detail":"slow_down"}`}, 5 * sec, 10 * sec, 10 * sec},
		"429 slow_down with Retry-After":    {reply{code: 429, body: `{"detail":"slow_down"}`, headers: retry("40")}, 5 * sec, 10 * sec, 40 * sec},
		"too many attempts waits as told":   {reply{code: 429, body: tooMany, headers: retry("30")}, 5 * sec, 5 * sec, 30 * sec},
		"too many attempts, no header":      {reply{code: 429, body: tooMany}, 5 * sec, 5 * sec, 5 * sec},
		"too many attempts, short wait":     {reply{code: 429, body: tooMany, headers: retry("1")}, 5 * sec, 5 * sec, 5 * sec},
		"too many attempts, bad header":     {reply{code: 429, body: tooMany, headers: retry("soon")}, 5 * sec, 5 * sec, 5 * sec},
		"too many attempts, huge wait":      {reply{code: 429, body: tooMany, headers: retry("999999")}, 5 * sec, 5 * sec, time.Hour},
	} {
		t.Run(name, func(t *testing.T) {
			c, d, _ := newDevice(t)
			d.polls = []reply{tc.poll}
			ch, _ := beginSignIn(t.Context(), c)
			out, err := c.PollSignIn(t.Context(), ch, tc.start)
			if err != nil || out.Kind != PollPending || out.Interval != tc.interval || out.Wait != tc.wait {
				t.Fatalf("got %+v %v; want interval %v wait %v", out, err, tc.interval, tc.wait)
			}
		})
	}
}

func TestPollKeepsTheCodeOnServerAndNetworkErrors(t *testing.T) {
	for _, status := range []int{500, 502, 503} {
		c, d, _ := newDevice(t)
		d.polls = []reply{{code: status, body: "bad gateway"}}
		ch, _ := beginSignIn(t.Context(), c)
		if out, err := c.PollSignIn(t.Context(), ch, 5*time.Second); err != nil || out.Kind != PollPending || out.Wait != 5*time.Second {
			t.Errorf("%d: %+v %v", status, out, err)
		}
	}
	c, _, _ := newDevice(t)
	ch, _ := beginSignIn(t.Context(), c)
	c.http.Transport = transportFunc(func(*http.Request) (*http.Response, error) { return nil, errors.New("connection reset") })
	if out, err := c.PollSignIn(t.Context(), ch, 5*time.Second); err != nil || out.Kind != PollPending {
		t.Errorf("network error: %+v %v", out, err)
	}
}

func TestPollStopsWithAReason(t *testing.T) {
	for name, tc := range map[string]struct {
		poll   reply
		reason string
	}{
		"gone":              {reply{code: 410}, reasonExpired},
		"invalid handle":    {reply{code: 400, body: `{"detail":"github_state_invalid"}`}, reasonExpired},
		"denied":            {reply{code: 403, body: `{"detail":"access_denied"}`}, reasonDenied},
		"other refusal":     {reply{code: 403, body: `{"detail":"signin_forbidden"}`}, reasonRefused},
		"approved no token": {reply{code: 200, body: `{"user":{}}`}, reasonFailed},
		"approved blank":    {reply{code: 200, body: `{"session_token":" "}`}, reasonFailed},
	} {
		t.Run(name, func(t *testing.T) {
			c, d, _ := newDevice(t)
			d.polls = []reply{tc.poll}
			ch, _ := beginSignIn(t.Context(), c)
			if out, err := c.PollSignIn(t.Context(), ch, 5*time.Second); err != nil || out.Kind != PollStopped || out.Reason != tc.reason {
				t.Fatalf("got %+v %v", out, err)
			}
		})
	}
	c, _, _ := newDevice(t)
	ch, _ := beginSignIn(t.Context(), c)
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := c.PollSignIn(ctx, ch, 5*time.Second); !errors.Is(err, context.Canceled) {
		t.Errorf("cancelled poll: %v", err)
	}
}

func TestWrongFactorySavesNothingAndSignsOut(t *testing.T) {
	c, d, store := newDevice(t)
	d.me[newSession] = reply{code: 200, body: meJSON(factoryB)}
	if _, err := c.FinishSignIn(t.Context(), factoryA, NewSession{newSession}); !errors.Is(err, ErrWrongFactory) {
		t.Fatalf("got %v", err)
	}
	if _, found, _ := store.Load(c.origin); found {
		t.Error("a session from another factory was saved")
	}
	if out := d.calls("/api/v1/auth/sign-out"); len(out) != 1 || out[0].session != newSession {
		t.Errorf("sign-out request: %+v", out)
	}
}

func TestSessionIsSignedOutWhenItCannotBeSaved(t *testing.T) {
	c, d, _ := newDevice(t)
	blocked := filepath.Join(t.TempDir(), "file")
	if err := os.WriteFile(blocked, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	c.sessions = FileSessionStore(filepath.Join(blocked, "sessions.json")) // its parent is a file
	if _, err := c.FinishSignIn(t.Context(), factoryA, NewSession{newSession}); err == nil || strings.Contains(err.Error(), newSession) {
		t.Fatalf("got %v", err)
	}
	if out := d.calls("/api/v1/auth/sign-out"); len(out) != 1 || out[0].session != newSession {
		t.Errorf("an unsaved session stayed valid: %+v", out)
	}
}

func TestFinishSavesNothingWhenTheIdentityReadFails(t *testing.T) {
	for name, me := range map[string]reply{
		"unauthorized": {code: 401},
		"server error": {code: 500},
		"bad identity": {code: 200, body: `{"display_name":"Ada","role":"owner","instance_id":"` + factoryA + `"}`},
		"no instance":  {code: 200, body: `{"display_name":"Ada","role":"member"}`},
	} {
		t.Run(name, func(t *testing.T) {
			c, d, store := newDevice(t)
			d.me[newSession] = me
			if _, err := c.FinishSignIn(t.Context(), factoryA, NewSession{newSession}); err == nil {
				t.Fatal("finished")
			}
			if _, found, _ := store.Load(c.origin); found {
				t.Error("saved a session that failed the check")
			}
		})
	}
}

func TestReadsCarryTheStoredSessionAndDropItOn401(t *testing.T) {
	t.Setenv("SYNTH_CITY_OPERATOR_TOKEN", "operator-secret")
	c, d, store := newDevice(t)
	store.Save(c.origin, "stored-session")
	store.Save("https://other.example:443", "other-session")
	if _, err := c.Teams(t.Context()); err != nil {
		t.Fatal(err)
	}
	if got := d.calls("/api/v1/agent-teams/presets")[0]; got.session != "stored-session" || got.operator != "" {
		t.Fatalf("read headers: %+v", got)
	}
	if c.SignInNeeded() {
		t.Error("sign-in flagged without a 401")
	}
	c.http.Transport = transportFunc(func(r *http.Request) (*http.Response, error) {
		return &http.Response{StatusCode: 401, Body: io.NopCloser(strings.NewReader(`{"detail":"user_session_invalid"}`)), Header: http.Header{}, Request: r}, nil
	})
	_, err := c.Teams(t.Context())
	var he *HTTPError
	if !errors.Is(err, ErrSignInNeeded) || !errors.As(err, &he) || he.Status != 401 {
		t.Fatalf("got %v", err)
	}
	if _, found, _ := store.Load(c.origin); found {
		t.Error("the rejected session was kept")
	}
	if got, found, _ := store.Load("https://other.example:443"); !found || got != "other-session" {
		t.Error("another origin's session was touched")
	}
	if !c.SignInNeeded() {
		t.Error("sign-in not flagged")
	}
}

func TestSlowUnauthorizedReadKeepsANewerSession(t *testing.T) {
	c, _, store := newDevice(t)
	store.Save(c.origin, "old-session")
	c.http.Transport = transportFunc(func(r *http.Request) (*http.Response, error) {
		store.Save(c.origin, "newer-session") // sign-in finishes while this read is in flight
		return &http.Response{StatusCode: 401, Body: io.NopCloser(strings.NewReader(`{}`)), Header: http.Header{}, Request: r}, nil
	})
	_, err := c.Teams(t.Context())
	var he *HTTPError
	if !errors.As(err, &he) || he.Status != 401 || errors.Is(err, ErrSignInNeeded) {
		t.Fatalf("got %v", err)
	}
	if got, found, _ := store.Load(c.origin); !found || got != "newer-session" {
		t.Error("a 401 for the old session deleted the new one")
	}
	if c.SignInNeeded() {
		t.Error("sign-in flagged although a newer session exists")
	}
}

func TestIdentityFailureSignsOutTheNewSessionExceptOn401(t *testing.T) {
	cancelled, cancel := context.WithCancel(t.Context())
	cancel()
	for name, tc := range map[string]struct {
		me   reply
		ctx  context.Context
		want int
	}{
		"server error": {reply{code: 500}, t.Context(), 1},
		"bad body":     {reply{code: 200, body: `[]`}, t.Context(), 1},
		"cancelled":    {reply{code: 200, body: meJSON(factoryA)}, cancelled, 1},
		"unauthorized": {reply{code: 401}, t.Context(), 0},
	} {
		t.Run(name, func(t *testing.T) {
			c, d, _ := newDevice(t)
			d.me[newSession] = tc.me
			if _, err := c.FinishSignIn(tc.ctx, factoryA, NewSession{newSession}); err == nil {
				t.Fatal("finished")
			}
			out := d.calls("/api/v1/auth/sign-out")
			if len(out) != tc.want || (tc.want == 1 && out[0].session != newSession) {
				t.Errorf("sign-out requests: %+v", out)
			}
		})
	}
}

// staleLoads answers every Load with an old session, as a read that started
// before a newer session was saved would see it.
type staleLoads struct {
	SessionStore
	old string
}

func (s staleLoads) Load(string) (string, bool, error) { return s.old, true, nil }

func TestRejectedSessionIsDeletedAtomicallyOrNotAtAll(t *testing.T) {
	c, _, store := newDevice(t)
	store.Save(c.origin, "newer-session")
	c.sessions = staleLoads{store, "old-session"}
	c.http.Transport = transportFunc(func(r *http.Request) (*http.Response, error) {
		return &http.Response{StatusCode: 401, Body: io.NopCloser(strings.NewReader(`{}`)), Header: http.Header{}, Request: r}, nil
	})
	if _, err := c.Teams(t.Context()); err == nil {
		t.Fatal("no error")
	}
	if got, found, _ := store.Load(c.origin); !found || got != "newer-session" {
		t.Error("a 401 for the old session deleted the newer one")
	}
}

type closeHook struct {
	io.Reader
	then func()
}

func (c closeHook) Close() error { c.then(); return nil }

func TestEscWhileTheIdentityIsReadKeepsNoSession(t *testing.T) {
	c, d, store := newDevice(t)
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	c.http.Transport = transportFunc(func(r *http.Request) (*http.Response, error) {
		if r.Body == nil {
			r.Body = http.NoBody
		}
		rec := httptest.NewRecorder()
		d.handler(rec, r)
		resp := rec.Result()
		if r.URL.Path == "/api/v1/auth/me" {
			resp.Body = closeHook{resp.Body, cancel} // Esc arrives once the answer is read
		}
		return resp, nil
	})
	if _, err := c.FinishSignIn(ctx, factoryA, NewSession{newSession}); !errors.Is(err, context.Canceled) {
		t.Fatalf("got %v", err)
	}
	if _, found, _ := store.Load(c.origin); found {
		t.Error("a cancelled sign-in kept its session")
	}
	if out := d.calls("/api/v1/auth/sign-out"); len(out) != 1 || out[0].session != newSession {
		t.Errorf("the session was not signed out: %+v", out)
	}
}

func TestUnauthorizedReadWithoutSessionFlagsOnlyWhenSignInIsOn(t *testing.T) {
	for _, on := range []bool{true, false} {
		c, d, _ := newDevice(t)
		d.status = statusJSON(on, true, factoryA)
		c.http.Transport = transportFunc(func(r *http.Request) (*http.Response, error) {
			if r.URL.Path == statusPath {
				return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(d.status)), Header: http.Header{}, Request: r}, nil
			}
			return &http.Response{StatusCode: 401, Body: io.NopCloser(strings.NewReader(`{}`)), Header: http.Header{}, Request: r}, nil
		})
		_, err := c.Teams(t.Context())
		var he *HTTPError
		if !errors.As(err, &he) || he.Status != 401 || errors.Is(err, ErrSignInNeeded) {
			t.Fatalf("sign-in %v: error changed: %v", on, err)
		}
		if c.SignInNeeded() != on {
			t.Errorf("sign-in %v: flag %v", on, c.SignInNeeded())
		}
	}
}

func TestSignOutDeletesLocallyWhateverTheControllerSays(t *testing.T) {
	for name, tc := range map[string]struct {
		out     reply
		network bool
		fails   bool
	}{
		"success":         {out: reply{code: 204}},
		"already ended":   {out: reply{code: 401}},
		"server error":    {out: reply{code: 500}, fails: true},
		"network failure": {network: true, fails: true},
	} {
		t.Run(name, func(t *testing.T) {
			c, d, store := newDevice(t)
			d.signOut = tc.out
			store.Save(c.origin, "stored-session")
			store.Save("https://other.example:443", "other-session")
			if tc.network {
				c.http.Transport = transportFunc(func(*http.Request) (*http.Response, error) { return nil, errors.New("down") })
			}
			if err := c.SignOut(t.Context()); (err != nil) != tc.fails {
				t.Fatalf("got %v", err)
			}
			if _, found, _ := store.Load(c.origin); found {
				t.Error("session kept after sign-out")
			}
			if _, found, _ := store.Load("https://other.example:443"); !found {
				t.Error("another origin's session was deleted")
			}
			if c.SignInNeeded() {
				t.Error("sign-out flagged sign-in as needed")
			}
		})
	}
	c, d, _ := newDevice(t)
	if err := c.SignOut(t.Context()); err != nil || len(d.calls("/api/v1/auth/sign-out")) != 0 {
		t.Errorf("sign-out without a session: %v", err)
	}
}

func TestNewSessionNeverPrints(t *testing.T) {
	s := NewSession{newSession}
	for _, text := range []string{fmt.Sprint(s), fmt.Sprintf("%v %+v %#v %s %q", s, s, s, s, s), fmt.Sprint(PollOutcome{Session: s}), fmt.Sprintf("%+v", PollOutcome{Session: s})} {
		if strings.Contains(text, newSession) {
			t.Errorf("printed the session: %s", text)
		}
	}
	c, d, _ := newDevice(t)
	d.me[newSession] = reply{code: 500, body: newSession}
	if _, err := c.FinishSignIn(t.Context(), factoryA, s); err == nil || strings.Contains(err.Error(), newSession) {
		t.Errorf("error text: %v", err)
	}
}

func TestErrorCodesAcceptBothDetailShapes(t *testing.T) {
	for body, want := range map[string]string{
		`{"detail":"not_team_director"}`:       "not_team_director",
		`{"detail":{"code":"invalid_filter"}}`: "invalid_filter",
		`{"detail":{"code":"made_up"}}`:        "",
		`{"detail":"made_up"}`:                 "",
		`{"detail":["not_team_director"]}`:     "",
		`not json`:                             "",
	} {
		c := serve(t, func(w http.ResponseWriter, r *http.Request) { http.Error(w, body, 403) })
		_, err := c.Teams(t.Context())
		var he *HTTPError
		if !errors.As(err, &he) || he.Code != want {
			t.Errorf("%s: got %+v", body, he)
		}
	}
	var he error = &HTTPError{Status: 403, Code: "not_team_director"}
	if !strings.Contains(he.Error(), "Read only: you do not direct this team") {
		t.Errorf("text: %v", he)
	}
}
