package factory

import (
	"encoding/json"
	"errors"
	"net/http"
	"slices"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"
)

// The cases follow clients/mobile/test/overview_controller_test.dart.

func overviewWire(counts wire) wire {
	return wire{"schema_version": 1, "generated_at": "2026-03-10T12:00:00Z", "counts": counts,
		"filters": wire{}, "automation": wire{}, "reminder_attention": []any{}, "reminder_attention_complete": true}
}

func fullCounts() wire {
	return wire{"total": 12, "attention": 2, "review": 1, "active": 3, "queued": 4, "finished": 2, "unknown": 0}
}

func readOverview(t *testing.T, body wire) (Overview, error) {
	t.Helper()
	raw, _ := json.Marshal(body)
	c := serve(t, func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != overviewPath || r.URL.RawQuery != "" {
			t.Errorf("unexpected read %s?%s", r.URL.Path, r.URL.RawQuery)
		}
		w.Write(raw)
	})
	return c.Overview(t.Context())
}

func TestOverviewTakesCountsFromTheController(t *testing.T) {
	o, err := readOverview(t, overviewWire(fullCounts()))
	if err != nil {
		t.Fatal(err)
	}
	want := map[string]int{"total": 12, "attention": 2, "review": 1, "active": 3, "queued": 4, "waiting": 0, "split": 0, "finished": 2, "unknown": 0}
	for name, n := range want {
		if o.Counts[name] != n {
			t.Errorf("%s = %d, want %d", name, o.Counts[name], n)
		}
	}
	if len(o.Counts) != len(want) || !o.GeneratedAt.Equal(time.Date(2026, 3, 10, 12, 0, 0, 0, time.UTC)) {
		t.Errorf("%+v", o)
	}
	t.Run("the two additive counts are read when present", func(t *testing.T) {
		counts := fullCounts()
		counts["waiting"], counts["split"] = 5, 6
		o, err := readOverview(t, overviewWire(counts))
		if err != nil || o.Counts["waiting"] != 5 || o.Counts["split"] != 6 {
			t.Errorf("%+v, %v", o, err)
		}
	})
}

// testdata/overview.json is the response object from "normal" in
// backend/tests/factory/fixtures/v1/overview.json, so the module can also run alone.
func TestOverviewDecodesTheControllersOwnFixture(t *testing.T) {
	c := serve(t, func(w http.ResponseWriter, r *http.Request) { w.Write(fixture(t, "overview")) })
	o, err := c.Overview(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	want := map[string]int{"total": 132, "attention": 26, "review": 26, "active": 27, "queued": 14, "waiting": 0, "split": 0, "finished": 26, "unknown": 13}
	for name, n := range want {
		if o.Counts[name] != n {
			t.Errorf("%s = %d, want %d", name, o.Counts[name], n)
		}
	}
	if !o.GeneratedAt.Equal(time.Date(2026, 9, 30, 12, 0, 0, 0, time.UTC)) {
		t.Errorf("observed at %v", o.GeneratedAt)
	}
}

func TestOverviewRefusesACountItCannotTrust(t *testing.T) {
	for name, change := range map[string]func(wire){
		"missing attention": func(c wire) { delete(c, "attention") },
		"missing total":     func(c wire) { delete(c, "total") },
		"negative":          func(c wire) { c["active"] = -1 },
		"a string":          func(c wire) { c["queued"] = "4" },
		"a fraction":        func(c wire) { c["review"] = 1.5 },
		"negative waiting":  func(c wire) { c["waiting"] = -2 },
	} {
		t.Run(name, func(t *testing.T) {
			counts := fullCounts()
			change(counts)
			if _, err := readOverview(t, overviewWire(counts)); !errors.Is(err, ErrSchema) {
				t.Errorf("got %v, want a schema error", err)
			}
		})
	}
	for name, change := range map[string]func(wire){
		"no counts":      func(b wire) { delete(b, "counts") },
		"counts a list":  func(b wire) { b["counts"] = []any{} },
		"future schema":  func(b wire) { b["schema_version"] = 2 },
		"no time":        func(b wire) { delete(b, "generated_at") },
		"time without T": func(b wire) { b["generated_at"] = "yesterday" },
	} {
		t.Run(name, func(t *testing.T) {
			body := overviewWire(fullCounts())
			change(body)
			if _, err := readOverview(t, body); !errors.Is(err, ErrSchema) {
				t.Errorf("got %v, want a schema error", err)
			}
		})
	}
}

func TestOverviewRouteMissingIsNamedAndOtherErrorsAreNot(t *testing.T) {
	status := func(code int) error {
		_, err := serve(t, func(w http.ResponseWriter, r *http.Request) {
			http.Error(w, `{"detail":"x"}`, code)
		}).Overview(t.Context())
		return err
	}
	if err := status(http.StatusNotFound); !errors.Is(err, ErrOverviewMissing) || err.Error() != "Overview needs 4.5 or later" {
		t.Errorf("404: %v", err)
	}
	for _, code := range []int{http.StatusInternalServerError, http.StatusForbidden} {
		var he *HTTPError
		if err := status(code); errors.Is(err, ErrOverviewMissing) || !errors.As(err, &he) || he.Status != code {
			t.Errorf("%d: %v", code, err)
		}
	}
}

// campaignServer answers the live list and the team summaries. It records every path it serves.
type campaignServer struct {
	t         *testing.T
	pages     map[string]wire // by cursor ("" is the first page)
	summaries map[int]func(w http.ResponseWriter)
	mu        sync.Mutex
	paths     []string
}

func (s *campaignServer) client() *Client {
	return serve(s.t, func(w http.ResponseWriter, r *http.Request) {
		s.mu.Lock()
		s.paths = append(s.paths, r.URL.Path)
		s.mu.Unlock()
		if r.URL.Path == campaignsPath {
			if q := r.URL.Query(); q.Get("status") != "live" || q.Get("team_id") != "" {
				s.t.Errorf("list query %v", q)
			}
			page, ok := s.pages[r.URL.Query().Get("cursor")]
			if !ok {
				http.Error(w, "{}", http.StatusInternalServerError)
				return
			}
			json.NewEncoder(w).Encode(page)
			return
		}
		rest, ok := strings.CutPrefix(r.URL.Path, "/api/v1/agent-teams/presets/")
		id, err := strconv.Atoi(strings.TrimSuffix(rest, "/summary"))
		if answer := s.summaries[id]; ok && err == nil && answer != nil {
			answer(w)
			return
		}
		http.NotFound(w, r)
	})
}

func (s *campaignServer) read() (ActiveCampaigns, error) {
	s.t.Helper()
	return s.client().ActiveCampaigns(s.t.Context())
}

func summaryOf(team int, campaign wire) func(http.ResponseWriter) {
	return func(w http.ResponseWriter) {
		json.NewEncoder(w).Encode(wire{"preset_id": team, "campaign": campaign})
	}
}

func progressOf(done, scope any) wire {
	return wire{"campaign_status": "active", "done_count": done, "in_scope_count": scope, "closed_without_delivery_count": 1}
}

func liveRow(id, team int, selector string) wire {
	row := campaignRow(id, "active")
	row["selector"] = selector
	row["team"] = wire{"id": team, "name": "Team " + strconv.Itoa(team)}
	return row
}

func onePage(live int, rows ...wire) map[string]wire {
	return map[string]wire{"": campaignPage(rows, live, 0, "")}
}

func intAt(n *int) int {
	if n == nil {
		return -1
	}
	return *n
}

func TestActiveCampaignsJoinsEachTeamSummaryAndNothingElse(t *testing.T) {
	s := &campaignServer{t: t, pages: onePage(2, liveRow(1, 7, "label:a"), liveRow(2, 8, "label:b")),
		summaries: map[int]func(http.ResponseWriter){7: summaryOf(7, progressOf(5, 20)), 8: summaryOf(8, progressOf(0, nil))}}
	got, err := s.read()
	if err != nil || got.Incomplete || len(got.Rows) != 2 {
		t.Fatalf("%+v, %v", got, err)
	}
	a, b := got.Rows[0], got.Rows[1]
	if a.ID != 1 || a.TeamID != 7 || a.Team != "Team 7 · #7" || a.Selector != "label:a" || a.ProgressFailed ||
		intAt(a.Progress.Done) != 5 || intAt(a.Progress.InScope) != 20 || intAt(a.Progress.Closed) != 1 {
		t.Errorf("first %+v %+v", a, a.Progress)
	}
	if b.Progress == nil || intAt(b.Progress.Done) != 0 || b.Progress.InScope != nil {
		t.Errorf("an unknown scope stays unknown: %+v", b.Progress)
	}
	slices.Sort(s.paths)
	want := []string{"/api/v1/agent-teams/presets/7/summary", "/api/v1/agent-teams/presets/8/summary", campaignsPath}
	if !slices.Equal(s.paths, want) {
		t.Errorf("reads %v, want exactly %v", s.paths, want)
	}
}

func TestActiveCampaignsJoinsOnlyAUniqueCampaignOfATeam(t *testing.T) {
	s := &campaignServer{t: t, pages: onePage(2, liveRow(1, 7, "label:a"), liveRow(2, 7, "label:b")),
		summaries: map[int]func(http.ResponseWriter){7: summaryOf(7, progressOf(5, 20))}}
	got, err := s.read()
	if err != nil || len(got.Rows) != 2 || got.Rows[0].Progress != nil || got.Rows[1].Progress != nil {
		t.Fatalf("%+v, %v", got, err)
	}
	if n := countPath(s.paths, "/api/v1/agent-teams/presets/7/summary"); n != 1 {
		t.Errorf("the summary was read %d times, want 1", n)
	}
}

func countPath(paths []string, path string) int {
	n := 0
	for _, p := range paths {
		if p == path {
			n++
		}
	}
	return n
}

func TestActiveCampaignsKeepOtherRowsWhenOneSummaryFails(t *testing.T) {
	s := &campaignServer{t: t, pages: onePage(3, liveRow(1, 7, "a"), liveRow(2, 8, "b"), liveRow(3, 9, "c")),
		summaries: map[int]func(http.ResponseWriter){
			7: func(w http.ResponseWriter) { http.Error(w, "{}", http.StatusInternalServerError) },
			8: summaryOf(8, progressOf(1, 2)),
			// Team 9 has no route: the controller no longer knows it.
		}}
	got, err := s.read()
	if err != nil || got.Incomplete || len(got.Rows) != 3 {
		t.Fatalf("%+v, %v", got, err)
	}
	if r := got.Rows[0]; r.Progress != nil || !r.ProgressFailed {
		t.Errorf("failed summary: %+v", r)
	}
	if r := got.Rows[1]; r.Progress == nil || r.ProgressFailed {
		t.Errorf("good summary: %+v", r)
	}
	if r := got.Rows[2]; r.Progress != nil || r.ProgressFailed {
		t.Errorf("an unknown team is not a failure to keep: %+v", r)
	}
}

func TestActiveCampaignsReadNoProgressFromAnUnusableSummary(t *testing.T) {
	for name, answer := range map[string]func(http.ResponseWriter){
		"another team":      summaryOf(99, progressOf(1, 2)),
		"a negative count":  summaryOf(7, progressOf(-1, 2)),
		"a count as string": summaryOf(7, progressOf("1", 2)),
	} {
		t.Run(name, func(t *testing.T) {
			s := &campaignServer{t: t, pages: onePage(1, liveRow(1, 7, "a")), summaries: map[int]func(http.ResponseWriter){7: answer}}
			got, err := s.read()
			if err != nil || got.Rows[0].Progress != nil || !got.Rows[0].ProgressFailed {
				t.Errorf("%+v, %v", got, err)
			}
		})
	}
	for name, campaign := range map[string]wire{
		"a finished campaign": {"campaign_status": "finished", "done_count": 9, "in_scope_count": 9},
		"no status":           {"done_count": 9, "in_scope_count": 9},
	} {
		t.Run(name, func(t *testing.T) {
			s := &campaignServer{t: t, pages: onePage(1, liveRow(1, 7, "a")), summaries: map[int]func(http.ResponseWriter){7: summaryOf(7, campaign)}}
			got, err := s.read()
			if err != nil || got.Rows[0].Progress != nil || got.Rows[0].ProgressFailed {
				t.Errorf("%+v, %v", got, err)
			}
		})
	}
	t.Run("no campaign", func(t *testing.T) {
		s := &campaignServer{t: t, pages: onePage(1, liveRow(1, 7, "a")), summaries: map[int]func(http.ResponseWriter){7: summaryOf(7, nil)}}
		if got, err := s.read(); err != nil || got.Rows[0].Progress != nil {
			t.Errorf("%+v, %v", got, err)
		}
	})
}

func TestActiveCampaignsStopOnARefusal(t *testing.T) {
	refuse := func(code int) func(http.ResponseWriter) {
		return func(w http.ResponseWriter) { http.Error(w, `{"detail":"x"}`, code) }
	}
	for _, code := range []int{http.StatusUnauthorized, http.StatusForbidden} {
		s := &campaignServer{t: t, pages: onePage(1, liveRow(1, 7, "a")), summaries: map[int]func(http.ResponseWriter){7: refuse(code)}}
		_, err := s.read()
		var he *HTTPError
		if !errors.As(err, &he) || he.Status != code || !refused(err) {
			t.Errorf("summary %d: %v", code, err)
		}
	}
	t.Run("the first page fails", func(t *testing.T) {
		s := &campaignServer{t: t, pages: map[string]wire{}}
		if _, err := s.read(); err == nil {
			t.Error("a failed first page is an error, not an empty list")
		}
	})
}

func TestActiveCampaignsPagesAndSkipsFinishedRows(t *testing.T) {
	finished := liveRow(9, 7, "old")
	finished["status"] = "finished"
	s := &campaignServer{t: t,
		pages: map[string]wire{
			"":     campaignPage([]wire{liveRow(1, 7, "a"), finished}, 2, 1, "next"),
			"next": campaignPage([]wire{liveRow(2, 8, "b")}, 2, 1, ""),
		},
		summaries: map[int]func(http.ResponseWriter){7: summaryOf(7, progressOf(1, 2)), 8: summaryOf(8, progressOf(3, 4))}}
	got, err := s.read()
	if err != nil || got.Incomplete || len(got.Rows) != 2 || got.Rows[0].ID != 1 || got.Rows[1].ID != 2 {
		t.Fatalf("%+v, %v", got, err)
	}
	if got.Rows[0].Progress == nil || got.Rows[1].Progress == nil {
		t.Error("a finished row of the same team must not hide the live campaign's progress")
	}
}

func TestActiveCampaignsSayWhenTheListMayBeIncomplete(t *testing.T) {
	summaries := map[int]func(http.ResponseWriter){7: summaryOf(7, progressOf(1, 2))}
	t.Run("a later page fails", func(t *testing.T) {
		s := &campaignServer{t: t, pages: map[string]wire{"": campaignPage([]wire{liveRow(1, 7, "a")}, 2, 0, "gone")}, summaries: summaries}
		got, err := s.read()
		if err != nil || !got.Incomplete || len(got.Rows) != 1 || got.Rows[0].Progress != nil {
			t.Errorf("%+v, %v", got, err)
		}
	})
	t.Run("the cursor repeats", func(t *testing.T) {
		s := &campaignServer{t: t, pages: map[string]wire{
			"":      campaignPage([]wire{liveRow(1, 7, "a")}, 3, 0, "again"),
			"again": campaignPage([]wire{liveRow(2, 8, "b")}, 3, 0, "again"),
		}, summaries: summaries}
		got, err := s.read()
		if err != nil || !got.Incomplete {
			t.Errorf("%+v, %v", got, err)
		}
	})
	t.Run("fewer rows than the controller counts", func(t *testing.T) {
		s := &campaignServer{t: t, pages: onePage(3, liveRow(1, 7, "a")), summaries: summaries}
		got, err := s.read()
		if err != nil || !got.Incomplete || got.Rows[0].Progress != nil {
			t.Errorf("%+v, %v", got, err)
		}
	})
	t.Run("a campaign of a future status", func(t *testing.T) {
		odd := liveRow(2, 8, "b")
		odd["status"] = "paused-by-future"
		s := &campaignServer{t: t, pages: onePage(2, liveRow(1, 7, "a"), odd), summaries: summaries}
		got, err := s.read()
		if err != nil || !got.Incomplete || len(got.Rows) != 2 || got.Rows[1].Progress != nil {
			t.Errorf("%+v, %v", got, err)
		}
	})
	t.Run("a campaign with no team", func(t *testing.T) {
		orphan := liveRow(2, 8, "b")
		orphan["team"] = nil
		s := &campaignServer{t: t, pages: onePage(2, liveRow(1, 7, "a"), orphan), summaries: summaries}
		got, err := s.read()
		if err != nil || !got.Incomplete || got.Rows[1].Team != "Team unknown" || got.Rows[1].Progress != nil {
			t.Errorf("%+v, %v", got, err)
		}
	})
	t.Run("no live campaign", func(t *testing.T) {
		s := &campaignServer{t: t, pages: onePage(0)}
		if got, err := s.read(); err != nil || got.Incomplete || len(got.Rows) != 0 || len(s.paths) != 1 {
			t.Errorf("%+v, %v, %v", got, err, s.paths)
		}
	})
}

func TestActiveCampaignsNameACampaignWithoutShowingAnotherOnesData(t *testing.T) {
	t.Run("a repeated campaign id is shown once, without team or progress", func(t *testing.T) {
		s := &campaignServer{t: t, pages: onePage(2, liveRow(4, 7, "a"), liveRow(4, 8, "b")),
			summaries: map[int]func(http.ResponseWriter){7: summaryOf(7, progressOf(1, 2)), 8: summaryOf(8, progressOf(1, 2))}}
		got, err := s.read()
		if err != nil || len(got.Rows) != 1 || got.Rows[0].Team != "Team unknown" || got.Rows[0].Selector != "Campaign #4" || got.Rows[0].Progress != nil {
			t.Errorf("%+v, %v", got, err)
		}
	})
	t.Run("a blank selector falls back to the id", func(t *testing.T) {
		row := liveRow(5, 7, " ")
		row["selector"] = ""
		s := &campaignServer{t: t, pages: onePage(1, row)}
		if got, err := s.read(); err != nil || got.Rows[0].Selector != "Campaign #5" {
			t.Errorf("%+v, %v", got, err)
		}
	})
	t.Run("a team name with control characters is made safe", func(t *testing.T) {
		row := liveRow(6, 7, "a")
		row["team"] = wire{"id": 7, "name": "Red\x1b[31mTeam"}
		s := &campaignServer{t: t, pages: onePage(1, row)}
		if got, err := s.read(); err != nil || strings.ContainsRune(got.Rows[0].Team, 0x1b) {
			t.Errorf("%+v, %v", got, err)
		}
	})
}

func TestTeamTitle(t *testing.T) {
	for _, c := range []struct {
		id         int64
		name, want string
	}{{0, "", "Team unknown"}, {0, "Solo", "Solo"}, {7, "", "Team #7"}, {7, "Mobile", "Mobile · #7"}} {
		if got := teamTitle(c.id, c.name); got != c.want {
			t.Errorf("teamTitle(%d, %q) = %q, want %q", c.id, c.name, got, c.want)
		}
	}
}
