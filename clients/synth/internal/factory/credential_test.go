package factory

import (
	"errors"
	"net/http"
	"testing"
)

func TestMissingCredentialKeepsEndpointErrors(t *testing.T) {
	c := serve(t, func(http.ResponseWriter, *http.Request) { t.Error("sent request without credential") })
	// The configured source is authoritative even if the old environment variable exists.
	t.Setenv("SYNTH_CITY_OPERATOR_TOKEN", "unused-fixture")
	c.credential = func() (string, string) { return "", "" }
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
	c.credential = func() (string, string) { return "Authorization", "test-marker" }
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
		c.credential = func() (string, string) { return "Authorization", "test-marker" }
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
