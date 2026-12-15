package factory

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"time"
)

// The device flow mirrors the Android sign-in (device_sign_in.dart). The page
// the user visits is fixed: verification_uri from the controller is ignored.
const DevicePage = "https://github.com/login/device"

var (
	ErrSignInOff    = errors.New("Sign-in is off on this controller.")
	ErrWrongFactory = errors.New("This is not the factory the code described")

	userCode   = regexp.MustCompile(`^[A-Za-z0-9]{4}-?[A-Za-z0-9]{4}$`)
	instanceID = regexp.MustCompile(`^(?i)[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
)

const (
	maxSeconds   = 1<<31 - 1
	maxRetry     = time.Hour
	slowDownStep = 5 * time.Second

	reasonExpired = "The code expired. Sign in again for a new code."
	reasonFailed  = "Could not complete sign-in. Please try again."
	reasonDenied  = "Sign-in was denied on GitHub."
	reasonRefused = "Not allowed"
)

// NewSession is a session the controller has just issued and the client has
// not saved. It cannot be printed: every format shows a placeholder.
type NewSession struct{ token string }

func (NewSession) String() string   { return "[session]" }
func (NewSession) GoString() string { return "[session]" }

// Challenge is one device sign-in. The handle stays inside this package.
type Challenge struct {
	Code      string        // the short code the user types on the GitHub page
	Interval  time.Duration // the controller's polling interval
	ExpiresIn time.Duration
	handle    string
	instance  string
}

// Identity is the signed-in user, as /auth/me reports it.
type Identity struct {
	Name, Role, Login string
}

type PollKind int

const (
	PollPending PollKind = iota
	PollApproved
	PollStopped
)

// PollOutcome is the result of one poll. Pending: poll again after Wait, which
// is never below Interval. Approved: Session is ready to finish. Stopped: Reason
// is the text to show.
type PollOutcome struct {
	Kind     PollKind
	Interval time.Duration
	Wait     time.Duration
	Session  NewSession
	Reason   string
}

// BeginSignIn reads the controller's sign-in state, then starts the device flow.
func (c *Client) BeginSignIn(ctx context.Context) (Challenge, error) {
	raw, err := c.getJSON(ctx, statusPath, nil, false)
	if err != nil {
		return Challenge{}, err
	}
	var ch Challenge
	err = guard("sign-in status", func() {
		status, ok := decodeObject(raw)
		if !ok {
			reject()
		}
		enabled, device := status["signin_enabled"], status["device_flow_enabled"]
		on, isBool := enabled.(bool)
		deviceOn, isDeviceBool := device.(bool)
		id, isString := status["instance_id"].(string)
		if !isBool || !isDeviceBool || !isString || !instanceID.MatchString(id) {
			reject()
		}
		if on && deviceOn {
			ch.instance = strings.ToLower(id)
		}
	})
	if err != nil {
		return Challenge{}, err
	}
	if ch.instance == "" {
		return Challenge{}, ErrSignInOff
	}
	if c.expectedID != "" && ch.instance != c.expectedID {
		return Challenge{}, ErrWrongFactory
	}
	raw, _, err = c.postJSON(ctx, "/api/v1/auth/github/device/start", map[string]string{"client": "device"}, false)
	if err != nil {
		return Challenge{}, err
	}
	err = guard("sign-in code", func() {
		start, ok := decodeObject(raw)
		if !ok {
			reject()
		}
		ch.Code, ch.handle = requiredString(start["user_code"]), requiredString(start["handle"])
		interval, lifetime := seconds(start["interval"]), seconds(start["expires_in"])
		if !userCode.MatchString(ch.Code) || strings.TrimSpace(ch.handle) == "" {
			reject()
		}
		ch.Interval, ch.ExpiresIn = interval, lifetime
	})
	return ch, err
}

func seconds(v any) time.Duration {
	n, ok := asInt(v)
	if !ok || n <= 0 || n > maxSeconds {
		reject()
	}
	return time.Duration(n) * time.Second
}

// PollSignIn asks the controller once. interval is the current polling
// interval; the outcome says what it is now. A server error or a lost
// connection is pending: the controller can still accept the code next time.
func (c *Client) PollSignIn(ctx context.Context, ch Challenge, interval time.Duration) (PollOutcome, error) {
	pending := PollOutcome{Kind: PollPending, Interval: interval, Wait: interval}
	raw, status, err := c.postJSON(ctx, "/api/v1/auth/github/device/poll", map[string]string{"handle": ch.handle}, false)
	var he *HTTPError
	switch {
	case err == nil && status == http.StatusOK:
		var token string
		if guard("sign-in result", func() {
			data, ok := decodeObject(raw)
			if !ok {
				reject()
			}
			if token = requiredString(data["session_token"]); strings.TrimSpace(token) == "" {
				reject()
			}
		}) != nil {
			return PollOutcome{Kind: PollStopped, Reason: reasonFailed}, nil
		}
		return PollOutcome{Kind: PollApproved, Session: NewSession{token}}, nil
	case err == nil && status == http.StatusAccepted:
		if data, ok := decodeObject(raw); ok && data["status"] == "slow_down" {
			next := interval + slowDownStep
			if n, ok := asInt(data["interval_seconds"]); ok && n > int64(interval/time.Second) && n <= maxSeconds {
				next = time.Duration(n) * time.Second
			}
			return PollOutcome{Kind: PollPending, Interval: next, Wait: next}, nil
		}
		return pending, nil // 202 alone is pending, even when its body is lost
	case ctx.Err() != nil:
		return PollOutcome{}, ctx.Err()
	case errors.As(err, &he):
		return pollRefusal(he, interval, pending), nil
	}
	return pending, nil // no response
}

func pollRefusal(he *HTTPError, interval time.Duration, pending PollOutcome) PollOutcome {
	switch {
	case he.Status == http.StatusGone, he.Status == http.StatusBadRequest && he.Code == "github_state_invalid":
		return PollOutcome{Kind: PollStopped, Reason: reasonExpired}
	case he.Status == http.StatusForbidden:
		if he.Code == "access_denied" {
			return PollOutcome{Kind: PollStopped, Reason: reasonDenied}
		}
		return PollOutcome{Kind: PollStopped, Reason: reasonRefused}
	case he.Status == http.StatusTooManyRequests && he.Code == "too_many_signin_attempts":
		// Wait as told; never poll faster than the interval.
		pending.Wait = max(interval, retryAfter(he.RetryAfter))
	case he.Status == http.StatusTooManyRequests:
		pending.Interval = interval + slowDownStep
		pending.Wait = max(pending.Interval, retryAfter(he.RetryAfter))
	}
	return pending
}

// retryAfter reads a Retry-After value in seconds. Anything else is no wait.
func retryAfter(v string) time.Duration {
	n, err := strconv.ParseInt(strings.TrimSpace(v), 10, 64)
	if err != nil || n <= 0 {
		return 0
	}
	return min(time.Duration(n)*time.Second, maxRetry)
}

// FinishSignIn checks that the new session belongs to the factory the code
// described, then saves it. On a different factory it signs the session out
// (best effort) and saves nothing.
func (c *Client) FinishSignIn(ctx context.Context, ch Challenge, s NewSession) (Identity, error) {
	id, instance, err := c.readIdentity(ctx, s.token)
	if err != nil {
		var he *HTTPError
		if !errors.As(err, &he) || he.Status != http.StatusUnauthorized {
			c.DiscardSession(ctx, s) // the session may still be valid; nobody will use it
		}
		return Identity{}, err
	}
	if instance != ch.instance {
		c.DiscardSession(ctx, s)
		return Identity{}, ErrWrongFactory
	}
	if ctx.Err() != nil { // Esc arrived while the identity was read: do not keep the session
		c.DiscardSession(ctx, s)
		return Identity{}, ctx.Err()
	}
	if err := c.sessions.Save(c.origin, s.token); err != nil {
		c.DiscardSession(ctx, s) // a session nobody can use must not stay valid
		return Identity{}, err
	}
	c.setSignInNeeded(false)
	return id, nil
}

// DiscardSession signs a session out on the controller. It is best effort: the
// caller already has a reason to drop the session, for example an Esc.
func (c *Client) DiscardSession(ctx context.Context, s NewSession) {
	// A cancelled caller (Esc) must not leave the session valid.
	_ = c.signOutSession(context.WithoutCancel(ctx), s.token)
}

// Use the selected session even if another client signs in during this request.
func (c *Client) signOutSession(ctx context.Context, session string) error {
	ctx, cancel := context.WithTimeout(ctx, 3*time.Second)
	defer cancel()
	_, _, err := c.send(ctx, call{method: http.MethodPost, path: "/api/v1/auth/sign-out", body: []byte("{}"), session: session})
	return err
}

// Identity reads who the stored session belongs to. ok is false without a session.
func (c *Client) Identity(ctx context.Context) (id Identity, ok bool, err error) {
	if _, found, err := c.sessions.Load(c.origin); err != nil || !found {
		return Identity{}, false, err
	}
	id, _, err = c.readIdentity(ctx, "")
	return id, err == nil, err
}

// readIdentity reads /auth/me with session, or with the stored session when it is empty.
func (c *Client) readIdentity(ctx context.Context, session string) (Identity, string, error) {
	raw, _, err := c.send(ctx, call{method: http.MethodGet, path: "/api/v1/auth/me", session: session})
	if err != nil {
		return Identity{}, "", err
	}
	var id Identity
	var instance, factoryName string
	err = guard("identity", func() {
		me, ok := decodeObject(raw)
		if !ok {
			reject()
		}
		id.Name = Plain(strings.TrimSpace(requiredString(me["display_name"])))
		factoryName, _ = me["factory_name"].(string)
		id.Role = requiredString(me["role"])
		if id.Name == "" || (id.Role != "admin" && id.Role != "member") {
			reject()
		}
		if login, ok := optionalString(me["github_login"]); ok {
			id.Login = Plain(login)
		}
		if instance = strings.ToLower(requiredString(me["instance_id"])); !instanceID.MatchString(instance) {
			reject()
		}
	})
	if err == nil && c.expectedID != "" {
		if instance != c.expectedID {
			return Identity{}, "", ErrWrongFactory
		}
		c.rememberName(Plain(strings.TrimSpace(factoryName)))
	}
	return id, instance, err
}

// SignOut ends the stored session on the controller, then deletes it here
// even when the request fails. It returns the remote failure, if any.
func (c *Client) SignOut(ctx context.Context) error {
	_, found, err := c.sessions.Load(c.origin)
	if err != nil || !found {
		return err
	}
	_, _, remote := c.postJSON(ctx, "/api/v1/auth/sign-out", struct{}{}, false)
	if err := c.sessions.Delete(c.origin); err != nil {
		return err
	}
	c.setSignInNeeded(false)
	if errors.Is(remote, ErrSignInNeeded) {
		return nil // the controller had already ended this session
	}
	return remote
}

// SignInNeeded says that a request found sign-in is needed and no session is stored.
func (c *Client) SignInNeeded() bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.needSignIn
}

func (c *Client) setSignInNeeded(v bool) {
	c.mu.Lock()
	c.needSignIn = v
	c.mu.Unlock()
}

// unauthorized handles a 401. A stored session that was sent is dropped for
// this origin only, and only if it is still the stored one: a slow read must
// not delete a newer session saved while it ran. A read without a session asks
// the controller whether sign-in is on, so a 401 from a controller with sign-in
// off stays what it was. An authenticated call already learned that before it
// sent anything.
func (c *Client) unauthorized(ctx context.Context, status *HTTPError, stored bool, sent string, authenticated bool) error {
	if stored {
		// One atomic step: a newer session, saved while this read ran, survives.
		if deleted, _ := c.sessions.DeleteIf(c.origin, sent); !deleted {
			if _, found, _ := c.sessions.Load(c.origin); found {
				return status // the 401 is about an old session
			}
		}
		c.setSignInNeeded(true)
		return fmt.Errorf("%w: %w", ErrSignInNeeded, status)
	}
	if !authenticated {
		if on, err := c.signinRequired(ctx); err == nil && on {
			c.setSignInNeeded(true)
		}
	}
	return status
}
