package tui

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	tea "charm.land/bubbletea/v2"

	"synth.local/client/internal/factory"
)

// signing is a fake client that can sign in. It records its calls and holds no session.
type signing struct {
	*script
	begin      factory.Challenge
	beginErr   error
	polls      []factory.PollOutcome
	finishErr  error
	signOutErr error
	identity   factory.Identity
	identityOK bool
	needed     bool
	localOnly  bool
	both       bool
	code       string
	calls      []string
	pollIn     []time.Duration
}

func (s *signing) SignInOptions(context.Context) (factory.SignInOptions, error) {
	return factory.SignInOptions{Device: !s.localOnly, Local: s.localOnly || s.both}, nil
}
func (s *signing) RedeemLocalCode(_ context.Context, _ factory.SignInOptions, code string) (factory.NewSession, error) {
	s.calls, s.code = append(s.calls, "redeem"), code
	return factory.NewSession{}, nil
}
func (s *signing) StartDevice(context.Context, factory.SignInOptions) (factory.Challenge, error) {
	s.calls = append(s.calls, "begin")
	return s.begin, s.beginErr
}
func (s *signing) PollSignIn(_ context.Context, _ factory.Challenge, interval time.Duration) (factory.PollOutcome, error) {
	s.calls, s.pollIn = append(s.calls, "poll"), append(s.pollIn, interval)
	out := s.polls[0]
	if len(s.polls) > 1 {
		s.polls = s.polls[1:]
	}
	return out, nil
}
func (s *signing) FinishSignIn(context.Context, string, factory.NewSession) (factory.Identity, error) {
	s.calls = append(s.calls, "finish")
	return s.identity, s.finishErr
}
func (s *signing) SignOut(context.Context) error {
	s.calls = append(s.calls, "signout")
	return s.signOutErr
}
func (s *signing) Identity(context.Context) (factory.Identity, bool, error) {
	return s.identity, s.identityOK, nil
}
func (s *signing) DiscardSession(context.Context, factory.NewSession) {
	s.calls = append(s.calls, "discard")
}
func (s *signing) SignInNeeded() bool { return s.needed }

func challenge() factory.Challenge {
	return factory.Challenge{Code: "WDJB-MJHT", Interval: 5 * time.Second, ExpiresIn: 15 * time.Minute}
}

func ada() factory.Identity { return factory.Identity{Name: "Ada", Role: "member"} }

func signingModel(t *testing.T, api *signing) *model {
	t.Helper()
	m, _ := testModel(t, 0)
	api.script = &script{}
	m.client, m.signer = api, api
	m.width, m.height, m.host = 70, 24, "factory.example"
	return m
}

// viewAt renders the screen as it looks at now, not at the wall clock.
func viewAt(m *model, now time.Time) string { return render(m.screen(now)) }

// start opens the panel and delivers the controller's answer to starting.
func start(t *testing.T, m *model, now time.Time) *signInPanel {
	t.Helper()
	cmd := m.key("I", now)
	if cmd == nil || m.signIn == nil {
		t.Fatal("I did not open the panel")
	}
	if m.receiveSignInStarted(cmd().(signInStarted), now) == nil && m.signIn.phase == "code" {
		t.Fatal("no poll was scheduled")
	}
	return m.signIn
}

func TestSignInFlowPollsAtTheControllersPaceThenShowsTheUser(t *testing.T) {
	api := &signing{begin: challenge(), identity: ada(), polls: []factory.PollOutcome{
		{Kind: factory.PollPending, Interval: 8 * time.Second, Wait: 8 * time.Second},
		{Kind: factory.PollApproved},
	}}
	m := signingModel(t, api)
	p := start(t, m, epoch)
	if p.phase != "code" || p.wait != 5*time.Second || !p.expiresAt.Equal(epoch.Add(15*time.Minute)) {
		t.Fatalf("after start: %+v", p)
	}
	view := viewAt(m, epoch)
	for _, want := range []string{factory.DevicePage, "WDJB-MJHT", "Waiting for approval", "expires in 15 min"} {
		if !strings.Contains(view, want) {
			t.Errorf("view lacks %q:\n%s", want, view)
		}
	}
	cmd := m.receiveSignInTick(signInTick{p}, epoch.Add(5*time.Second))
	if m.receiveSignInPolled(cmd().(signInPolled), epoch.Add(5*time.Second)); p.wait != 8*time.Second || p.interval != 8*time.Second {
		t.Fatalf("pending poll: wait %v interval %v", p.wait, p.interval)
	}
	cmd = m.receiveSignInTick(signInTick{p}, epoch.Add(13*time.Second))
	cmd = m.receiveSignInPolled(cmd().(signInPolled), epoch.Add(13*time.Second))
	if p.phase != "confirming" || !strings.Contains(m.view(), "Checking factory") {
		t.Fatalf("not confirming: %s", p.phase)
	}
	refresh := m.receiveSignInFinished(cmd().(signInFinished), epoch.Add(14*time.Second))
	if m.signIn != nil || m.account != "Ada (member)" || refresh == nil || !strings.Contains(m.view(), "Ada (member)") {
		t.Fatalf("not signed in: panel %v account %q", m.signIn, m.account)
	}
	if strings.Join(api.calls, " ") != "begin poll poll finish" || api.pollIn[1] != 8*time.Second {
		t.Errorf("calls %v, intervals %v", api.calls, api.pollIn)
	}
}

func TestSignInEndsAtExpiry(t *testing.T) {
	api := &signing{begin: challenge(), polls: []factory.PollOutcome{{Kind: factory.PollPending, Interval: 5 * time.Second, Wait: 5 * time.Second}}}
	m := signingModel(t, api)
	p := start(t, m, epoch)
	if cmd := m.receiveSignInTick(signInTick{p}, epoch.Add(15*time.Minute)); cmd != nil || p.phase != "failed" || !strings.Contains(p.reason, "expired") {
		t.Fatalf("tick at expiry: %+v", p)
	}
	if len(api.calls) != 1 {
		t.Errorf("polled an expired code: %v", api.calls)
	}
	// A poll that answers after the code expired also ends the flow.
	p = start(t, m, epoch)
	m.receiveSignInPolled(signInPolled{panel: p, out: factory.PollOutcome{Kind: factory.PollPending, Wait: 5 * time.Second}}, epoch.Add(16*time.Minute))
	if p.phase != "failed" || !strings.Contains(p.reason, "expired") {
		t.Errorf("late poll: %+v", p)
	}
}

func TestSignInStopsWithTheReasonAndOffersARetry(t *testing.T) {
	api := &signing{begin: challenge(), polls: []factory.PollOutcome{{Kind: factory.PollStopped, Reason: "Sign-in was denied on GitHub."}}}
	m := signingModel(t, api)
	p := start(t, m, epoch)
	cmd := m.receiveSignInTick(signInTick{p}, epoch.Add(5*time.Second))
	m.receiveSignInPolled(cmd().(signInPolled), epoch.Add(5*time.Second))
	if v := m.view(); p.phase != "failed" || !strings.Contains(v, "Sign-in was denied on GitHub.") || !strings.Contains(v, "I try again") {
		t.Fatalf("failed view:\n%s", v)
	}
	m.key("I", epoch)
	if m.signIn == p || m.signIn.phase != "starting" {
		t.Error("I did not start again")
	}
}

func TestSignInWordsEachWayToFailToStart(t *testing.T) {
	for name, tc := range map[string]struct {
		err  error
		want string
	}{
		"off":      {factory.ErrSignInOff, "Sign-in is off on this controller."},
		"offline":  {fmt.Errorf("%w: request timed out", factory.ErrUnavailable), "Cannot reach the controller."},
		"schema":   {fmt.Errorf("%w: invalid sign-in code", factory.ErrSchema), "unexpected reply"},
		"too many": {&factory.HTTPError{Status: 429, Code: "too_many_signin_attempts"}, "Too many sign-in attempts."},
		"anything": {errors.New("secret detail from the controller"), signInFailed},
	} {
		t.Run(name, func(t *testing.T) {
			api := &signing{beginErr: tc.err}
			m := signingModel(t, api)
			cmd := m.key("I", epoch)
			m.receiveSignInStarted(cmd().(signInStarted), epoch)
			if v := m.view(); m.signIn.phase != "failed" || !strings.Contains(v, tc.want) || strings.Contains(v, "secret detail") {
				t.Errorf("view:\n%s", v)
			}
		})
	}
}

// open presses I and delivers the controller's first answer.
func open(m *model) {
	m.Update(m.key("I", epoch)())
}

func tap(m *model, keys ...string) (cmd tea.Cmd) {
	for _, k := range keys {
		cmd = m.key(k, epoch)
	}
	return cmd
}

func TestSignInOffersEachWayThatCanBeUsed(t *testing.T) {
	const instruction, github = "Run synth-city sign-in on the factory's computer", "Enter with no code"
	for name, tc := range map[string]struct {
		api          *signing
		want, absent []string
		afterEnter   string // the calls after Enter with no code
	}{
		"GitHub only": {&signing{}, []string{factory.DevicePage, "WDJB-MJHT"}, []string{instruction, "Code:"}, "begin"},
		"local only":  {&signing{localOnly: true}, []string{instruction, "Code:"}, []string{github}, ""},
		"both":        {&signing{both: true}, []string{instruction, "Code:", github}, []string{factory.DevicePage}, "begin"},
	} {
		t.Run(name, func(t *testing.T) {
			tc.api.begin = challenge()
			m := signingModel(t, tc.api)
			open(m)
			view := viewAt(m, epoch)
			for _, want := range tc.want {
				if !strings.Contains(view, want) {
					t.Errorf("view lacks %q:\n%s", want, view)
				}
			}
			for _, absent := range tc.absent {
				if strings.Contains(view, absent) {
					t.Errorf("view has %q:\n%s", absent, view)
				}
			}
			if tc.api.localOnly || tc.api.both {
				if len(tc.api.calls) != 0 {
					t.Fatalf("sent before the choice: %v", tc.api.calls)
				}
				if cmd := tap(m, "enter"); cmd != nil {
					m.Update(cmd())
				}
			}
			if got := strings.Join(tc.api.calls, " "); got != tc.afterEnter {
				t.Errorf("calls %q, want %q", got, tc.afterEnter)
			}
		})
	}
}

func TestSignInCodeIsMaskedAndTakesPaste(t *testing.T) {
	api := &signing{both: true, identity: ada()}
	m := signingModel(t, api)
	open(m)
	tap(m, "q", "K", "x", "backspace")
	m.search = &issueSearch{} // a finder under the panel must not get the paste
	m.Update(tea.PasteMsg{Content: "3Xv9\n"})
	view := viewAt(m, epoch)
	if m.quitAsk || m.search.input != "" || !strings.Contains(view, "Code: ••••••\n") {
		t.Fatalf("quit asked %v, finder %q, view:\n%s", m.quitAsk, m.search.input, view)
	}
	tap(m, "ctrl+u", "a", "b")
	m.Update(tea.PasteMsg{Content: "cd\n"})
	p := m.signIn
	cmd := tap(m, "enter")
	if len(p.typed) != 0 || p.phase != "confirming" {
		t.Fatalf("after Enter: phase %s, %d characters kept", p.phase, len(p.typed))
	}
	m.Update(cmd())
	if api.code != "abcd" || strings.Join(api.calls, " ") != "redeem finish" || m.account != "Ada (member)" {
		t.Errorf("code %q, calls %v, account %q", api.code, api.calls, m.account)
	}
}

func TestEscClearsTheTypedCode(t *testing.T) {
	api := &signing{localOnly: true}
	m := signingModel(t, api)
	open(m)
	tap(m, "K", "3")
	p := m.signIn
	tap(m, "esc")
	if m.signIn != nil || p.typed != nil || len(api.calls) != 0 {
		t.Errorf("panel %v, typed %d, calls %v", m.signIn, len(p.typed), api.calls)
	}
}

const (
	codeFactory = "11111111-1111-4111-8111-111111111111"
	otherOne    = "22222222-2222-4222-8222-222222222222"
	codeSession = "new-session-value"
)

// codeController is a fake controller for the real client, on the loopback
// address. It records each sign-in request.
type codeController struct {
	url      string
	older    bool          // a status answer without local_signin_available
	me       string        // the instance that the new session belongs to
	refuse   bool          // the code is not valid
	hold     chan struct{} // when set, the redemption waits here
	redeem   chan struct{} // closed when the redemption arrives
	mu       sync.Mutex
	requests []string
}

func newCodeController(t *testing.T) (*codeController, *factory.Client) {
	t.Helper()
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	d := &codeController{me: codeFactory, redeem: make(chan struct{})}
	server := httptest.NewServer(d)
	t.Cleanup(server.Close)
	d.url = server.URL
	c, err := factory.New(server.URL)
	if err != nil {
		t.Fatal(err)
	}
	return d, c
}

func (d *codeController) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	path, ok := strings.CutPrefix(r.URL.Path, "/api/v1/auth/")
	if !ok {
		w.WriteHeader(http.StatusNotFound)
		return
	}
	body, _ := io.ReadAll(r.Body)
	d.mu.Lock()
	if path == "sign-out" {
		body = []byte(r.Header.Get("X-Synth-City-User-Session"))
	}
	d.requests = append(d.requests, path+" "+string(body))
	d.mu.Unlock()
	switch path {
	case "status":
		local := `"local_signin_available":true,`
		if d.older {
			local = ""
		}
		fmt.Fprintf(w, `{"signin_enabled":true,"device_flow_enabled":true,%s"instance_id":%q}`, local, codeFactory)
	case "local/complete":
		close(d.redeem)
		if d.hold != nil {
			<-d.hold
		}
		if d.refuse {
			w.WriteHeader(http.StatusBadRequest)
			fmt.Fprint(w, `{"detail":"local_code_invalid"}`)
			return
		}
		fmt.Fprintf(w, `{"session_token":%q}`, codeSession)
	case "me":
		fmt.Fprintf(w, `{"display_name":"Ada","role":"member","instance_id":%q}`, d.me)
	case "github/device/start":
		fmt.Fprint(w, `{"user_code":"WDJB-MJHT","handle":"opaque-handle","interval":5,"expires_in":900}`)
	}
}

// holdRedemption makes the redemption wait until release. The test releases it
// at its end too, so a failure does not leave the server waiting.
func (d *codeController) holdRedemption(t *testing.T) (release func()) {
	d.hold = make(chan struct{})
	release = sync.OnceFunc(func() { close(d.hold) })
	t.Cleanup(release)
	return release
}

func (d *codeController) sent() string {
	d.mu.Lock()
	defer d.mu.Unlock()
	return strings.Join(d.requests, "\n")
}

func realModel(t *testing.T, c *factory.Client) *model {
	t.Helper()
	m, _ := testModel(t, 0)
	m.client, m.signer = c, c
	m.width, m.height = 100, 24
	return m
}

// signedIn says whether the client kept a session.
func signedIn(t *testing.T, c *factory.Client) bool {
	t.Helper()
	_, ok, _ := c.Identity(context.Background())
	return ok
}

const signedOutNew = "sign-out " + codeSession

func TestSignInWithALocalCodeAtTheController(t *testing.T) {
	for name, tc := range map[string]struct {
		arrange func(*codeController)
		view    string
		saved   bool
		out     bool // the new session is signed out
	}{
		"accepted":      {func(*codeController) {}, "Signed in as Ada (member)", true, false},
		"wrong factory": {func(d *codeController) { d.me = otherOne }, factory.ErrWrongFactory.Error()[:20], false, true},
		"refused":       {func(d *codeController) { d.refuse = true }, "The code is not valid.", false, false},
	} {
		t.Run(name, func(t *testing.T) {
			d, c := newCodeController(t)
			tc.arrange(d)
			m := realModel(t, c)
			open(m)
			tap(m, "K", "3", "X", "v")
			m.Update(tap(m, "enter")())
			view := viewAt(m, epoch)
			if !strings.Contains(view, tc.view) || strings.Contains(view, "K3Xv") {
				t.Errorf("view:\n%s", view)
			}
			if !strings.Contains(d.sent(), `local/complete {"client":"device","code":"K3Xv"}`) {
				t.Errorf("sent:\n%s", d.sent())
			}
			if out := strings.Contains(d.sent(), signedOutNew); out != tc.out {
				t.Errorf("signed out %v:\n%s", out, d.sent())
			}
			if got := signedIn(t, c); got != tc.saved {
				t.Errorf("session kept: %v", got)
			}
		})
	}
	t.Run("older answer", func(t *testing.T) {
		d, c := newCodeController(t)
		d.older = true
		m := realModel(t, c)
		open(m)
		if v := viewAt(m, epoch); !strings.Contains(v, "WDJB-MJHT") || strings.Contains(v, "Code:") || strings.Contains(d.sent(), "local/") {
			t.Errorf("sent:\n%s\nview:\n%s", d.sent(), v)
		}
	})
}

func TestEscDuringRedemptionEndsTheNewSession(t *testing.T) {
	d, c := newCodeController(t)
	release := d.holdRedemption(t)
	m := realModel(t, c)
	open(m)
	tap(m, "K")
	cmd := tap(m, "enter")
	answer := make(chan tea.Msg)
	go func() { answer <- cmd() }()
	<-d.redeem
	tap(m, "esc")
	release()
	m.Update(<-answer)
	if !strings.Contains(d.sent(), signedOutNew) || signedIn(t, c) || m.account != "" || m.signIn != nil {
		t.Errorf("account %q, sent:\n%s", m.account, d.sent())
	}
}

// output collects what the program draws.
type output struct {
	mu sync.Mutex
	b  strings.Builder
}

func (o *output) Write(p []byte) (int, error) {
	o.mu.Lock()
	defer o.mu.Unlock()
	return o.b.Write(p)
}

func (o *output) waitFor(t *testing.T, text string) {
	t.Helper()
	for range 500 {
		o.mu.Lock()
		found := strings.Contains(o.b.String(), text)
		o.mu.Unlock()
		if found {
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatalf("the screen never showed %q", text)
}

func TestQuitDuringRedemptionWaitsAndEndsTheNewSession(t *testing.T) {
	self, err := os.FindProcess(os.Getpid())
	if err != nil {
		t.Fatal(err)
	}
	for name, quit := range map[string]func(io.Writer){
		"ctrl+c": func(typed io.Writer) { io.WriteString(typed, "\x03") },
		// TERM does not pass the board's quit path. Only Watch cancels before it waits.
		"term": func(io.Writer) { self.Signal(syscall.SIGTERM) },
	} {
		t.Run(name, func(t *testing.T) {
			d, c := newCodeController(t)
			release := d.holdRedemption(t)
			t.Cleanup(func() { setColourProfile(fullColour) }) // the program reports its own
			keys, typed := io.Pipe()
			defer typed.Close()
			screen := &output{}
			ended := make(chan error, 1)
			go func() {
				ended <- Watch(t.Context(), c, factory.Query{}, 0, time.Hour, "", "test", true,
					tea.WithInput(keys), tea.WithOutput(screen), tea.WithWindowSize(100, 24))
			}()
			io.WriteString(typed, "I")
			screen.waitFor(t, "Code:")
			io.WriteString(typed, "K\r")
			<-d.redeem
			quit(typed)
			select {
			case err := <-ended:
				t.Fatalf("the program ended during the redemption: %v", err)
			case <-time.After(500 * time.Millisecond):
			}
			self.Signal(os.Interrupt) // a second interrupt must not end the wait
			time.Sleep(100 * time.Millisecond)
			release()
			select {
			case err := <-ended:
				if err != nil {
					t.Fatal(err)
				}
			case <-time.After(10 * time.Second):
				t.Fatal("the program did not end")
			}
			if !strings.Contains(d.sent(), signedOutNew) || signedIn(t, c) {
				t.Errorf("sent:\n%s", d.sent())
			}
		})
	}
}

func TestEscEndsSignInAndLateAnswersChangeNothing(t *testing.T) {
	api := &signing{begin: challenge(), identity: ada(), polls: []factory.PollOutcome{{Kind: factory.PollApproved}}}
	m := signingModel(t, api)
	p := start(t, m, epoch)
	tick := m.receiveSignInTick(signInTick{p}, epoch.Add(5*time.Second))
	m.key("esc", epoch)
	if m.signIn != nil || p.ctx.Err() == nil {
		t.Fatal("Esc did not end the flow and cancel its context")
	}
	late := tick().(signInPolled) // the poll was in flight and the controller approved it
	if m.receiveSignInTick(signInTick{p}, epoch) != nil || m.signIn != nil {
		t.Error("a late tick restarted the flow")
	}
	discard := m.receiveSignInPolled(late, epoch)
	if discard == nil {
		t.Fatal("an approved session was dropped without being signed out")
	}
	discard()
	if got := strings.Join(api.calls, " "); !strings.HasSuffix(got, "poll discard") || m.signIn != nil {
		t.Errorf("calls %q", got)
	}
	// Esc while checking the factory: Finish saved the session before Esc took effect.
	api.polls = []factory.PollOutcome{{Kind: factory.PollApproved}}
	p = start(t, m, epoch)
	cmd := m.receiveSignInTick(signInTick{p}, epoch.Add(5*time.Second))
	cmd = m.receiveSignInPolled(cmd().(signInPolled), epoch.Add(5*time.Second))
	m.key("esc", epoch)
	if m.receiveSignInFinished(cmd().(signInFinished), epoch) != nil || m.account != "Ada (member)" || m.signIn != nil {
		t.Errorf("the header must show a saved session: %q", m.account)
	}
	api.finishErr = errors.New("cancelled")
	m.account = ""
	p = start(t, m, epoch)
	cmd = m.receiveSignInTick(signInTick{p}, epoch.Add(5*time.Second))
	cmd = m.receiveSignInPolled(cmd().(signInPolled), epoch.Add(5*time.Second))
	m.key("esc", epoch)
	if m.receiveSignInFinished(cmd().(signInFinished), epoch); m.account != "" {
		t.Error("a cancelled sign-in set the header")
	}
}

func TestSignInRefusesAFactoryThatIsNotTheOneDescribed(t *testing.T) {
	for name, tc := range map[string]struct {
		err  error
		want string
	}{
		"wrong factory": {factory.ErrWrongFactory, "This is not the factory the code described"},
		"other failure": {errors.New("private detail"), signInFailed},
	} {
		t.Run(name, func(t *testing.T) {
			api := &signing{begin: challenge(), finishErr: tc.err, polls: []factory.PollOutcome{{Kind: factory.PollApproved}}}
			m := signingModel(t, api)
			p := start(t, m, epoch)
			cmd := m.receiveSignInTick(signInTick{p}, epoch.Add(5*time.Second))
			cmd = m.receiveSignInPolled(cmd().(signInPolled), epoch.Add(5*time.Second))
			m.receiveSignInFinished(cmd().(signInFinished), epoch)
			if v := m.view(); m.account != "" || !strings.Contains(v, tc.want) || strings.Contains(v, "private detail") {
				t.Errorf("account %q, view:\n%s", m.account, v)
			}
		})
	}
}

func TestSignOutClearsTheUserWhateverTheControllerSays(t *testing.T) {
	for name, tc := range map[string]struct {
		err  error
		want string
	}{"confirmed": {nil, "Signed out"}, "not confirmed": {errors.New("down"), "Signed out here · the controller did not confirm"}} {
		t.Run(name, func(t *testing.T) {
			api := &signing{signOutErr: tc.err}
			m := signingModel(t, api)
			m.account = "Ada (member)"
			cmd := m.key("O", epoch)
			if cmd == nil {
				t.Fatal("no sign-out")
			}
			m.receiveSignedOut(cmd().(signedOut), epoch)
			if m.account != "" || m.note != tc.want {
				t.Errorf("account %q note %q", m.account, m.note)
			}
		})
	}
}

func TestHeaderShowsTheUserOnlyWithAStoredSession(t *testing.T) {
	for _, signedIn := range []bool{true, false} {
		api := &signing{identity: ada(), identityOK: signedIn}
		m := signingModel(t, api)
		m.width = 110 // the host, the user and the status need room
		msg := m.readAccount()().(account)
		m.Update(msg)
		if got := strings.Contains(m.view(), "Ada (member)"); got != signedIn {
			t.Errorf("stored session %v: header shows user %v", signedIn, got)
		}
	}
}

func TestSignInNeededLineAndMissingSigner(t *testing.T) {
	api := &signing{needed: true, begin: challenge()}
	m := signingModel(t, api)
	if !strings.Contains(m.view(), signInNeededText) {
		t.Error("no Sign in needed line")
	}
	m.key("I", epoch)
	if strings.Contains(m.view(), signInNeededText) {
		t.Error("the line stayed under the sign-in panel")
	}
	plain, _ := testModel(t, 0)
	plain.width, plain.height = 70, 24
	if cmd := plain.key("I", epoch); cmd != nil || plain.signIn != nil || plain.note != "Sign-in is not available" {
		t.Errorf("a client that cannot sign in: %q", plain.note)
	}
	if strings.Contains(plain.view(), "Sign in needed") {
		t.Error("Sign in needed without a signer")
	}
}

func TestRefusalWords(t *testing.T) {
	for name, tc := range map[string]struct {
		err  error
		want string
	}{
		"session rejected": {fmt.Errorf("%w: %w", factory.ErrSignInNeeded, &factory.HTTPError{Status: 401}), signInNeededText},
		"no session":       {factory.ErrSignInNeeded, signInNeededText},
		"plain 401":        {&factory.HTTPError{Status: http.StatusUnauthorized}, signInNeededText},
		"not the director": {&factory.HTTPError{Status: 403, Code: "not_team_director"}, "Read only: you do not direct this team"},
		"other 403":        {&factory.HTTPError{Status: 403}, "Not allowed · You don’t have permission to view this information."},
		"server error":     {&factory.HTTPError{Status: 500}, ""},
		"nothing":          {nil, ""},
	} {
		if got := refusal(tc.err); got != tc.want {
			t.Errorf("%s: got %q want %q", name, got, tc.want)
		}
	}
}

func TestSupervisorScreenWordsTheRefusals(t *testing.T) {
	for name, tc := range map[string]struct {
		err  error
		want string
	}{
		"sign in needed":   {fmt.Errorf("%w: %w", factory.ErrSignInNeeded, &factory.HTTPError{Status: 401}), signInNeededText},
		"not the director": {&factory.HTTPError{Status: 403, Code: "not_team_director"}, "Read only: you do not direct this team"},
		"operator token":   {factory.ErrSupervisorAuth, "Authentication required · set a valid SYNTH_CITY_OPERATOR_TOKEN"},
	} {
		a := &supervisorPanel{}
		a.err = tc.err
		if rows := strings.Join(a.rows(ink(false), 100, epoch, false), "\n"); !strings.Contains(rows, tc.want) {
			t.Errorf("%s: rows\n%s", name, rows)
		}
	}
}

func TestSignInScreensGolden(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	now := time.Date(2026, 12, 15, 9, 0, 0, 0, time.UTC)
	base := screen{Width: 70, Height: 16, Now: now, Host: "factory.example"}
	base.Height = 8 // the panel needs no more rows
	code := base
	code.signIn = &signInPanel{phase: "code", challenge: challenge(), expiresAt: now.Add(14*time.Minute + 20*time.Second)}
	local := base
	local.Height = 10
	local.signIn = &signInPanel{phase: "local", options: factory.SignInOptions{Device: true, Local: true}, typed: []rune("abcdef")}
	waiting := base
	waiting.signIn = &signInPanel{phase: "confirming"}
	failed := base
	failed.signIn = &signInPanel{phase: "failed", reason: "The code expired. Sign in again for a new code."}
	base.Height = 16
	header := base
	header.Status, header.Account, header.Counts = "Live · 2s", "Ada (member)", map[string]int{"attention": 0}
	needed := base
	needed.Status, needed.SignInNeeded = "Disconnected · 4s · Sign in needed: Factory HTTP 401", true
	for name, s := range map[string]screen{"signin_code": code, "signin_local": local, "signin_waiting": waiting, "signin_failed": failed, "signed_in_header": header, "sign_in_needed": needed} {
		t.Run(name, func(t *testing.T) { assertGolden(t, name, render(s)) })
	}
}

// ignoring is a fake client that knows whether the operator token is ignored.
type ignoring struct {
	*script
	ignored bool
}

func (i *ignoring) OperatorTokenIgnored(context.Context) bool { return i.ignored }

func TestOperatorTokenNoticeShowsOncePerRun(t *testing.T) {
	t.Setenv("SYNTH_CITY_OPERATOR_TOKEN", "operator-secret")
	m, _ := testModel(t, 0)
	m.client = &ignoring{script: &script{}, ignored: true}
	m.tokenNotice = m.client.(tokenNoticer)
	m.width, m.height = 100, 24
	msg := m.checkToken()()
	if msg != tokenIgnored(true) {
		t.Fatalf("got %v", msg)
	}
	m.Update(msg)
	if m.note != tokenIgnoredText || !strings.Contains(viewAt(m, time.Now()), tokenIgnoredText) {
		t.Fatalf("no notice: %q", m.note)
	}
	m.note = ""
	m.Update(msg) // a later answer in the same run says nothing
	if m.note != "" {
		t.Error("the notice repeated")
	}
	if strings.Contains(viewAt(m, time.Now()), "operator-secret") {
		t.Error("the token value is on screen")
	}
}

func TestOperatorTokenNoticeNeedsAClientThatSaysIt(t *testing.T) {
	m, _ := testModel(t, 0) // the fake script cannot say it
	if m.checkToken() != nil {
		t.Error("asked a client that cannot answer")
	}
	m.tokenNotice = &ignoring{script: &script{}}
	m.Update(m.checkToken()())
	if m.note != "" {
		t.Errorf("notice without a report: %q", m.note)
	}
}
