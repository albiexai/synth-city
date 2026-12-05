package githubissue

import (
	"context"
	"errors"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"testing"
	"time"
)

type transportFunc func(*http.Request) (*http.Response, error)

func (f transportFunc) RoundTrip(req *http.Request) (*http.Response, error) { return f(req) }

func response(code int, body string) *http.Response {
	return &http.Response{StatusCode: code, Header: make(http.Header), Body: io.NopCloser(strings.NewReader(body))}
}

func TestIssueRead(t *testing.T) {
	t.Setenv("GH_TOKEN", "")
	t.Setenv("GITHUB_TOKEN", "")
	t.Setenv("PATH", t.TempDir())
	t.Setenv("GH_HOST", "other.invalid")
	for _, tc := range []struct{ name, token string }{{"anonymous", ""}, {"authenticated", "local-token"}} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv("GH_TOKEN", tc.token)
			issue, err := read(t.Context(), "Acme", ".github", 82, transportFunc(func(req *http.Request) (*http.Response, error) {
				if req.Method != "GET" || req.URL.String() != "https://api.github.com/repos/Acme/.github/issues/82" {
					t.Error("did not fetch the canonical REST issue")
				}
				auth := req.Header.Get("Authorization")
				if (tc.token == "" && auth != "") || (tc.token != "" && auth != "Bearer "+tc.token) {
					t.Error("incorrect credentials")
				}
				return response(200, `{"title":"A\u001b[31m title\n","state":"open","comments":17,"body":"# Plan\r\n\r\n\tcode 👩‍💻\n  \u009d0;hidden\u009citem\u202e!"}`), nil
			}))
			if want := (Issue{Title: "A title ", Body: "# Plan\n\n    code 👩‍💻\n  item !", State: "open", CommentCount: 17}); err != nil || issue != want {
				t.Fatalf("unsafe text or lost Markdown layout: %+v, %v", issue, err)
			}
		})
	}
}

func TestStoredGitHubComAuth(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("fixture gh command uses a POSIX shell")
	}
	dir := t.TempDir()
	script := "#!/bin/sh\n[ \"$*\" = 'auth token --hostname github.com' ] || exit 1\nprintf 'stored-token\\n'\n"
	if err := os.WriteFile(filepath.Join(dir, "gh"), []byte(script), 0700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("GH_TOKEN", "")
	t.Setenv("GITHUB_TOKEN", "")
	t.Setenv("PATH", dir)
	issue, err := read(t.Context(), "Org", "Repo", 3, transportFunc(func(req *http.Request) (*http.Response, error) {
		if req.Header.Get("Authorization") != "Bearer stored-token" {
			t.Error("stored account cannot access its private issue")
		}
		return response(200, `{"title":"No description","body":null,"state":"closed"}`), nil
	}))
	if err != nil || issue != (Issue{Title: "No description", State: "closed"}) {
		t.Fatalf("unexpected result: %+v, %v", issue, err)
	}
}

func TestInvalidReferencesDoNotSendRequests(t *testing.T) {
	for _, tc := range []struct {
		owner, repo string
		number      int64
	}{{"//evil.invalid", "r", 1}, {"acme", "a/b", 1}, {"acme", "..", 1}, {"acme", "%2F", 1}, {"acme", "a?x", 1}, {"acme", "repo", 0}, {"", "repo", 1}} {
		_, err := read(t.Context(), tc.owner, tc.repo, tc.number, transportFunc(func(*http.Request) (*http.Response, error) {
			t.Fatal("requested an invalid reference")
			return nil, nil
		}))
		if err == nil {
			t.Error("invalid reference accepted")
		}
	}
}

func TestHTTPFailures(t *testing.T) {
	t.Setenv("GH_TOKEN", "private-token")
	for _, tc := range []struct {
		name                string
		code                int
		header, value, want string
	}{
		{"rejected token", 401, "", "", "gh auth"},
		{"missing or private", 404, "", "", "repository access"},
		{"rate limited", 403, "X-RateLimit-Remaining", "0", "rate limit"},
		{"secondary limit", 403, "Retry-After", "60", "rate limit"},
		{"throttled", 429, "", "", "rate limit"},
		{"forbidden", 403, "", "", "permission"},
		{"redirect", 302, "Location", "https://other.invalid/private-token", "302"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			_, err := read(t.Context(), "a", "b", 1, transportFunc(func(req *http.Request) (*http.Response, error) {
				if req.URL.Host != "api.github.com" {
					t.Fatal("followed redirect")
				}
				resp := response(tc.code, "private upstream diagnostic")
				if tc.header != "" {
					resp.Header.Set(tc.header, tc.value)
				}
				return resp, nil
			}))
			if err == nil || !strings.Contains(err.Error(), tc.want) || strings.Contains(err.Error(), "private-token") || strings.Contains(err.Error(), "upstream") {
				t.Errorf("unexpected diagnostic: %v", err)
			}
		})
	}
}

func TestBrokenResponsesAndCancellation(t *testing.T) {
	t.Setenv("GH_TOKEN", "private-token")
	for _, tc := range []struct{ body, want string }{
		{strings.Repeat("x", maxResponse+1), "size limit"},
		{`{"message":"sensitive"}`, "invalid GitHub issue"},
		{`{"title":"sensitive","state":"open"}xxx`, "invalid GitHub issue"},
	} {
		_, err := read(t.Context(), "a", "b", 1, transportFunc(func(*http.Request) (*http.Response, error) { return response(200, tc.body), nil }))
		if err == nil || !strings.Contains(err.Error(), tc.want) || strings.Contains(err.Error(), "sensitive") {
			t.Errorf("unexpected diagnostic: %v", err)
		}
	}
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	_, err := read(ctx, "a", "b", 1, transportFunc(func(req *http.Request) (*http.Response, error) {
		cancel()
		return nil, req.Context().Err()
	}))
	if !errors.Is(err, context.Canceled) {
		t.Errorf("lost cancellation: %v", err)
	}
}

func TestCommentPages(t *testing.T) {
	t.Setenv("GH_TOKEN", "local-token")
	requests := 0
	transport := transportFunc(func(req *http.Request) (*http.Response, error) {
		requests++
		if req.Method != "GET" || req.URL.Scheme != "https" || req.URL.Host != "api.github.com" || req.URL.Path != "/repos/Acme/repo/issues/82/comments" || req.Header.Get("Authorization") != "Bearer local-token" {
			t.Fatal("comments did not use the authenticated GitHub endpoint")
		}
		if req.URL.Query().Get("per_page") != strconv.Itoa(commentsPerPage) {
			t.Fatal("unbounded comments request")
		}
		switch req.URL.Query().Get("page") {
		case "1":
			r := response(200, `[{"created_at":"2020-04-03T02:01:00Z","user":{"login":"\u001b[31malice"},"body":"### Title\r\n\r\n\tcode\u001b[0m"},{"created_at":"2020-05-01T00:00:00Z","user":null,"body":null}]`)
			r.Header.Set("Link", `<https://external.invalid/page>; rel="next", <https://external.invalid/last>; rel="last"`)
			return r, nil
		case "2":
			r := response(200, `[]`)
			r.Header.Set("Link", `<https://external.invalid/next>; rel="prev"`)
			return r, nil
		}
		t.Fatal("requested unexpected page")
		return nil, nil
	})
	first, err := readComments(t.Context(), "Acme", "repo", 82, 1, transport)
	if err != nil || !first.HasNext || len(first.Comments) != 2 || requests != 1 {
		t.Fatalf("unexpected first page: %+v, %v", first, err)
	}
	want := Comment{Author: "alice", Body: "### Title\n\n    code", CreatedAt: time.Date(2020, 4, 3, 2, 1, 0, 0, time.UTC)}
	if first.Comments[0] != want || first.Comments[1].Author != "Deleted user" || first.Comments[1].Body != "" {
		t.Fatalf("lost or unsafe comment content: %+v", first.Comments)
	}
	last, err := readComments(t.Context(), "Acme", "repo", 82, 2, transport)
	if err != nil || last.HasNext || len(last.Comments) != 0 || requests != 2 {
		t.Fatalf("unexpected empty last page: %+v, %v", last, err)
	}
}

func TestBadCommentPages(t *testing.T) {
	t.Setenv("GH_TOKEN", "local-token")
	const comment = `{"created_at":"2020-04-03T02:01:00Z"}`
	for _, tc := range []struct{ body, want string }{
		{`null`, "invalid"}, {`{}`, "invalid"}, {`[null]`, "invalid"},
		{`[{"created_at":"private diagnostic"}]`, "invalid"},
		{`[` + comment, "invalid"}, {`[] null`, "invalid"},
		{"[" + strings.Repeat(comment+",", commentsPerPage) + comment + "]", "page size"},
		{strings.Repeat(" ", maxResponse+1), "size limit"},
	} {
		page, err := readComments(t.Context(), "a", "b", 1, 1, transportFunc(func(*http.Request) (*http.Response, error) {
			return response(200, tc.body), nil
		}))
		if err == nil || !strings.Contains(err.Error(), tc.want) || strings.Contains(err.Error(), "private") || len(page.Comments) != 0 || page.HasNext {
			t.Errorf("unexpected page or diagnostic: %+v, %v", page, err)
		}
	}
	if _, err := readComments(t.Context(), "a", "b", 1, 0, transportFunc(func(*http.Request) (*http.Response, error) {
		t.Fatal("requested page zero")
		return nil, nil
	})); err == nil {
		t.Error("accepted page zero")
	}
}
