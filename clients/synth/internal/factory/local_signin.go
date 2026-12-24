package factory

import (
	"context"
	"errors"
	"net"
	"strings"
)

// Local sign-in trades a one-time code, made on the factory's computer, for a
// session. The code goes only to this computer, and no error ever holds it.

// ErrNoSignInWay means sign-in is on and this client can use no way of it here.
var ErrNoSignInWay = errors.New("No way to sign in from this address. Use localhost on the factory's computer.")

// SignInOptions is what the factory offers this client.
type SignInOptions struct {
	Instance      string
	Device, Local bool // GitHub's device flow, and a local code
}

// SignInOptions reads the controller's sign-in state. It starts nothing.
func (c *Client) SignInOptions(ctx context.Context) (SignInOptions, error) {
	raw, err := c.getJSON(ctx, statusPath, nil, false)
	if err != nil {
		return SignInOptions{}, err
	}
	var o SignInOptions
	var on, knowsLocal bool
	err = guard("sign-in status", func() {
		status, ok := decodeObject(raw)
		if !ok {
			reject()
		}
		enabled, isBool := status["signin_enabled"].(bool)
		device, isDeviceBool := status["device_flow_enabled"].(bool)
		id, isString := status["instance_id"].(string)
		if !isBool || !isDeviceBool || !isString || !instanceID.MatchString(id) {
			reject()
		}
		// An older controller has no local sign-in field.
		value, present := status["local_signin_available"]
		local, isLocalBool := value.(bool)
		if present && !isLocalBool {
			reject()
		}
		on, knowsLocal = enabled, present
		o = SignInOptions{Instance: strings.ToLower(id), Device: enabled && device, Local: enabled && local && c.onThisComputer()}
	})
	switch {
	case err != nil:
		return SignInOptions{}, err
	case on && knowsLocal && !o.Device && !o.Local:
		return SignInOptions{}, ErrNoSignInWay
	case !o.Device && !o.Local:
		return SignInOptions{}, ErrSignInOff
	case c.expectedID != "" && o.Instance != c.expectedID:
		return SignInOptions{}, ErrWrongFactory
	}
	return o, nil
}

// onThisComputer says that the server address is this computer. Go sends such
// a request through no proxy.
func (c *Client) onThisComputer() bool {
	host := c.base.Hostname()
	return host == "localhost" || net.ParseIP(host).IsLoopback()
}

// RedeemLocalCode trades a code for a session, which is not yet saved. Cancelling
// ctx does not stop the request: the controller can have made the session
// already, so the client waits for it and signs it out.
func (c *Client) RedeemLocalCode(ctx context.Context, o SignInOptions, code string) (NewSession, error) {
	if !o.Local || !c.onThisComputer() {
		return NewSession{}, ErrNoSignInWay
	}
	if err := ctx.Err(); err != nil {
		return NewSession{}, err
	}
	body := map[string]string{"client": "device", "code": strings.TrimSpace(code)}
	raw, _, err := c.postJSON(context.WithoutCancel(ctx), "/api/v1/auth/local/complete", body, false)
	var s NewSession
	if err == nil {
		err = guard("sign-in result", func() {
			data, ok := decodeObject(raw)
			if !ok {
				reject()
			}
			if s.token = requiredString(data["session_token"]); strings.TrimSpace(s.token) == "" {
				reject()
			}
		})
	}
	if ctx.Err() != nil {
		if err == nil {
			c.DiscardSession(ctx, s)
		}
		return NewSession{}, ctx.Err()
	}
	if err != nil {
		return NewSession{}, err
	}
	return s, nil
}
