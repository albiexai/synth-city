package factory

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"maps"
	"math"
	"net/http"
	"os"
	"reflect"
	"strconv"
	"testing"
	"time"
)

func TestCampaignsReadRosterAndIsolateFailures(t *testing.T) {
	const presets = "/api/v1/agent-teams/presets"
	c := serve(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet {
			t.Errorf("unexpected method %s", r.Method)
		}
		switch r.URL.RequestURI() {
		case presets:
			io.WriteString(w, `{"presets":[{"id":8,"name":"\u001b[33mRelease"},{"id":9,"name":"Old"},{"id":2,"name":"Docs"},{"id":3,"name":"Ops"},{"id":4,"name":"Web"}]}`)
		case presets + "/8/summary":
			io.WriteString(w, `{"preset_id":8,"description":"\u001b[32mShip\nnext","parent_issue_url":"https://github.com/acme/release/issues/720","campaign":{"selector":"milestone:\u001b[32mv2","in_scope_count":29,"closed_without_delivery_count":4,"counts":{"with_another_factory":6},"campaign_status":"finishing","done_count":12,"under_way_count":3,"attention_count":1,"queued_count":5,"not_started_count":7,"backlog_state":"available","backlog_stale":true},"attention":[],"human_actions":[{"kind":"review_pr","state":"requested","scope_id":1,"issue_number":5},{"kind":"merge_pr","state":"requested","scope_id":1,"issue_number":6}],"coverage_complete":true,"reminder_attention_complete":true,"waiting_input":[],"reminder_attention":[]}`)
		case "/api/v1/factory/campaigns?limit=1&status=live&team_id=8", "/api/v1/factory/campaigns?limit=1&status=live&team_id=4":
			// Timing and progress are independent reads.
			http.Error(w, "unavailable", http.StatusServiceUnavailable)
		case presets + "/9/summary":
			io.WriteString(w, `{"preset_id":9,"campaign":{"campaign_status":"finished","under_way_count":3}}`)
		case presets + "/2/summary":
			http.Error(w, "private upstream failure", http.StatusServiceUnavailable)
		case presets + "/3/summary":
			io.WriteString(w, `{"preset_id":3,"description":null,"campaign":{"campaign_status":null,"done_count":6,"under_way_count":0,"attention_count":0,"queued_count":2,"not_started_count":null,"backlog_state":"backlog unavailable"},"attention":[],"human_actions":[]}`)
		case presets + "/4/summary":
			io.WriteString(w, `{"preset_id":4,"campaign":{"campaign_status":"active","done_count":1,"under_way_count":0,"attention_count":0,"queued_count":0,"backlog_state":"backlog unavailable"}}`)
		default:
			t.Errorf("unexpected request %s", r.URL)
			http.NotFound(w, r)
		}
	})
	rows, err := c.Campaigns(t.Context(), 0)
	if err != nil || len(rows) != 4 {
		t.Fatalf("Campaigns: %+v, %v", rows, err)
	}
	if want := (CampaignProgress{Team: Team{ID: 8, Name: "Release"}, Name: "Ship next", ParentIssue: "acme/release#720", Status: "finishing", Selector: "milestone:v2", Done: 12, UnderWay: 3, Attention: 1, Queued: 5, ToDo: 12, InScope: 29, Closed: 4, Elsewhere: 6, BacklogKnown: true, BacklogStale: true, NeedsYou: 2}); !reflect.DeepEqual(rows[0], want) {
		t.Errorf("known backlog: got %+v, want %+v", rows[0], want)
	}
	var he *HTTPError
	if rows[1].Team != (Team{ID: 2, Name: "Docs"}) || !errors.As(rows[1].Err, &he) || he.Status != http.StatusServiceUnavailable {
		t.Errorf("unavailable summary lost: %+v", rows[1])
	}
	if want := (CampaignProgress{Team: Team{ID: 3, Name: "Ops"}, Name: "Ops", Status: "observed", Done: 6, Queued: 2, ToDo: 2, NeedsUnknown: true}); !reflect.DeepEqual(rows[2], want) {
		t.Errorf("unknown backlog: got %+v, want %+v", rows[2], want)
	}
	// Needs you that cannot be read is not the same as nothing to do.
	if !rows[3].NeedsUnknown || rows[3].Err != nil {
		t.Errorf("unreadable Needs you: %+v", rows[3])
	}
}

func TestSelectedCampaignReadsItsRecordedStart(t *testing.T) {
	c := serve(t, func(w http.ResponseWriter, r *http.Request) {
		if r.URL.RequestURI() == "/api/v1/factory/campaigns?limit=1&status=live&team_id=42" {
			io.WriteString(w, `{"schema_version":1,"total":1,"campaigns":[{"team":{"id":42},"status":"active","started_at":"2026-11-30T12:55:00+02:00"}],"generated_at":"2026-12-01T10:55:00.123"}`)
			return
		}
		if r.Method != http.MethodGet || r.URL.RequestURI() != "/api/v1/agent-teams/presets/42/summary" {
			t.Errorf("unexpected request %s %s", r.Method, r.URL)
		}
		io.WriteString(w, `{"preset_id":42,"campaign":{"campaign_status":"active","done_count":0,"under_way_count":0,"attention_count":0,"queued_count":0,"not_started_count":0,"backlog_state":"available"}}`)
	})
	rows, err := c.Campaigns(t.Context(), 42)
	want := []CampaignProgress{{Team: Team{ID: 42, Name: "Team #42"}, Name: "Team #42", Status: "active", BacklogKnown: true, NeedsUnknown: true,
		StartedAt: time.Date(2026, 11, 30, 10, 55, 0, 0, time.UTC), AsOf: time.Date(2026, 12, 1, 10, 55, 0, 123000000, time.UTC)}}
	if err != nil || !reflect.DeepEqual(rows, want) {
		t.Fatalf("selected campaign: %+v, %v", rows, err)
	}
	if _, err := c.Campaigns(t.Context(), -1); err == nil {
		t.Error("accepted negative team ID")
	}
}

func campaignWire(t *testing.T, overrides map[string]any) []byte {
	t.Helper()
	// No campaign record, with done and not-started work but no signal of activity.
	campaign := map[string]any{"done_count": 4, "under_way_count": 0, "attention_count": 0, "queued_count": 0, "not_started_count": 5, "backlog_state": "available"}
	for k, v := range overrides {
		campaign[k] = v
	}
	raw, err := json.Marshal(map[string]any{"preset_id": 4, "campaign": campaign})
	if err != nil {
		t.Fatal(err)
	}
	return raw
}

// A list the answer does not have is nil, so the page can tell it from an empty one.
func TestCampaignDecodeKeepsTheIDAndTheLists(t *testing.T) {
	order := []any{map[string]any{"scope_id": 1, "issue_number": 2634, "dispatch_position": 3, "title": "Ne\x1b[2Jxt"}}
	done := []any{
		map[string]any{"title": "Ne\x1b[2Jwest", "merged_at": "2026-12-24T09:10:00"}, // no suffix is UTC
		map[string]any{"title": "No time", "merged_at": nil},
		map[string]any{"title": "Zoned", "merged_at": "2026-12-24T10:00:00+02:00"},
		map[string]any{"title": "A fourth is not shown", "merged_at": nil},
	}
	groups := []any{
		map[string]any{"area": "Other", "count": 2}, map[string]any{"area": "empty", "count": 0},
		map[string]any{"area": "co\x1b[2Jre", "count": 9},
	}
	for name, tc := range map[string]struct {
		fields    map[string]any
		id        int64
		next      []QueuedIssue
		delivered []Delivery
		areas     []AreaCount
	}{
		"all": {map[string]any{"campaign_id": 7, "dispatch_order": order, "latest_done": done, "not_started_groups": groups}, 7,
			[]QueuedIssue{{Position: 3, Number: 2634, Title: "Next"}},
			[]Delivery{{Title: "Newest", At: time.Date(2026, 12, 24, 9, 10, 0, 0, time.UTC)}, {Title: "No time"}, {Title: "Zoned", At: time.Date(2026, 12, 24, 8, 0, 0, 0, time.UTC)}},
			[]AreaCount{{"core", 9}, {"Other", 2}}},
		"empty": {map[string]any{"campaign_id": nil, "dispatch_order": []any{}, "latest_done": []any{}, "not_started_groups": []any{}}, 0,
			[]QueuedIssue{}, []Delivery{}, nil},
		"older": {nil, 0, nil, nil, nil},
	} {
		fields := map[string]any{"campaign_status": "active"}
		maps.Copy(fields, tc.fields)
		row := decodeCampaign(campaignWire(t, fields), Team{ID: 4, Name: "Launch"})
		if row.Err != nil || row.ID != tc.id || !reflect.DeepEqual(row.Next, tc.next) {
			t.Errorf("%s: id %d, next %#v, %v", name, row.ID, row.Next, row.Err)
		}
		if !reflect.DeepEqual(row.Delivered, tc.delivered) || !reflect.DeepEqual(row.NotStarted, tc.areas) {
			t.Errorf("%s: delivered %#v, areas %#v", name, row.Delivered, row.NotStarted)
		}
	}
}

// delivered_recent has all rows and their numbers. A controller without it
// keeps the three rows of latest_done.
func TestCampaignDecodeKeepsAllRecentDeliveries(t *testing.T) {
	latest := []any{map[string]any{"title": "Old field", "merged_at": nil}}
	var recent []any
	want := []Delivery{}
	for i := range 5 {
		recent = append(recent, map[string]any{"issue_number": 40 - i, "title": "Re\x1b[2Jcent", "merged_at": "2026-12-24T09:10:00"})
		want = append(want, Delivery{Number: int64(40 - i), Title: "Recent", At: time.Date(2026, 12, 24, 9, 10, 0, 0, time.UTC)})
	}
	for name, tc := range map[string]struct {
		recent any
		want   []Delivery
	}{
		"all rows":   {recent, want},
		"none known": {[]any{}, []Delivery{}},
		"null":       {nil, []Delivery{{Title: "Old field"}}},
	} {
		row := decodeCampaign(campaignWire(t, map[string]any{"campaign_status": "active", "latest_done": latest, "delivered_recent": tc.recent}), Team{ID: 4})
		if row.Err != nil || !reflect.DeepEqual(row.Delivered, tc.want) {
			t.Errorf("%s: delivered %#v, %v", name, row.Delivered, row.Err)
		}
	}
}

// Counts that cannot be true give no chart, not a chart of zeroes.
func TestCampaignDecodeCountsDeliveriesOfEachHour(t *testing.T) {
	hours := func(counts ...int) map[string]any { return map[string]any{"counts": counts} }
	for name, tc := range map[string]struct {
		value   any // delivered_per_hour; done_count is 4
		counts  []int
		atLeast bool
	}{
		"hours":              {hours(1, 0, 3), []int{1, 0, 3}, false},
		"some times unknown": {map[string]any{"counts": []int{1}, "incomplete": true}, []int{1}, true},
		"no full hour yet":   {hours(), nil, false},
		"null":               {nil, nil, false},
		"negative":           {hours(1, -1), nil, false},
		"more than done":     {hours(2, 3), nil, false},
		"too many hours":     {hours(make([]int, 13)...), nil, false},
	} {
		row := decodeCampaign(campaignWire(t, map[string]any{"campaign_status": "active", "delivered_per_hour": tc.value}), Team{ID: 4})
		if row.Err != nil || !reflect.DeepEqual(row.PerHour, tc.counts) || row.PerHourAtLeast != tc.atLeast {
			t.Errorf("%s: hours %v, at least %t, %v", name, row.PerHour, row.PerHourAtLeast, row.Err)
		}
	}
}

// Issue numbers are unique only within a repository, so a row needs both.
func TestCampaignDecodeKeepsTheRepositoryOfNextRows(t *testing.T) {
	row := decodeCampaign(campaignWire(t, map[string]any{"dispatch_order": []any{
		map[string]any{"issue_number": 7, "repository": "octo/app"},
		map[string]any{"issue_number": 7, "repository": "octo/\x1b[2Jdocs"},
		map[string]any{"issue_number": 8}, // an older answer can omit it
	}}), Team{ID: 4, Name: "Launch"})
	want := []QueuedIssue{{Number: 7, Repository: "octo/app"}, {Number: 7, Repository: "octo/docs"}, {Number: 8}}
	if row.Err != nil || !reflect.DeepEqual(row.Next, want) {
		t.Fatalf("next %#v, %v", row.Next, row.Err)
	}
}

// The finish day counts only the done issues delivered at or after the start. A
// count that the answer cannot give must not read as zero.
func TestCampaignDecodeCountsDeliveriesSinceStart(t *testing.T) {
	for name, tc := range map[string]struct {
		value any // delivered_since_start; done_count is 4
		count int
		known bool
	}{
		"some before the start": {map[string]any{"count": 3, "incomplete": false}, 3, true},
		"all before the start":  {map[string]any{"count": 0, "incomplete": false}, 0, true},
		"none before the start": {map[string]any{"count": 4, "incomplete": false}, 4, true},
		"null":                  {nil, 0, false},
		"incomplete":            {map[string]any{"count": 3, "incomplete": true}, 0, false},
		"no incomplete mark":    {map[string]any{"count": 3}, 0, false},
		"no count":              {map[string]any{"incomplete": false}, 0, false},
		"negative":              {map[string]any{"count": -1, "incomplete": false}, 0, false},
		"more than done":        {map[string]any{"count": 5, "incomplete": false}, 0, false},
	} {
		row := decodeCampaign(campaignWire(t, map[string]any{"campaign_status": "active", "delivered_since_start": tc.value}), Team{ID: 4})
		if row.Err != nil || row.Done != 4 || row.SinceStart != tc.count || row.SinceStartKnown != tc.known {
			t.Errorf("%s: done %d, since start %d known %t, %v", name, row.Done, row.SinceStart, row.SinceStartKnown, row.Err)
		}
	}
	// A 4.6 controller does not send the field.
	if row := decodeCampaign(campaignWire(t, map[string]any{"campaign_status": "active"}), Team{ID: 4}); row.Err != nil || row.SinceStartKnown {
		t.Errorf("older answer: since start %d known %t, %v", row.SinceStart, row.SinceStartKnown, row.Err)
	}
}

func TestCampaignVisibility(t *testing.T) {
	for _, tc := range []struct {
		name   string
		fields map[string]any
		status string
	}{
		{"done and backlog alone", nil, ""},
		{"planned decisions only", map[string]any{"decisions_ahead": []any{map[string]string{"state": "now"}}}, ""},
		{"older busy team", map[string]any{"under_way_count": 1}, "observed"},
		{"explicit null and attention", map[string]any{"campaign_status": nil, "attention_count": 1}, "observed"},
		{"dispatch order only", map[string]any{"dispatch_order": []any{map[string]int{"scope_id": 4}}}, "observed"},
		{"finished despite activity", map[string]any{"campaign_status": "finished", "queued_count": 1}, ""},
		{"finishing without activity", map[string]any{"campaign_status": "finishing"}, "finishing"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			row := decodeCampaign(campaignWire(t, tc.fields), Team{ID: 4, Name: "Launch"})
			if row.Err != nil || row.Status != tc.status {
				t.Errorf("want status %q: %+v", tc.status, row)
			}
		})
	}
}

func TestInvalidCampaignSummaryIsUnavailable(t *testing.T) {
	team := Team{ID: 4, Name: "Tools"}
	for name, raw := range map[string][]byte{
		"missing campaign":         []byte(`{"preset_id":4}`),
		"wrong team":               []byte(`{"preset_id":7,"campaign":{"campaign_status":"finished"}}`),
		"missing counts":           []byte(`{"preset_id":4,"campaign":{"campaign_status":"active","backlog_state":"available"}}`),
		"negative underway":        campaignWire(t, map[string]any{"under_way_count": -1}),
		"null queued":              campaignWire(t, map[string]any{"queued_count": nil}),
		"available without count":  campaignWire(t, map[string]any{"not_started_count": nil}),
		"negative unknown backlog": campaignWire(t, map[string]any{"backlog_state": "backlog unavailable", "not_started_count": -2}),
		"overflowing todo":         campaignWire(t, map[string]any{"queued_count": math.MaxInt}),
		"unrecognized status":      campaignWire(t, map[string]any{"campaign_status": "unknown"}),
	} {
		t.Run(name, func(t *testing.T) {
			row := decodeCampaign(raw, team)
			if !errors.Is(row.Err, ErrSchema) || row.Team != team {
				t.Fatalf("malformed progress not identified: %+v", row)
			}
		})
	}
}

func TestCampaignCancellationIsNotATeamFailure(t *testing.T) {
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	c := serve(t, func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/api/v1/agent-teams/presets" {
			io.WriteString(w, `{"presets":[{"id":1,"name":"A"},{"id":2,"name":"B"}]}`)
			return
		}
		cancel()
		<-r.Context().Done()
	})
	if rows, err := c.Campaigns(ctx, 0); !errors.Is(err, context.Canceled) || len(rows) != 0 {
		t.Fatalf("canceled summary requests: %+v, %v", rows, err)
	}
}

// v47Wire is one answer of a v4.7 wire fixture (DP-K1a), and the team that it is about.
func v47Wire(t *testing.T, name, view string) (body string, team int64) {
	t.Helper()
	b, err := os.ReadFile("../../../../backend/tests/fixtures/v47_wire/" + name + ".json")
	if err != nil {
		t.Fatal(err)
	}
	var file map[string]json.RawMessage
	var summary struct {
		Team int64 `json:"preset_id"`
	}
	if err := errors.Join(json.Unmarshal(b, &file), json.Unmarshal(file["summary"], &summary)); err != nil || file[view] == nil {
		t.Fatalf("%s has no %s: %v", name, view, err)
	}
	return string(file[view]), summary.Team
}

// DP-K1: the campaign counts of a v4.7 answer. An unknown backlog stays unknown.
func TestCampaignReadsTheV47Wire(t *testing.T) {
	type counts struct {
		done, underWay, toDo int
		known, stale         bool
	}
	for name, want := range map[string]*counts{
		"unread_repository":        {},
		"before_first_reading":     {underWay: 1},
		"finished_with_uncertain":  {done: 2, known: true},
		"held_item":                {toDo: 2, known: true},
		"not_started_with_reason":  {toDo: 2, known: true},
		"dependency_problems":      {toDo: 2, known: true},
		"deliveries":               {done: 3, toDo: 1, known: true},
		"deliveries_without_start": nil, // no campaign record and nothing open: no row
	} {
		body, team := v47Wire(t, name, "summary")
		c := teamClient(t, map[string]string{teamsPath + "/" + strconv.FormatInt(team, 10) + "/summary": body})
		rows, err := c.Campaigns(t.Context(), team)
		if err != nil || len(rows) > 1 || len(rows) == 1 && (rows[0].Err != nil || rows[0].Status != "active") {
			t.Fatalf("%s: %+v, %v", name, rows, err)
		}
		var got *counts
		if len(rows) == 1 {
			r := rows[0]
			got = &counts{r.Done, r.UnderWay, r.ToDo, r.BacklogKnown, r.BacklogStale}
		}
		if !reflect.DeepEqual(got, want) {
			t.Errorf("%s: %+v, want %+v", name, got, want)
		}
	}
}

// DP-K1: the work list of a v4.7 answer, with a held item.
func TestWorkListReadsTheV47Wire(t *testing.T) {
	for name, want := range map[string][]string{
		"unread_repository":       nil,
		"before_first_reading":    {"#1 dispatched active"},
		"finished_with_uncertain": {"#2 merged finished", "#1 merged finished"},
		"held_item":               {"#1 pending queued"},
		"not_started_with_reason": nil,
	} {
		body, _ := v47Wire(t, name, "work")
		page, err := serve(t, func(w http.ResponseWriter, _ *http.Request) { io.WriteString(w, body) }).
			List(t.Context(), Query{Campaign: 1, Category: "all"})
		var got []string
		for _, item := range page.Items {
			got = append(got, "#"+strconv.FormatInt(item.IssueNumber, 10)+" "+item.Status+" "+item.Category)
		}
		if err != nil || !reflect.DeepEqual(got, want) {
			t.Errorf("%s: %q, %v, want %q", name, got, err, want)
		}
	}
}
