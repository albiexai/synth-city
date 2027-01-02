package factory

import (
	"context"
	"errors"
	"os"
)

var (
	errNoCredential = errors.New("controller credential required")

	// ErrSignInNeeded means the controller requires sign-in and this client holds no session for it.
	ErrSignInNeeded = errors.New("Sign in needed")
	// ErrSignInUnknown means the client could not learn whether the controller requires sign-in.
	// It sends no credential in that case.
	ErrSignInUnknown = errors.New("Sign-in state unknown")
)

const (
	operatorHeader = "X-Synth-City-Operator-Token"
	sessionHeader  = "X-Synth-City-User-Session"
	statusPath     = "/api/v1/auth/status"
	healthPath     = "/health"
)

// A source supplies one HTTP header per authenticated controller request. An empty
// value means no credential. A source may refuse the request with an error. Sources
// do not choose destinations or send authenticated requests.
type credentialSource func(ctx context.Context) (header, value string, err error)

func operatorToken() string { return os.Getenv("SYNTH_CITY_OPERATOR_TOKEN") }

// credentialFor is the source New installs. A stored session for this origin
// always wins and the operator token is then never read. Without a session, the
// operator token goes out only to a v4.6 controller with sign-in off. Every other
// controller needs a session; a state the client cannot establish sends nothing.
func (c *Client) credentialFor(ctx context.Context) (string, string, error) {
	session, found, err := c.sessions.Load(c.origin)
	if err != nil {
		return "", "", err
	}
	if found {
		return sessionHeader, session, nil
	}
	needed, err := c.sessionNeeded(ctx)
	if err != nil {
		return "", "", err
	}
	if needed {
		return "", "", ErrSignInNeeded
	}
	return operatorHeader, operatorToken(), nil
}

// OperatorTokenIgnored says that SYNTH_CITY_OPERATOR_TOKEN is set and this
// client will not send it: a session is stored for this origin, or the
// controller needs one. A state it cannot establish is false: the TUI
// then says nothing it cannot back. It never returns the token.
func (c *Client) OperatorTokenIgnored(ctx context.Context) bool {
	if operatorToken() == "" {
		return false
	}
	_, found, err := c.sessions.Load(c.origin)
	if err != nil {
		return false
	}
	if found {
		return true
	}
	needed, err := c.sessionNeeded(ctx)
	return err == nil && needed
}

// sessionNeeded says that the controller takes no operator token from this
// client. Only "sign-in off" from a controller whose /health shows a 4.6 version
// says otherwise. v4.6 shows its version there only with sign-in off. Delete the
// operator token path in v4.8, when v4.6 is no longer supported.
func (c *Client) sessionNeeded(ctx context.Context) (bool, error) {
	on, err := c.signinRequired(ctx)
	if err != nil || on {
		return on, err
	}
	// Like "off", the version is never kept: the controller can be upgraded.
	raw, err := c.getJSON(ctx, healthPath, nil, false)
	if err != nil {
		if ctx.Err() != nil {
			return false, ctx.Err()
		}
		return false, ErrSignInUnknown
	}
	health, ok := decodeObject(raw)
	if !ok {
		return false, ErrSignInUnknown
	}
	label, _ := health["version"].(string)
	major, minor, ok := releaseLine(label)
	return !(ok && major == 4 && minor == 6), nil
}

// signinRequired reads the controller's sign-in state. "On" is kept for the life
// of the client. "Off" is never kept, and neither is an unknown state.
func (c *Client) signinRequired(ctx context.Context) (bool, error) {
	c.mu.Lock()
	known := c.signinOn
	c.mu.Unlock()
	if known {
		return true, nil
	}
	raw, err := c.getJSON(ctx, statusPath, nil, false)
	if err != nil {
		if ctx.Err() != nil {
			return false, ctx.Err()
		}
		return false, ErrSignInUnknown
	}
	status, ok := decodeObject(raw)
	enabled, isBool := status["signin_enabled"].(bool)
	if !ok || !isBool {
		return false, ErrSignInUnknown
	}
	if enabled {
		c.mu.Lock()
		c.signinOn = true
		c.mu.Unlock()
	}
	return enabled, nil
}
