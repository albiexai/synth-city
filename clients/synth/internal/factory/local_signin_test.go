package factory

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"path/filepath"
	"strings"
	"testing"
)

const localCode = "K3Xv9q-Lm2Pz_7RtYbNc4Hd8Wf1Js0A"

// localStatus is a v4.7 status answer with the switch on.
func localStatus(device, local bool) string {
	return fmt.Sprintf(`{"signin_enabled":true,"device_flow_enabled":%t,"local_signin_available":%t,"instance_id":%q}`, device, local, factoryA)
}

// answering is a client for server that never touches the network.
func answering(t *testing.T, server string, handle func(*http.Request) (int, string)) *Client {
	t.Helper()
	c, err := New(server)
	if err != nil {
		t.Fatal(err)
	}
	c.sessions = FileSessionStore(filepath.Join(t.TempDir(), "sessions.json"))
	c.http.Transport = transportFunc(func(r *http.Request) (*http.Response, error) {
		status, body := handle(r)
		return &http.Response{StatusCode: status, Body: io.NopCloser(strings.NewReader(body)), Header: http.Header{}, Request: r}, nil
	})
	return c
}

func TestSignInOptionsOffersTheWaysThatThisAddressCanUse(t *testing.T) {
	const here, away = "http://127.0.0.1:8000", "https://factory.example"
	for _, tc := range []struct {
		name, server, status string
		device, local        bool
		err                  error
	}{
		{"GitHub only", here, localStatus(true, false), true, false, nil},
		{"local only", here, localStatus(false, true), false, true, nil},
		{"both", "http://localhost:5173", localStatus(true, true), true, true, nil},
		{"both on IPv6", "http://[::1]:8000", localStatus(true, true), true, true, nil},
		{"no code to another address", away, localStatus(true, true), true, false, nil},
		{"no way at this address", away, localStatus(false, true), false, false, ErrNoSignInWay},
		{"no way at all", here, localStatus(false, false), false, false, ErrNoSignInWay},
		{"older answer", here, statusJSON(true, true, factoryA), true, false, nil},
		{"older answer without a way", here, statusJSON(true, false, factoryA), false, false, ErrSignInOff},
		{"sign-in off", here, statusJSON(false, false, factoryA), false, false, ErrSignInOff},
		{"local not boolean", here, `{"signin_enabled":true,"device_flow_enabled":true,"local_signin_available":"yes","instance_id":"` + factoryA + `"}`, false, false, ErrSchema},
	} {
		t.Run(tc.name, func(t *testing.T) {
			c := answering(t, tc.server, func(r *http.Request) (int, string) {
				if r.URL.Path != statusPath {
					t.Errorf("reading the options sent %s", r.URL.Path) // GitHub waits for the choice
				}
				return 200, tc.status
			})
			o, err := c.SignInOptions(t.Context())
			if !errors.Is(err, tc.err) {
				t.Fatalf("error %v, want %v", err, tc.err)
			}
			if err == nil && (o != SignInOptions{Instance: factoryA, Device: tc.device, Local: tc.local}) {
				t.Errorf("options %+v", o)
			}
		})
	}
	c := answering(t, here, func(*http.Request) (int, string) { return 200, localStatus(true, true) })
	c.expectedID = factoryB
	if _, err := c.SignInOptions(t.Context()); !errors.Is(err, ErrWrongFactory) {
		t.Errorf("wrong factory: %v", err)
	}
}

func TestRedeemLocalCodeSendsTheCodeOnlyToThisComputer(t *testing.T) {
	var sent []string
	handle := func(r *http.Request) (int, string) {
		body, _ := io.ReadAll(r.Body)
		sent = append(sent, r.Method+" "+r.URL.Path+" "+string(body))
		return 200, `{"session_token":"` + newSession + `","user":{}}`
	}
	here := answering(t, "http://127.0.0.1:8000", handle)
	s, err := here.RedeemLocalCode(t.Context(), SignInOptions{Instance: factoryA, Local: true}, " "+localCode+"\n")
	if err != nil || s.token != newSession {
		t.Fatalf("redeem: %v %v", s, err)
	}
	if want := `POST /api/v1/auth/local/complete {"client":"device","code":"` + localCode + `"}`; len(sent) != 1 || sent[0] != want {
		t.Errorf("sent %q", sent)
	}
	sent = nil
	away := answering(t, "https://factory.example", handle)
	if _, err := away.RedeemLocalCode(t.Context(), SignInOptions{Instance: factoryA, Local: true}, localCode); !errors.Is(err, ErrNoSignInWay) || len(sent) != 0 {
		t.Errorf("another address: %v, sent %q", err, sent)
	}
}

func TestRedeemLocalCodeWordsEachRefusalWithoutTheCode(t *testing.T) {
	for _, tc := range []struct {
		status     int
		body, want string
	}{
		{400, `{"detail":"local_code_invalid"}`, "The code is not valid. Run synth-city sign-in for a new code."},
		{403, `{"detail":"local_signin_requires_local_request"}`, "Use localhost on the factory's computer."},
		{404, `{"detail":"signin_not_configured"}`, "Local sign-in is off on this controller."},
		{422, `{"detail":[{"input":"` + localCode + `"}]}`, "Factory HTTP 422"},
		{200, `{"session_token":" ","code":"` + localCode + `"}`, "invalid sign-in result"},
	} {
		c := answering(t, "http://127.0.0.1:8000", func(*http.Request) (int, string) { return tc.status, tc.body })
		_, err := c.RedeemLocalCode(t.Context(), SignInOptions{Instance: factoryA, Local: true}, localCode)
		if err == nil || !strings.Contains(err.Error(), tc.want) || strings.Contains(err.Error(), localCode) {
			t.Errorf("%d: %v", tc.status, err)
		}
	}
}

// Esc can come while the controller makes the session. The client waits for it and signs it out.
func TestRedeemLocalCodeThatIsCancelledEndsTheNewSession(t *testing.T) {
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	var signedOut string
	c := answering(t, "http://127.0.0.1:8000", func(r *http.Request) (int, string) {
		if r.URL.Path == "/api/v1/auth/sign-out" {
			signedOut = r.Header.Get(sessionHeader)
			return 204, ""
		}
		cancel()
		if r.Context().Err() != nil {
			t.Error("the request was cancelled, so its session would stay valid")
		}
		return 200, `{"session_token":"` + newSession + `","user":{}}`
	})
	s, err := c.RedeemLocalCode(ctx, SignInOptions{Instance: factoryA, Local: true}, localCode)
	if !errors.Is(err, context.Canceled) || s != (NewSession{}) || signedOut != newSession {
		t.Errorf("session %v, error %v, signed out %t", s, err, signedOut != "")
	}
}
