package githubissue

import (
	"errors"
	"fmt"
	"net/http"
	"strings"
	"testing"
)

// noGH keeps the tests off the machine's GitHub credentials.
func noGH(t *testing.T) {
	t.Helper()
	t.Setenv("GH_TOKEN", "")
	t.Setenv("GITHUB_TOKEN", "")
	t.Setenv("PATH", t.TempDir())
}

func TestReadPullFilesParses(t *testing.T) {
	t.Setenv("GH_TOKEN", "local-token")
	t.Setenv("GITHUB_TOKEN", "")
	t.Setenv("PATH", t.TempDir())
	got, err := readPullFiles(t.Context(), "Acme", "app", 7, transportFunc(func(req *http.Request) (*http.Response, error) {
		if req.Method != "GET" || req.URL.String() != "https://api.github.com/repos/Acme/app/pulls/7/files?per_page=100" {
			t.Errorf("did not fetch the canonical files endpoint: %s", req.URL)
		}
		if req.Header.Get("Authorization") != "Bearer local-token" {
			t.Error("incorrect credentials")
		}
		return response(200, `[
			{"filename":"src/a.go","status":"modified","additions":3,"deletions":1,"patch":"@@ -1 +1,3 @@\n-old\n+new\n+more"},
			{"filename":"logo.png","status":"added","additions":0,"deletions":0}
		]`), nil
	}))
	if err != nil || got.More || got.Total != 2 || len(got.Files) != 2 {
		t.Fatalf("files: %+v, %v", got, err)
	}
	a, b := got.Files[0], got.Files[1]
	if a.Path != "src/a.go" || a.Status != "modified" || a.Additions != 3 || a.Deletions != 1 || !a.HasPatch || a.Patch != "@@ -1 +1,3 @@\n-old\n+new\n+more" {
		t.Errorf("first file: %+v", a)
	}
	if b.Path != "logo.png" || b.HasPatch || b.Patch != "" {
		t.Errorf("a binary file shows a patch: %+v", b)
	}
}

func TestReadPullFilesSanitizesPatch(t *testing.T) {
	noGH(t)
	hostile := `@@ -1 +1 @@\n-old\u001b[31m red\n+new\t\u001b]52;c;aGk=\u0007x‮\n \u009d0;title\u009cctx`
	got, err := readPullFiles(t.Context(), "a", "b", 1, transportFunc(func(*http.Request) (*http.Response, error) {
		return response(200, `[{"filename":"f","status":"modified","additions":1,"deletions":1,"patch":"`+hostile+`"}]`), nil
	}))
	if err != nil || len(got.Files) != 1 {
		t.Fatalf("read: %+v, %v", got, err)
	}
	patch := got.Files[0].Patch
	for _, bad := range []string{"\x1b", "\x07", "\u009d", "\u009c", "‮"} {
		if strings.Contains(patch, bad) {
			t.Errorf("the patch still holds %q: %q", bad, patch)
		}
	}
	if want := "@@ -1 +1 @@\n-old red\n+new    x \n ctx"; patch != want {
		t.Errorf("patch %q, want %q", patch, want) // the diff signs and the layout stay
	}
}

func TestReadPullFilesSanitizesPaths(t *testing.T) {
	noGH(t)
	got, err := readPullFiles(t.Context(), "a", "b", 1, transportFunc(func(*http.Request) (*http.Response, error) {
		return response(200, `[{"filename":"dir/\u001b]52;c;aGk=\u0007evil\u001b[2J\nname‮.go","status":"mod\u001b[31mified\n","additions":0,"deletions":0}]`), nil
	}))
	if err != nil || len(got.Files) != 1 {
		t.Fatalf("read: %+v, %v", got, err)
	}
	f := got.Files[0]
	if f.Path != "dir/evil name .go" || f.Status != "modified" {
		t.Errorf("path %q, status %q: control sequences or line breaks remain", f.Path, f.Status)
	}
}

func TestReadPullFilesTooLarge(t *testing.T) {
	noGH(t)
	_, err := readPullFiles(t.Context(), "a", "b", 1, transportFunc(func(*http.Request) (*http.Response, error) {
		return response(200, strings.Repeat("x", maxResponse+1)), nil
	}))
	if !errors.Is(err, ErrTooLarge) {
		t.Errorf("a body over 1 MiB gave %v", err)
	}
}

func TestReadPullFilesMore(t *testing.T) {
	noGH(t)
	var files []string
	for i := range 100 {
		files = append(files, fmt.Sprintf(`{"filename":"f%d","status":"added","additions":1,"deletions":0,"patch":"+x"}`, i))
	}
	var calls []string
	got, err := readPullFiles(t.Context(), "a", "b", 9, transportFunc(func(req *http.Request) (*http.Response, error) {
		calls = append(calls, req.URL.Path)
		if strings.HasSuffix(req.URL.Path, "/files") {
			resp := response(200, "["+strings.Join(files, ",")+"]")
			resp.Header.Set("Link", `<https://api.github.com/x?page=2>; rel="next", <https://api.github.com/x?page=2>; rel="last"`)
			return resp, nil
		}
		return response(200, `{"changed_files":140,"additions":5228,"deletions":317}`), nil
	}))
	if err != nil || !got.More || got.Total != 140 || len(got.Files) != 100 || got.TotalAdditions != 5228 || got.TotalDeletions != 317 {
		t.Fatalf("more: More %v Total %d (+%d −%d) files %d, %v", got.More, got.Total, got.TotalAdditions, got.TotalDeletions, len(got.Files), err)
	}
	if len(calls) != 2 || calls[1] != "/repos/a/b/pulls/9" {
		t.Errorf("requests: %v", calls)
	}
	// Without a next link there is no second request, and Total is the number of files.
	calls = nil
	got, err = readPullFiles(t.Context(), "a", "b", 9, transportFunc(func(req *http.Request) (*http.Response, error) {
		calls = append(calls, req.URL.Path)
		return response(200, `[{"filename":"f","status":"added","additions":1,"deletions":0}]`), nil
	}))
	if err != nil || got.More || got.Total != 1 || got.TotalAdditions != 1 || got.TotalDeletions != 0 || len(calls) != 1 {
		t.Errorf("one page: %+v, %v, requests %v", got, err, calls)
	}
}

func TestPullNotFoundMessage(t *testing.T) {
	noGH(t)
	_, err := readPullFiles(t.Context(), "a", "b", 1, transportFunc(func(*http.Request) (*http.Response, error) { return response(404, "hidden"), nil }))
	if err == nil || !strings.Contains(err.Error(), "pull request") || strings.Contains(err.Error(), "issue") || strings.Contains(err.Error(), "hidden") {
		t.Errorf("the 404 message: %v", err)
	}
	_, err = read(t.Context(), "a", "b", 1, transportFunc(func(*http.Request) (*http.Response, error) { return response(404, "hidden"), nil }))
	if err == nil || !strings.Contains(err.Error(), "issue not found") {
		t.Errorf("the issue 404 message changed: %v", err)
	}
}

func TestReadPullFilesRefusesBadResponses(t *testing.T) {
	noGH(t)
	var many []string
	for range 101 {
		many = append(many, `{"filename":"f","status":"added","additions":0,"deletions":0}`)
	}
	for name, body := range map[string]string{
		"not JSON":       `{"message":"sensitive"}`,
		"trailing text":  `[]xxx`,
		"negative count": `[{"filename":"f","status":"added","additions":-1,"deletions":0}]`,
		"no file name":   `[{"filename":"","status":"added","additions":0,"deletions":0}]`,
		"101 files":      "[" + strings.Join(many, ",") + "]",
	} {
		_, err := readPullFiles(t.Context(), "a", "b", 1, transportFunc(func(*http.Request) (*http.Response, error) { return response(200, body), nil }))
		if err == nil || !strings.Contains(err.Error(), "invalid GitHub pull request") || strings.Contains(err.Error(), "sensitive") {
			t.Errorf("%s: %v", name, err)
		}
	}
	// A redirect is not followed, and an invalid reference makes no request.
	_, err := readPullFiles(t.Context(), "a", "b", 1, transportFunc(func(req *http.Request) (*http.Response, error) {
		if req.URL.Host != "api.github.com" {
			t.Fatal("followed redirect")
		}
		resp := response(302, "")
		resp.Header.Set("Location", "https://other.invalid/x")
		return resp, nil
	}))
	if err == nil || !strings.Contains(err.Error(), "302") {
		t.Errorf("redirect: %v", err)
	}
	if _, err := readPullFiles(t.Context(), "a", "../b", 1, transportFunc(func(*http.Request) (*http.Response, error) {
		t.Fatal("made a request for an invalid reference")
		return nil, nil
	})); err == nil {
		t.Error("invalid reference accepted")
	}
}

func TestReadPullFilesBlankPatchHasNoPatch(t *testing.T) {
	noGH(t)
	got, err := readPullFiles(t.Context(), "a", "b", 1, transportFunc(func(*http.Request) (*http.Response, error) {
		return response(200, `[{"filename":"f","status":"modified","additions":0,"deletions":0,"patch":"\u001b[31m\u001b[0m \n  "}]`), nil
	}))
	if err != nil || len(got.Files) != 1 || got.Files[0].HasPatch || got.Files[0].Patch != "" {
		t.Fatalf("a patch that is blank once cleaned counts as a patch: %+v, %v", got, err)
	}
}

func TestReadPullFilesRefusesTotalsBelowTheFilesRead(t *testing.T) {
	noGH(t)
	files := `[{"filename":"f","status":"added","additions":50,"deletions":5}]`
	for name, pr := range map[string]string{
		"fewer additions": `{"changed_files":3,"additions":10,"deletions":5}`,
		"fewer deletions": `{"changed_files":3,"additions":50,"deletions":1}`,
		"fewer files":     `{"changed_files":0,"additions":50,"deletions":5}`,
	} {
		_, err := readPullFiles(t.Context(), "a", "b", 1, transportFunc(func(req *http.Request) (*http.Response, error) {
			if strings.HasSuffix(req.URL.Path, "/files") {
				resp := response(200, files)
				resp.Header.Set("Link", `<https://api.github.com/x?page=2>; rel="next"`)
				return resp, nil
			}
			return response(200, pr), nil
		}))
		if err == nil || !strings.Contains(err.Error(), "invalid GitHub pull request") {
			t.Errorf("%s: %v", name, err)
		}
	}
}
