// Package githubissue reads the GitHub.com issue referenced by a Factory item.
package githubissue

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"regexp"
	"strconv"
	"strings"
	"time"

	"synth.local/client/internal/termtext"
)

// Issue contains terminal-safe text from GitHub, not the Factory projection.
type Issue struct {
	Title, Body, State string
	CommentCount       int `json:"comments"`
}

type Comment struct {
	Author, Body string
	CreatedAt    time.Time
}

type CommentPage struct {
	Comments []Comment
	HasNext  bool
}

var (
	ownerName = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_-]{0,38}$`)
	repoName  = regexp.MustCompile(`^[A-Za-z0-9_.-]{1,100}$`)
	// GitHub emits one <URI>; rel="relation" entry per pagination relation.
	nextLink = regexp.MustCompile(`(?:^|,)\s*<[^<>]*>\s*;\s*rel="next"\s*(?:,|$)`)
)

// ValidRef accepts GitHub.com coordinates, never URLs, path segments with
// escapes, or Factory display names. Underscores occur in managed user logins.
func ValidRef(owner, repo string, number int64) bool {
	return number > 0 && ownerName.MatchString(owner) && repo != "." && repo != ".." && repoName.MatchString(repo)
}

// localToken follows gh's github.com environment-token precedence, then asks gh
// for the active account's stored token. An unconfigured or absent gh is fine.
func localToken(ctx context.Context) string {
	for _, key := range []string{"GH_TOKEN", "GITHUB_TOKEN"} {
		if token := os.Getenv(key); token != "" {
			return token
		}
	}
	cmd := exec.CommandContext(ctx, "gh", "auth", "token", "--hostname", "github.com")
	cmd.WaitDelay = time.Second
	out, err := cmd.Output()
	if err != nil {
		return ""
	}
	return strings.TrimSpace(string(out))
}

const maxResponse = 1 << 20
const commentsPerPage = 10

// Read fetches one issue from the fixed GitHub REST origin. Credentials are
// neither obtained from nor sent to the Factory controller.
func Read(ctx context.Context, owner, repo string, number int64) (Issue, error) {
	return read(ctx, owner, repo, number, nil)
}

func read(ctx context.Context, owner, repo string, number int64, transport http.RoundTripper) (Issue, error) {
	raw, _, err := get(ctx, owner, repo, number, "", transport)
	if err != nil {
		return Issue{}, err
	}
	var issue Issue
	if json.Unmarshal(raw, &issue) != nil || issue.Title == "" || (issue.State != "open" && issue.State != "closed") || issue.CommentCount < 0 {
		return Issue{}, errors.New("invalid GitHub issue response")
	}
	issue.Title = termtext.Line(issue.Title)
	issue.Body = termtext.Markdown(issue.Body)
	return issue, nil
}

// ReadComments fetches one page (starting at 1) in GitHub's oldest-first order.
func ReadComments(ctx context.Context, owner, repo string, number int64, page int) (CommentPage, error) {
	return readComments(ctx, owner, repo, number, page, nil)
}

func readComments(ctx context.Context, owner, repo string, number int64, page int, transport http.RoundTripper) (CommentPage, error) {
	if page < 1 {
		return CommentPage{}, errors.New("invalid GitHub comments page number")
	}
	suffix := "/comments?per_page=" + strconv.Itoa(commentsPerPage) + "&page=" + strconv.Itoa(page)
	raw, header, err := get(ctx, owner, repo, number, suffix, transport)
	if err != nil {
		return CommentPage{}, err
	}
	invalid := errors.New("invalid GitHub comments response")
	dec := json.NewDecoder(bytes.NewReader(raw))
	if tok, err := dec.Token(); err != nil || tok != json.Delim('[') {
		return CommentPage{}, invalid
	}
	var result CommentPage
	for dec.More() {
		if len(result.Comments) == commentsPerPage {
			return CommentPage{}, errors.New("GitHub comments response exceeds page size")
		}
		var wire struct {
			User      struct{ Login string }
			Body      string
			CreatedAt time.Time `json:"created_at"`
		}
		if dec.Decode(&wire) != nil || wire.CreatedAt.IsZero() {
			return CommentPage{}, invalid
		}
		author := strings.TrimSpace(termtext.Line(wire.User.Login))
		if author == "" {
			author = "Deleted user"
		}
		result.Comments = append(result.Comments, Comment{
			Author: author, Body: termtext.Markdown(wire.Body), CreatedAt: wire.CreatedAt,
		})
	}
	if tok, err := dec.Token(); err != nil || tok != json.Delim(']') {
		return CommentPage{}, invalid
	}
	if _, err := dec.Token(); err != io.EOF {
		return CommentPage{}, invalid
	}
	for _, link := range header.Values("Link") {
		if nextLink.MatchString(link) {
			result.HasNext = true
			break
		}
	}
	return result, nil
}

func get(ctx context.Context, owner, repo string, number int64, suffix string, transport http.RoundTripper) ([]byte, http.Header, error) {
	if !ValidRef(owner, repo, number) {
		return nil, nil, errors.New("no valid GitHub issue reference for this item")
	}
	return getPath(ctx, "/repos/"+owner+"/"+repo+"/issues/"+strconv.FormatInt(number, 10)+suffix, transport)
}

// errTooBig says a response was over maxResponse. Issue reads show its text;
// a pull request read turns it into ErrTooLarge.
var errTooBig = errors.New("GitHub issue response exceeds size limit")

// getPath reads one path of the fixed GitHub REST origin, with the local token when there is one.
func getPath(ctx context.Context, path string, transport http.RoundTripper) ([]byte, http.Header, error) {
	ctx, cancel := context.WithTimeout(ctx, 15*time.Second)
	defer cancel()
	noun := "issue"
	if strings.Contains(path, "/pulls/") {
		noun = "pull request"
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, "https://api.github.com"+path, nil)
	if err != nil {
		return nil, nil, errors.New("invalid GitHub request")
	}
	if token := localToken(ctx); token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	if err := ctx.Err(); err != nil {
		return nil, nil, err
	}
	req.Header.Set("Accept", "application/vnd.github+json")
	req.Header.Set("X-GitHub-Api-Version", "2022-11-28")
	client := http.Client{Transport: transport, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	resp, err := client.Do(req)
	if err != nil {
		if ctx.Err() != nil {
			return nil, nil, ctx.Err()
		}
		return nil, nil, errors.New("cannot reach GitHub; check your connection and retry")
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, nil, statusError(resp, noun)
	}
	raw, err := io.ReadAll(io.LimitReader(resp.Body, maxResponse+1))
	if err != nil {
		if ctx.Err() != nil {
			return nil, nil, ctx.Err()
		}
		return nil, nil, errors.New("GitHub response interrupted; retry the request")
	}
	if len(raw) > maxResponse {
		return nil, nil, errTooBig
	}
	return raw, resp.Header, nil
}

// ErrRateLimited says GitHub refused the read because of a rate limit. A caller that
// shows the error can keep it for a while, because asking again only costs more of the limit.
var ErrRateLimited = errors.New("GitHub rate limit reached; retry later or sign in with gh auth login")

// Never surface response bodies, Location, X-GitHub-SSO, or other upstream
// diagnostics: these may contain credentials, private URLs, or terminal escapes.
func statusError(resp *http.Response, noun string) error {
	switch resp.StatusCode {
	case http.StatusUnauthorized:
		return errors.New("GitHub authentication failed; check gh auth status or your GitHub token")
	case http.StatusNotFound, http.StatusGone:
		return errors.New("GitHub " + noun + " not found or private; check the " + noun + " number and your gh account's repository access")
	case http.StatusForbidden:
		if resp.Header.Get("X-RateLimit-Remaining") != "0" && resp.Header.Get("Retry-After") == "" {
			return errors.New("GitHub denied access; check your gh account's " + noun + " read permission or retry later")
		}
		fallthrough
	case http.StatusTooManyRequests:
		return ErrRateLimited
	default:
		return fmt.Errorf("GitHub %s request failed (HTTP %d)", noun, resp.StatusCode)
	}
}
