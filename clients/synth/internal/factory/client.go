// Package factory reads schema-v1 Factory observations from a controller.
package factory

import (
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
	http       *http.Client
	credential credentialSource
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
	Team                   int64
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
	Items      []Work
	Counts     map[string]int
	Total      int
	NextCursor string
	Raw        json.RawMessage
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
}

// Plain neutralizes control characters (including bidi controls) in a single
// line of untrusted text. It is not applied to opaque cursors or raw JSON.
func Plain(s string) string { return termtext.Line(s) }

func New(server string) (*Client, error) {
	u, err := url.Parse(server)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Hostname() == "" || u.User != nil || u.RawQuery != "" || u.ForceQuery || u.Fragment != "" || (u.Path != "" && u.Path != "/") || u.RawPath != "" {
		return nil, errors.New("server must be an HTTP(S) origin without credentials, path, query, or fragment")
	}
	return &Client{
		base:       *u,
		http:       &http.Client{Timeout: 10 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }},
		credential: environmentCredential,
	}, nil
}

// HTTPError exposes only the public Factory error vocabulary. Neither arbitrary
// error bodies nor request URLs (which can carry cursors) reach diagnostics.
type HTTPError struct {
	Status int
	Code   string
}

var messages = map[string]string{
	"invalid_filter":     "Select valid compatible filters.",
	"invalid_cursor":     "Refresh from start with the selected filters.",
	"resource_not_found": "The selected resource was not found.",
	"projection_failed":  "Factory observations could not be loaded.",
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
	u := c.base
	u.Path = path
	u.RawQuery = params.Encode()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, u.String(), nil)
	if err != nil {
		return nil, errors.New("invalid Factory request")
	}
	req.Header.Set("Accept", "application/json")
	if authenticated {
		header, value := c.credential()
		if value == "" {
			return nil, errNoCredential
		}
		host := c.base.Hostname()
		if c.base.Scheme != "https" && !strings.EqualFold(host, "localhost") && !net.ParseIP(host).IsLoopback() {
			return nil, errors.New("operator credentials require HTTPS or a loopback controller")
		}
		req.Header.Set(header, value)
	}
	resp, err := c.http.Do(req)
	if err != nil {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		if errors.Is(err, context.DeadlineExceeded) {
			return nil, fmt.Errorf("%w: request timed out", ErrUnavailable)
		}
		return nil, ErrUnavailable
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		status := &HTTPError{Status: resp.StatusCode}
		var envelope struct{ Detail struct{ Code string } }
		body, err := io.ReadAll(io.LimitReader(resp.Body, 8193))
		if err == nil && len(body) <= 8192 && json.Unmarshal(body, &envelope) == nil {
			if _, ok := messages[envelope.Detail.Code]; ok {
				status.Code = envelope.Detail.Code
			}
		}
		return nil, status
	}
	raw, err := io.ReadAll(io.LimitReader(resp.Body, maxResponse+1))
	if err != nil {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return nil, fmt.Errorf("%w: response interrupted", ErrUnavailable)
	}
	if len(raw) > maxResponse {
		return nil, errors.New("Factory response exceeds size limit")
	}
	return raw, nil
}

func listParams(q Query) (url.Values, error) {
	params := url.Values{}
	if q.Team < 0 {
		return nil, errors.New("team ID must be positive")
	}
	if q.Team > 0 {
		params.Set("team_id", strconv.FormatInt(q.Team, 10))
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
	return decodePage(raw, params.Get("sort"))
}

// SearchIssue finds every linked GitHub issue with this number in the selected
// team and category. It searches from the beginning regardless of the board cursor.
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
