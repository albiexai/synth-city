// Package factory reads schema-v1 Factory observations from a controller.
package factory

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"strconv"
	"strings"
	"sync"
	"time"

	"synth.local/client/internal/termtext"
)

const workPath = "/api/v1/factory/work-items"
const maxResponse = 8 << 20

var (
	ErrUnavailable     = errors.New("cannot reach Factory server")
	ErrSchema          = errors.New("incompatible Factory response")
	ErrSortUnsupported = errors.New("controller does not support this sort; update the controller or press s for updated order")
)

type Client struct {
	base       url.URL
	origin     string // the only destination a session is sent to
	http       *http.Client
	credential credentialSource
	sessions   SessionStore
	expectedID string // Set only on a selection from the factory list.

	mu         sync.Mutex
	signinOn   bool // the controller said sign-in is on; kept for the life of the client
	needSignIn bool // a request found that sign-in is needed
}

// Hostname identifies the configured endpoint, without a port or DNS lookup.
// Loopback normally means this machine; a forwarded port needs a caller label.
func (c *Client) Hostname() string {
	host := c.base.Hostname()
	if strings.EqualFold(strings.TrimSuffix(host, "."), "localhost") || net.ParseIP(host).IsLoopback() {
		if name, err := os.Hostname(); err == nil && name != "" {
			return name
		}
	}
	return host
}

type Query struct {
	Team, Campaign         int64
	Category, Cursor, Sort string
}

type Team struct {
	ID   int64
	Name string
}

// Teams reads the complete roster on demand, independently of work pagination.
func (c *Client) Teams(ctx context.Context) ([]Team, error) {
	raw, err := c.get(ctx, "/api/v1/agent-teams/presets", nil)
	if err != nil {
		return nil, err
	}
	var response struct{ Presets []Team }
	if json.Unmarshal(raw, &response) != nil || response.Presets == nil {
		return nil, fmt.Errorf("%w: invalid team list", ErrSchema)
	}
	for i := range response.Presets {
		t := &response.Presets[i]
		t.Name = Plain(t.Name)
		if t.ID <= 0 || t.Name == "" {
			return nil, fmt.Errorf("%w: invalid team", ErrSchema)
		}
	}
	return response.Presets, nil
}

type Page struct {
	CampaignSelector string
	Items            []Work
	Counts           map[string]int
	Total            int
	NextCursor       string
	Raw              json.RawMessage
}

type Detail struct {
	Work Work
	Raw  json.RawMessage
}

type Work struct {
	ID                                                                        int64
	Priority                                                                  int   // 1..9999; zero means no recorded priority.
	OwnerSlotID, TeamID                                                       int64 `json:"-"`
	GitHubOwner, GitHubRepo                                                   string
	IssueNumber, PR                                                           int64 // PR is zero when the item has no valid pull request.
	Title, Category, Team, Repository, Owner, Waiting, Actor, Status, Session string
	RawCategory                                                               string // set only when the controller sent a category this client does not know; Category is then "unknown"
	Reason                                                                    string // the controller's code for the wait
}

// Plain neutralizes control characters (including bidi controls) in a single
// line of untrusted text. It is not applied to opaque cursors or raw JSON.
func Plain(s string) string { return termtext.Line(s) }

func New(server string) (*Client, error) {
	u, err := url.Parse(server)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Hostname() == "" || u.User != nil || u.RawQuery != "" || u.ForceQuery || u.Fragment != "" || (u.Path != "" && u.Path != "/") || u.RawPath != "" {
		return nil, errors.New("server must be an HTTP(S) origin without credentials, path, query, or fragment")
	}
	c := &Client{
		base:     *u,
		origin:   originOf(u),
		http:     &http.Client{Timeout: 10 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }},
		sessions: FileSessionStore(DefaultSessionPath()),
	}
	c.credential = c.credentialFor
	return c, nil
}

// HTTPError exposes only the public Factory error vocabulary. Neither arbitrary
// error bodies nor request URLs (which can carry cursors) reach diagnostics.
type HTTPError struct {
	Status     int
	Code       string
	RetryAfter string // the Retry-After header of a 429, unparsed
}

var messages = map[string]string{
	"setup_proposal_not_found":     "Proposal expired or was replaced.",
	"setup_proposal_decided":       "This proposal already has a decision.",
	"setup_plan_changed":           "The plan changed. Read a new preview before deciding.",
	"setup_admin_session_required": "Only the signed-in admin owner can decide.",
	"setup_dedicated_unsupported":  "Use Add a repository in the factory instead.",
	"setup_supervisor_changed":     "The proposing Supervisor changed.",
	"setup_preflight_blocked":      "The setup checks are blocked.",
	"setup_busy":                   "Another setup is running.",

	"invalid_filter":     "Select valid compatible filters.",
	"invalid_cursor":     "Refresh from start with the selected filters.",
	"resource_not_found": "The selected resource was not found.",
	"projection_failed":  "Factory observations could not be loaded.",

	"slow_down":                "Polling is too fast.",
	"too_many_signin_attempts": "Too many sign-in attempts. Try again later.",
	"github_state_invalid":     "The sign-in code is not valid.",
	"access_denied":            "Sign-in was denied on GitHub.",
	"not_team_director":        "Read only: you do not direct this team.",

	// Local sign-in's refusals.
	"local_code_invalid":                  "The code is not valid. Run synth-city sign-in for a new code.",
	"signin_not_configured":               "Local sign-in is off on this controller.",
	"local_signin_requires_local_request": "Use localhost on the factory's computer.",
}

func (e *HTTPError) Error() string {
	if msg, ok := messages[e.Code]; ok {
		return fmt.Sprintf("Factory HTTP %d (%s): %s", e.Status, e.Code, msg)
	}
	return fmt.Sprintf("Factory HTTP %d", e.Status)
}

func (c *Client) get(ctx context.Context, path string, params url.Values) (json.RawMessage, error) {
	return c.getJSON(ctx, path, params, false)
}

func (c *Client) getJSON(ctx context.Context, path string, params url.Values, authenticated bool) (json.RawMessage, error) {
	raw, _, err := c.send(ctx, call{method: http.MethodGet, path: path, params: params, authenticated: authenticated})
	return raw, err
}

// postJSON sends body as JSON. It accepts any 2xx status and returns it; an
// error response also returns its status.
func (c *Client) postJSON(ctx context.Context, path string, body any, authenticated bool) (json.RawMessage, int, error) {
	payload, err := json.Marshal(body)
	if err != nil {
		return nil, 0, errors.New("invalid Factory request")
	}
	return c.send(ctx, call{method: http.MethodPost, path: path, body: payload, authenticated: authenticated})
}

// call is one request. session, when set, is a session that is not stored yet;
// it is sent for this call only, and a 401 does not touch the store.
type call struct {
	method, path  string
	params        url.Values
	body          []byte
	authenticated bool
	sessionOnly   bool
	session       string
	date          *time.Time // when set, gets the Date of a successful answer
}

func (c *Client) secureTransport() bool {
	host := c.base.Hostname()
	return c.base.Scheme == "https" || strings.EqualFold(host, "localhost") || net.ParseIP(host).IsLoopback()
}

// credentials picks the one header a call carries. A stored session goes on
// every call, reads included. The operator token goes only on authenticated
// calls, by the rules in credentialFor.
func (c *Client) credentials(ctx context.Context, k call) (header, value string, stored bool, err error) {
	switch {
	case k.session != "":
		header, value = sessionHeader, k.session
	case k.authenticated && !k.sessionOnly:
		if header, value, err = c.credential(ctx); err != nil {
			return "", "", false, err
		}
		if value == "" {
			return "", "", false, errNoCredential
		}
		stored = header == sessionHeader
	default:
		session, found, err := c.sessions.Load(c.origin)
		if err == nil && !found && k.sessionOnly {
			err = ErrSignInNeeded
		}
		if err != nil || !found {
			return "", "", false, err // ordinary reads can still go out without a credential
		}
		header, value, stored = sessionHeader, session, true
	}
	if !c.secureTransport() {
		if header == sessionHeader {
			return "", "", false, errors.New("user sessions require HTTPS or a loopback controller")
		}
		return "", "", false, errors.New("operator credentials require HTTPS or a loopback controller")
	}
	return header, value, stored, nil
}

func (c *Client) send(ctx context.Context, k call) (json.RawMessage, int, error) {
	u := c.base
	u.Path = k.path
	u.RawQuery = k.params.Encode()
	var reader io.Reader
	if k.body != nil {
		reader = bytes.NewReader(k.body)
	}
	req, err := http.NewRequestWithContext(ctx, k.method, u.String(), reader)
	if err != nil {
		return nil, 0, errors.New("invalid Factory request")
	}
	req.Header.Set("Accept", "application/json")
	if k.body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	header, value, stored, err := c.credentials(ctx, k)
	if err != nil {
		return nil, 0, err
	}
	if value != "" {
		req.Header.Set(header, value)
	}
	resp, err := c.http.Do(req)
	if err != nil {
		if ctx.Err() != nil {
			return nil, 0, ctx.Err()
		}
		if errors.Is(err, context.DeadlineExceeded) {
			return nil, 0, fmt.Errorf("%w: request timed out", ErrUnavailable)
		}
		return nil, 0, ErrUnavailable
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK && (k.method == http.MethodGet || resp.StatusCode/100 != 2) {
		status := &HTTPError{Status: resp.StatusCode, Code: errorCode(resp.Body)}
		if resp.StatusCode == http.StatusTooManyRequests {
			status.RetryAfter = resp.Header.Get("Retry-After")
		}
		if resp.StatusCode == http.StatusUnauthorized && k.session == "" && k.path != statusPath {
			return nil, resp.StatusCode, c.unauthorized(ctx, status, stored, value, k.authenticated)
		}
		return nil, resp.StatusCode, status
	}
	if k.date != nil {
		*k.date, _ = http.ParseTime(resp.Header.Get("Date")) // zero without a readable one
	}
	raw, err := io.ReadAll(io.LimitReader(resp.Body, maxResponse+1))
	if err != nil {
		if ctx.Err() != nil {
			return nil, 0, ctx.Err()
		}
		return nil, 0, fmt.Errorf("%w: response interrupted", ErrUnavailable)
	}
	if len(raw) > maxResponse {
		return nil, 0, errors.New("Factory response exceeds size limit")
	}
	return raw, resp.StatusCode, nil
}

// errorCode reads the public error code of a failed response. The controller
// sends it as detail.code or as a plain detail string. Nothing else is kept.
func errorCode(body io.Reader) string {
	raw, err := io.ReadAll(io.LimitReader(body, 8193))
	if err != nil || len(raw) > 8192 {
		return ""
	}
	var envelope struct{ Detail json.RawMessage }
	if json.Unmarshal(raw, &envelope) != nil {
		return ""
	}
	var code string
	var object struct{ Code string }
	if json.Unmarshal(envelope.Detail, &code) != nil && json.Unmarshal(envelope.Detail, &object) == nil {
		code = object.Code
	}
	if _, ok := messages[code]; !ok {
		return ""
	}
	return code
}

func listParams(q Query) (url.Values, error) {
	params := url.Values{}
	if q.Team < 0 {
		return nil, errors.New("team ID must be positive")
	}
	if q.Team > 0 {
		params.Set("team_id", strconv.FormatInt(q.Team, 10))
	}
	if q.Campaign < 0 {
		return nil, errors.New("campaign ID must be positive")
	}
	if q.Campaign > 0 {
		params.Set("campaign_id", strconv.FormatInt(q.Campaign, 10))
	}
	if q.Category != "" {
		if !ValidCategoryFilter(q.Category) {
			return nil, errors.New("invalid work category")
		}
		params.Set("category", q.Category)
	}
	switch q.Sort {
	case "", "updated":
	case "status", "priority":
		params.Set("sort", q.Sort)
	default:
		return nil, errors.New("invalid work sort")
	}
	if q.Cursor != "" {
		params.Set("cursor", q.Cursor)
	}
	return params, nil
}

func (c *Client) List(ctx context.Context, q Query) (Page, error) {
	params, err := listParams(q)
	if err != nil {
		return Page{}, err
	}
	return c.listPage(ctx, params)
}

func (c *Client) listPage(ctx context.Context, params url.Values) (Page, error) {
	raw, err := c.get(ctx, workPath, params)
	if err != nil {
		return Page{}, err
	}
	return decodePage(raw, params)
}

// SearchIssue finds every linked GitHub issue with this number in the selected
// team, campaign and category. It starts at the beginning regardless of the board cursor.
func (c *Client) SearchIssue(ctx context.Context, q Query, number int64) ([]Work, error) {
	if number <= 0 {
		return nil, errors.New("issue number must be positive")
	}
	q.Cursor, q.Sort = "", ""
	params, err := listParams(q)
	if err != nil {
		return nil, err
	}
	params.Set("issue_number", strconv.FormatInt(number, 10))
	// Legacy controllers project every row, even when it cannot match. Keep
	// each request small enough for a controller reached over a slow tunnel.
	params.Set("limit", "25")

	var matches []Work
	seenIDs := make(map[int64]struct{})
	seenCursors := make(map[string]struct{})
	for {
		page, err := c.listPage(ctx, params)
		if err != nil {
			return nil, err
		}
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		for _, work := range page.Items {
			// Older controllers accept but ignore the issue_number filter.
			if work.IssueNumber != number {
				continue
			}
			if _, seen := seenIDs[work.ID]; !seen {
				seenIDs[work.ID] = struct{}{}
				matches = append(matches, work)
			}
		}
		if page.NextCursor == "" {
			return matches, nil
		}
		if _, seen := seenCursors[page.NextCursor]; seen {
			return nil, fmt.Errorf("%w: repeated work list cursor", ErrSchema)
		}
		seenCursors[page.NextCursor] = struct{}{}
		params.Set("cursor", page.NextCursor)
	}
}

func (c *Client) Show(ctx context.Context, id int64) (Detail, error) {
	if id <= 0 {
		return Detail{}, errors.New("work ID must be positive")
	}
	raw, err := c.get(ctx, workPath+"/"+strconv.FormatInt(id, 10), nil)
	if err != nil {
		return Detail{}, err
	}
	return decodeDetail(raw, id)
}
