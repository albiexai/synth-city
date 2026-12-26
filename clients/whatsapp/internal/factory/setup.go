// Package factory talks to the connector routes of a Synth City factory on the
// same host.
package factory

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/netip"
	"net/url"
	"strings"
	"time"
)

const setupPath = "/api/v1/conversation/connector/setup"

// Factory is one factory on this host.
type Factory struct {
	base    string
	version string
	client  *http.Client
}

// New takes the factory address, which must be http on a loopback IP with a
// port, and the version of this program. Its error does not repeat the address.
func New(address, version string) (*Factory, error) {
	refused := errors.New("the factory address must be http://<loopback IP>:<port>, for example http://127.0.0.1:8000")
	u, err := url.Parse(address)
	if err != nil || u.Scheme != "http" {
		return nil, refused
	}
	if u.User != nil || (u.Path != "" && u.Path != "/") || u.RawQuery != "" || u.ForceQuery || u.Fragment != "" {
		return nil, refused
	}
	// A name, also "localhost", is not an IP address and is refused here.
	host, err := netip.ParseAddrPort(u.Host)
	if err != nil || !host.Addr().IsLoopback() || host.Addr().Zone() != "" || host.Port() == 0 {
		return nil, refused
	}
	return &Factory{
		base:    "http://" + host.String(),
		version: version,
		client: &http.Client{
			Timeout:   10 * time.Second,
			Transport: &http.Transport{Proxy: nil},
			// The token goes to this address only.
			CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
		},
	}, nil
}

// Setup is the factory's answer to a set-up check.
type Setup struct {
	OwnNumber    bool // the owner's own number, else a separate one
	AccountBound bool
}

// ValidToken says that a token has text, and only characters that a request
// header takes as they are: no space and no line break.
func ValidToken(token string) bool {
	return token != "" && !strings.ContainsFunc(token, func(r rune) bool { return r <= ' ' || r > '~' })
}

// CheckSetup asks the factory whether it takes this token, and which number
// mode it has. It binds nothing. Its errors repeat neither the token nor the
// answer.
func (f *Factory) CheckSetup(ctx context.Context, token string) (Setup, error) {
	if !ValidToken(token) {
		return Setup{}, errors.New("the token is empty or has a character that a token cannot have")
	}
	body, err := json.Marshal(map[string]any{"protocol": Protocol, "version": f.version})
	if err != nil {
		return Setup{}, err
	}
	request, err := http.NewRequestWithContext(ctx, http.MethodPost, f.base+setupPath, bytes.NewReader(body))
	if err != nil {
		return Setup{}, err
	}
	request.Header.Set("Authorization", "Bearer "+token)
	request.Header.Set("Content-Type", "application/json")

	response, err := f.client.Do(request)
	if err != nil {
		// The cause can quote what the other side sent, so it is left out.
		return Setup{}, fmt.Errorf("Synth City did not answer at %s", f.base)
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusOK {
		return Setup{}, refusal(response.StatusCode)
	}
	var answer struct {
		OwnNumber    *bool `json:"own_number"`
		AccountBound *bool `json:"account_bound"`
	}
	// A missing field must not read as "separate number" or "not bound".
	if err := json.NewDecoder(io.LimitReader(response.Body, 1<<16)).Decode(&answer); err != nil || answer.OwnNumber == nil || answer.AccountBound == nil {
		return Setup{}, errors.New("Synth City sent an answer that is not a set-up answer")
	}
	return Setup{OwnNumber: *answer.OwnNumber, AccountBound: *answer.AccountBound}, nil
}

// refusal explains a status other than 200 with a fixed text.
func refusal(status int) error {
	switch status {
	case http.StatusUnauthorized:
		return errors.New("Synth City refused the token")
	case http.StatusForbidden:
		return errors.New("Synth City accepts a connector only from its own host, without a proxy")
	case http.StatusNotFound, http.StatusMethodNotAllowed:
		// A factory with web files answers a missing POST route with 405.
		return errors.New("this factory has no connector route; Synth City 4.7 or later is needed")
	case http.StatusConflict:
		return errors.New("WhatsApp is off in this factory")
	case http.StatusUpgradeRequired:
		return fmt.Errorf("Synth City does not support protocol %d of this connector", Protocol)
	}
	return fmt.Errorf("Synth City answered with status %d", status)
}
