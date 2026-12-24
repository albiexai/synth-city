package factory

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
)

// testdata holds the response objects from work-items.active and work-item.pending
// in backend/tests/factory/fixtures/v1-p04, so the module can also run alone.
func fixture(t *testing.T, name string) []byte {
	t.Helper()
	b, err := os.ReadFile(filepath.Join("testdata", name+".json"))
	if err != nil {
		t.Fatal(err)
	}
	return b
}
func serve(t *testing.T, h http.HandlerFunc) *Client {
	t.Helper()
	s := httptest.NewServer(h)
	t.Cleanup(s.Close)
	c, err := New(s.URL)
	if err != nil {
		t.Fatal(err)
	}
	return c
}

func TestReadWork(t *testing.T) {
	list := fixture(t, "active")
	detail := fixture(t, "pending")
	const cursor = "opaque/+?&x=%Z"
	c := serve(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet {
			t.Errorf("unexpected method %s", r.Method)
		}
		switch r.URL.Path {
		case workPath:
			q := r.URL.Query()
			if len(q) != 3 || q.Get("cursor") != cursor || q.Get("team_id") != "2" || q.Get("category") != "active" {
				t.Errorf("wrong query %v", q)
			}
			w.Write(list)
		case workPath + "/1":
			if r.URL.RawQuery != "" {
				t.Error("detail used list filters")
			}
			w.Write(detail)
		default:
			http.NotFound(w, r)
		}
	})
	p, err := c.List(t.Context(), Query{Team: 2, Category: "active", Cursor: cursor})
	if err != nil {
		t.Fatal(err)
	}
	want := Work{ID: 124, TeamID: 2, OwnerSlotID: 4, GitHubOwner: "fixture", GitHubRepo: "shared", IssueNumber: 124, Title: "Fixture issue 124", Category: "active", Team: "Fixture team 2", Repository: "fixture/shared", Owner: "Owner", Waiting: "No verification head is recorded yet.", Actor: "unknown", Reason: "no_head_recorded", Status: "verifying", Session: "bound"}
	if len(p.Items) != 1 || p.Items[0] != want || p.Counts["active"] != 24 || p.Total != 24 || p.NextCursor == "" || !bytes.Equal(p.Raw, list) {
		t.Fatal("wrong projected list or raw response")
	}
	d, err := c.Show(t.Context(), 1)
	if err != nil {
		t.Fatal(err)
	}
	if d.Work.Title != "Fixture issue 1" || d.Work.Owner != "" || d.Work.OwnerSlotID != 0 || d.Work.TeamID != 1 || d.Work.Waiting != "Waiting for dispatch." || d.Work.Session != "unknown" || !bytes.Equal(d.Raw, detail) {
		t.Fatal("wrong projected detail or raw response")
	}
}

func TestCampaignWorkRequiresConfirmedScope(t *testing.T) {
	list := fixture(t, "active")
	for _, tc := range []struct {
		name                   string
		team, filter, campaign int
	}{
		{"confirmed", 2, 19, 19},
		{"filter ignored", 2, 0, 0},
		{"wrong campaign", 2, 19, 33},
		{"wrong team", 3, 19, 19},
		{"wrong filter", 2, 33, 19},
		{"wrong row team", 2, 19, 19},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var data wire
			if err := json.Unmarshal(list, &data); err != nil {
				t.Fatal(err)
			}
			data["filters"] = wire{"team_id": tc.team, "campaign_id": tc.filter, "category": "active", "sort": "status"}
			if tc.campaign != 0 {
				data["campaign"] = wire{"id": tc.campaign, "selector": "milestone:April"}
			}
			if tc.name == "wrong row team" {
				row := data["items"].([]any)[0].(map[string]any)
				row["team"] = wire{"id": 3, "name": "Other team"}
			}
			c := serve(t, func(w http.ResponseWriter, r *http.Request) {
				q := r.URL.Query()
				if r.URL.Path != workPath || r.Method != http.MethodGet || q.Get("campaign_id") != "19" ||
					q.Get("team_id") != "2" || q.Get("category") != "active" || q.Get("sort") != "status" || q.Get("cursor") != "more" {
					t.Errorf("unexpected request %s %s", r.Method, r.URL)
				}
				json.NewEncoder(w).Encode(data)
			})
			got, err := c.List(t.Context(), Query{Team: 2, Campaign: 19, Category: "active", Sort: "status", Cursor: "more"})
			if tc.name == "confirmed" {
				if err != nil || got.CampaignSelector != "milestone:April" || got.Total != 24 || got.Counts["active"] != 24 {
					t.Fatalf("campaign totals: %d %v %v", got.Total, got.Counts, err)
				}
			} else if !errors.Is(err, ErrSchema) || got.Counts != nil {
				t.Fatalf("accepted unconfirmed counts: %v %v", got.Counts, err)
			}
		})
	}
}

func issueRow(id, number int64, repo string) string {
	return fmt.Sprintf(`{
		"item":{"id":%d,"issue_number":%d,"issue_title":"Issue","dispatch_status":"running"},
		"category":"active","team":{"name":"Team"},"session":{"state":"unknown"},
		"repository":{"display_name":"Project","github":{"owner":"org","name":%q}}
	}`, id, number, repo)
}

func issuePage(next string, total int, rows ...string) string {
	cursor := "null"
	if next != "" {
		cursor = strconv.Quote(next)
	}
	return fmt.Sprintf(`{"schema_version":1,"items":[%s],"total":%d,"has_more":%t,"next_cursor":%s,
		"counts":{"total":%d,"queued":0,"active":%d,"review":0,"attention":0,"finished":0,"unknown":0}}`,
		strings.Join(rows, ","), total, next != "", cursor, total, total)
}

func TestSearchIssueAcrossControllers(t *testing.T) {
	const cursor = "opaque/+&?="
	a, b := issueRow(711, 42, "alpha"), issueRow(712, 42, "beta")
	for _, tc := range []struct {
		name  string
		pages map[string]string
		want  []int64
	}{
		{"filtered", map[string]string{"": issuePage("", 2, a, b)}, []int64{711, 712}},
		{"legacy", map[string]string{
			"":     issuePage(cursor, 6, issueRow(42, 420, "alpha"), issueRow(710, 42, "")),
			cursor: issuePage("last", 6, a),
			"last": issuePage("", 6, a, b, issueRow(713, 142, "beta")),
		}, []int64{711, 712}},
		{"no linked match", map[string]string{"": issuePage("", 1, issueRow(42, 42, ""))}, nil},
	} {
		t.Run(tc.name, func(t *testing.T) {
			c := serve(t, func(w http.ResponseWriter, r *http.Request) {
				q := r.URL.Query()
				if r.Method != http.MethodGet || r.URL.Path != workPath || q.Get("team_id") != "3" ||
					q.Get("category") != "active" || q.Get("issue_number") != "42" {
					t.Errorf("unexpected lookup request: %s %s", r.Method, r.URL)
				}
				page, ok := tc.pages[q.Get("cursor")]
				if !ok {
					http.Error(w, "unexpected cursor", http.StatusBadRequest)
					return
				}
				io.WriteString(w, page)
			})
			got, err := c.SearchIssue(t.Context(), Query{Team: 3, Category: "active", Cursor: "old-board-page"}, 42)
			if err != nil || len(got) != len(tc.want) {
				t.Fatalf("matches: %+v, %v; want work IDs %v", got, err, tc.want)
			}
			for i, id := range tc.want {
				if got[i].ID != id || got[i].IssueNumber != 42 {
					t.Errorf("match %d: %+v; want work %d for issue #42", i, got[i], id)
				}
			}
		})
	}
}

func TestSearchIssueReturnsNoPartialMatchesOnFailure(t *testing.T) {
	first := issuePage("next", 2, issueRow(711, 42, "alpha"))
	for _, reason := range []string{"http", "schema", "cursor cycle", "cancel"} {
		t.Run(reason, func(t *testing.T) {
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			var requests atomic.Int32
			c := serve(t, func(w http.ResponseWriter, r *http.Request) {
				if requests.Add(1) > 3 {
					http.Error(w, "cursor cycle not detected", http.StatusBadRequest)
					return
				}
				if r.URL.Query().Get("cursor") == "" {
					io.WriteString(w, first)
					return
				}
				switch reason {
				case "http":
					w.WriteHeader(http.StatusServiceUnavailable)
				case "schema":
					io.WriteString(w, `{}`)
				case "cursor cycle":
					next := "other"
					if r.URL.Query().Get("cursor") == "other" {
						next = "next"
					}
					io.WriteString(w, issuePage(next, 2))
				case "cancel":
					cancel()
					<-r.Context().Done()
				}
			})
			got, err := c.SearchIssue(ctx, Query{}, 42)
			if got != nil || err == nil {
				t.Fatalf("incomplete search: got %+v, %v", got, err)
			}
			switch reason {
			case "http":
				var status *HTTPError
				if !errors.As(err, &status) || status.Status != http.StatusServiceUnavailable {
					t.Errorf("wrong status: %v", err)
				}
			case "cancel":
				if !errors.Is(err, context.Canceled) {
					t.Errorf("expected cancellation: %v", err)
				}
			default:
				if !errors.Is(err, ErrSchema) {
					t.Errorf("expected malformed response: %v", err)
				}
			}
		})
	}
}

func TestSearchIssueRejectsInvalidNumber(t *testing.T) {
	c := serve(t, func(http.ResponseWriter, *http.Request) {
		t.Error("invalid search reached controller")
	})
	for _, n := range []int64{0, -1} {
		if got, err := c.SearchIssue(t.Context(), Query{}, n); err == nil || got != nil {
			t.Errorf("issue number %d: got %+v, %v", n, got, err)
		}
	}
}

func TestIssueReferenceIndependentOfBoardIdentity(t *testing.T) {
	raw := bytes.Replace(fixture(t, "pending"), []byte(`"issue_number": 1`), []byte(`"issue_number": 87`), 1)
	raw = bytes.Replace(raw, []byte(`"display_name": "fixture/shared"`), []byte(`"display_name": "Local project"`), 1)
	d, err := decodeDetail(raw, 1)
	if err != nil || d.Work.GitHubOwner != "fixture" || d.Work.GitHubRepo != "shared" || d.Work.IssueNumber != 87 {
		t.Fatalf("wrong canonical issue reference: %+v, %v", d.Work, err)
	}
	if d.Work.PR != 0 {
		t.Fatalf("an item without a pull request reported PR %d", d.Work.PR)
	}
	withPR := bytes.Replace(raw, []byte(`"pr_number": null`), []byte(`"pr_number": 31`), 1)
	if d, err := decodeDetail(withPR, 1); err != nil || d.Work.PR != 31 {
		t.Fatalf("pull request number lost: %+v, %v", d.Work, err)
	}
	// Without a validated repository the PR number cannot name a URL.
	if d, err := decodeDetail(bytes.Replace(withPR, []byte(`"github"`), []byte(`"unused"`), 1), 1); err != nil || d.Work.PR != 0 {
		t.Fatalf("pull request kept without a repository: %+v, %v", d.Work, err)
	}
	for _, field := range []string{`"github"`, `"issue_number"`} {
		d, err := decodeDetail(bytes.Replace(raw, []byte(field), []byte(`"unused"`), 1), 1)
		if err != nil || d.Work.ID != 1 || d.Work.Repository != "Local project" || d.Work.IssueNumber != 0 {
			t.Errorf("board lost item or inferred reference without %s: %+v, %v", field, d.Work, err)
		}
	}
}

func TestBackendFixtureParity(t *testing.T) {
	dir := filepath.Join("..", "..", "..", "..", "backend", "tests", "factory", "fixtures", "v1-p04")
	if _, err := os.Stat(dir); os.IsNotExist(err) {
		t.Skip("standalone client checkout")
	} else if err != nil {
		t.Fatal(err)
	}
	for _, pair := range [][2]string{{"work-items", "active"}, {"work-items", "deferred"}, {"work-item", "pending"}} {
		b, err := os.ReadFile(filepath.Join(dir, pair[0]+".json"))
		if err != nil {
			t.Fatal(err)
		}
		var examples map[string]struct{ Response json.RawMessage }
		if err := json.Unmarshal(b, &examples); err != nil {
			t.Fatal(err)
		}
		var actual, expected bytes.Buffer
		if err := json.Compact(&actual, fixture(t, pair[1])); err != nil {
			t.Fatal(err)
		}
		if err := json.Compact(&expected, examples[pair[1]].Response); err != nil {
			t.Fatal(err)
		}
		if !bytes.Equal(actual.Bytes(), expected.Bytes()) {
			t.Fatalf("portable fixture differs from %s.%s", pair[0], pair[1])
		}
	}
}

func TestRejectMalformedObservations(t *testing.T) {
	list := fixture(t, "active")
	for name, body := range map[string][]byte{"schema": bytes.Replace(list, []byte(`"schema_version": 1`), []byte(`"schema_version": 2`), 1), "shape": []byte(`{"schema_version":1,"items":null}`), "missing title": bytes.Replace(list, []byte(`"issue_title"`), []byte(`"wrong_title"`), 1), "trailing": append(bytes.Clone(list), 'x')} {
		t.Run(name, func(t *testing.T) {
			if _, err := decodePage(body, nil); !errors.Is(err, ErrSchema) {
				t.Errorf("got %v", err)
			}
		})
	}
	if _, err := decodeDetail(fixture(t, "pending"), 2); !errors.Is(err, ErrSchema) {
		t.Errorf("mismatched detail: %v", err)
	}
}

func TestUnsafeContentOnlyInRaw(t *testing.T) {
	detail := bytes.Replace(fixture(t, "pending"), []byte("Fixture issue 1"), []byte(`bad\u001b[31m\u009d0;secret\u009c\n\u202edone👩‍💻`), 1)
	d, err := decodeDetail(detail, 1)
	if err != nil {
		t.Fatal(err)
	}
	if d.Work.Title != "bad  done👩‍💻" || !bytes.Equal(detail, d.Raw) {
		t.Error("unsafe rendered text or modified raw JSON")
	}
}

func TestHTTPFailures(t *testing.T) {
	for _, tc := range []struct {
		name       string
		status     int
		body, code string
	}{{"cursor", 422, `{"detail":{"code":"invalid_cursor","message":"SECRET"}}`, "invalid_cursor"}, {"untrusted", 503, `<p>SECRET</p>`, ""}, {"redirect", 307, "", ""}} {
		t.Run(tc.name, func(t *testing.T) {
			c := serve(t, func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != workPath {
					t.Error("followed redirect")
				}
				w.Header().Set("Location", "/unsafe")
				w.WriteHeader(tc.status)
				io.WriteString(w, tc.body)
			})
			_, err := c.List(t.Context(), Query{})
			var he *HTTPError
			if !errors.As(err, &he) || he.Status != tc.status || he.Code != tc.code || strings.Contains(err.Error(), "SECRET") {
				t.Errorf("got %v", err)
			}
		})
	}
}
func TestResponseSizeAndCancellation(t *testing.T) {
	c := serve(t, func(w http.ResponseWriter, r *http.Request) {
		chunk := make([]byte, 32<<10)
		for i := 0; i <= maxResponse/len(chunk); i++ {
			if _, err := w.Write(chunk); err != nil {
				return
			}
		}
	})
	if _, err := c.List(t.Context(), Query{}); err == nil || !strings.Contains(err.Error(), "size limit") {
		t.Errorf("oversized response: %v", err)
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := c.Show(ctx, 1); !errors.Is(err, context.Canceled) {
		t.Errorf("canceled read: %v", err)
	}
}
func TestRejectUnsafeServer(t *testing.T) {
	for _, s := range []string{"localhost:8000", "file:///etc/passwd", "http://token@localhost", "http://localhost/path", "https://localhost/?secret=1", "http://localhost/#fragment"} {
		if _, err := New(s); err == nil || strings.Contains(err.Error(), s) {
			t.Errorf("unexpected result for invalid server: %v", err)
		}
	}
}

type transportFunc func(*http.Request) (*http.Response, error)

func (f transportFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func TestUnavailableIsDistinctFromSchemaAndHTTP(t *testing.T) {
	c, err := New("http://localhost")
	if err != nil {
		t.Fatal(err)
	}
	c.http.Transport = transportFunc(func(*http.Request) (*http.Response, error) { return nil, errors.New("private upstream diagnostic") })
	_, err = c.List(t.Context(), Query{Cursor: "private cursor"})
	if !errors.Is(err, ErrUnavailable) || errors.Is(err, ErrSchema) || strings.Contains(err.Error(), "private") {
		t.Errorf("unexpected diagnostic: %v", err)
	}
}

func TestTeamsReadsOnlyRosterIdentities(t *testing.T) {
	c := serve(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "GET" || r.URL.RequestURI() != "/api/v1/agent-teams/presets" {
			t.Errorf("unexpected roster request: %s %s", r.Method, r.URL)
		}
		io.WriteString(w, `{"presets":[{"id":11,"name":"\u001b[31mRelease","slots":[{"charter":"not display data"}]}]}`)
	})
	teams, err := c.Teams(t.Context())
	if err != nil || len(teams) != 1 || teams[0] != (Team{ID: 11, Name: "Release"}) {
		t.Fatalf("unexpected roster: %+v, %v", teams, err)
	}
}

func TestPostJSONSendsBodyAndReturnsStatus(t *testing.T) {
	t.Setenv("SYNTH_CITY_OPERATOR_TOKEN", "operator-secret")
	for _, status := range []int{200, 201, 204} {
		c := serve(t, func(w http.ResponseWriter, r *http.Request) {
			body, _ := io.ReadAll(r.Body)
			if r.Method != http.MethodPost || r.URL.Path != "/api/v1/probe" || string(body) != `{"k":"v"}` || r.Header.Get("Content-Type") != "application/json" {
				t.Errorf("unexpected request %s %s %q", r.Method, r.URL.Path, body)
			}
			if r.Header.Get(operatorHeader) != "" || r.Header.Get(sessionHeader) != "" {
				t.Error("unauthenticated POST carried a credential")
			}
			w.WriteHeader(status)
			if status != 204 {
				io.WriteString(w, `{"ok":true}`)
			}
		})
		raw, got, err := c.postJSON(t.Context(), "/api/v1/probe", map[string]string{"k": "v"}, false)
		if err != nil || got != status || (status != 204) != (string(raw) == `{"ok":true}`) {
			t.Errorf("%d: got %q %d %v", status, raw, got, err)
		}
	}
}

func TestPostJSONErrorsKeepStatusAndHideBody(t *testing.T) {
	for _, status := range []int{302, 401, 409, 500} {
		c := serve(t, func(w http.ResponseWriter, r *http.Request) { http.Error(w, "private detail", status) })
		raw, got, err := c.postJSON(t.Context(), "/api/v1/probe", struct{}{}, false)
		var he *HTTPError
		if !errors.As(err, &he) || he.Status != status || got != status || raw != nil || strings.Contains(err.Error(), "private") {
			t.Errorf("%d: got %q %d %v", status, raw, got, err)
		}
	}
}

// pageWith decodes the deferred example after an edit to its top-level object.
func pageWith(t *testing.T, edit func(page map[string]any)) (Page, error) {
	t.Helper()
	var page map[string]any
	if err := json.Unmarshal(fixture(t, "deferred"), &page); err != nil {
		t.Fatal(err)
	}
	edit(page)
	raw, err := json.Marshal(page)
	if err != nil {
		t.Fatal(err)
	}
	return decodePage(raw, nil)
}

func firstRow(page map[string]any) map[string]any { return page["items"].([]any)[0].(map[string]any) }

func TestDeferredWorkDecodes(t *testing.T) {
	page, err := decodePage(fixture(t, "deferred"), nil)
	if err != nil || len(page.Items) != 1 || page.Items[0].Category != "deferred" || page.Items[0].RawCategory != "" || page.Counts["deferred"] != 1 {
		t.Fatalf("%+v %v", page, err)
	}
	if !ValidCategoryFilter("deferred") {
		t.Error("deferred is not a category filter")
	}
	// Older controllers leave a zero count out, as they do for split and waiting.
	page, err = pageWith(t, func(p map[string]any) { delete(p["counts"].(map[string]any), "deferred") })
	if err != nil || page.Counts["deferred"] != 0 {
		t.Fatalf("a missing deferred count: %+v %v", page.Counts, err)
	}
	// The other counts are still required.
	if _, err = pageWith(t, func(p map[string]any) { delete(p["counts"].(map[string]any), "finished") }); !errors.Is(err, ErrSchema) {
		t.Errorf("a missing finished count: %v", err)
	}
}

func TestUnknownFutureCategoryShowsAsUnknownAndKeepsItsValue(t *testing.T) {
	page, err := pageWith(t, func(p map[string]any) { firstRow(p)["category"] = "later" })
	if err != nil || page.Items[0].Category != "unknown" || page.Items[0].RawCategory != "later" {
		t.Fatalf("%+v %v", page.Items, err)
	}
	if !bytes.Contains(page.Raw, []byte(`"later"`)) {
		t.Error("the raw value is not kept in the raw JSON")
	}
	page, err = pageWith(t, func(p map[string]any) { firstRow(p)["category"] = "la\x1b[31mter" })
	if err != nil || strings.ContainsRune(page.Items[0].RawCategory, 0x1b) {
		t.Errorf("control characters stay in the raw category: %q %v", page.Items[0].RawCategory, err)
	}
	// A row with no category at all is still not a valid row.
	for _, bad := range []any{"", nil} {
		if _, err = pageWith(t, func(p map[string]any) { firstRow(p)["category"] = bad }); !errors.Is(err, ErrSchema) {
			t.Errorf("category %v: %v", bad, err)
		}
	}
}
