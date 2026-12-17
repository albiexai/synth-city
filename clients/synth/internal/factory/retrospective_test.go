package factory

import (
	"encoding/json"
	"errors"
	"maps"
	"net/http"
	"slices"
	"testing"
	"time"
)

// The cases follow clients/mobile/test/retrospective_client_test.dart.

func healthWire(changes wire) wire {
	h := wire{"schema_version": 1, "campaign_id": 9, "source": "frozen", "as_of": "2026-03-08T02:30:00",
		"item_time": wire{"timed": 3, "items": 4}, "item_time_reason": nil, "cost": wire{"value_usd": 5.75, "coverage": "partial"}}
	maps.Copy(h, changes)
	return h
}

func findingWire(changes wire) wire {
	f := wire{"title": "Queue", "reading": "The **queue** slowed the handoff.", "figures": []any{
		wire{"path": "flow.queued.median_seconds", "label": "Flow, queued: median", "value": "9.0", "unit": "minutes", "coverage": "partial", "sample_count": 5},
		wire{"path": "flow.merges", "value": 0, "unit": "count"},
	}}
	maps.Copy(f, changes)
	return f
}

func summaryWire(changes wire) wire {
	s := wire{"snapshot_version_id": 31, "snapshot_version": 2, "author_role": "leader", "author_label": "L1",
		"created_at": "2026-03-10T07:00:00+02:00", "stale": true, "findings": []any{findingWire(nil)}}
	maps.Copy(s, changes)
	return s
}

// recordClient serves one body for every request and records the paths asked for.
func recordClient(t *testing.T, body wire, status int) (*Client, *[]string) {
	t.Helper()
	raw, err := json.Marshal(body)
	if err != nil {
		t.Fatal(err)
	}
	var paths []string
	return serve(t, func(w http.ResponseWriter, r *http.Request) {
		paths = append(paths, r.URL.Path)
		if status != 0 && status != http.StatusOK {
			w.WriteHeader(status)
		}
		w.Write(raw)
	}), &paths
}

var finishedCampaign = Campaign{ID: 9, Status: "finished"}

func TestCampaignRetrospectiveReadsOnlyFinishedCampaigns(t *testing.T) {
	for _, status := range []string{"active", "finishing", "unknown"} {
		c, paths := recordClient(t, healthWire(nil), 0)
		campaign := Campaign{ID: 9, Status: status}
		_, herr := c.CampaignHealth(t.Context(), campaign)
		_, perr := c.CampaignPace(t.Context(), campaign)
		if !errors.Is(herr, ErrNotFinished) || !errors.Is(perr, ErrNotFinished) || len(*paths) != 0 {
			t.Errorf("%s: errors %v and %v, requests %q", status, herr, perr, *paths)
		}
	}
}

func TestCampaignHealthKeepsRecordedZerosApartFromAbsence(t *testing.T) {
	read := func(h wire) (CampaignHealth, error) {
		c, paths := recordClient(t, h, 0)
		got, err := c.CampaignHealth(t.Context(), finishedCampaign)
		if err == nil && !slices.Equal(*paths, []string{"/api/v1/factory/campaigns/9/health"}) {
			t.Errorf("paths %q", *paths)
		}
		return got, err
	}
	h, err := read(healthWire(nil))
	if err != nil || h.Source != "frozen" || !h.AsOf.Equal(time.Date(2026, 3, 8, 2, 30, 0, 0, time.UTC)) || *h.Timed != 3 || *h.Items != 4 || *h.ValueUSD != 5.75 || h.CostCoverage != "partial" {
		t.Fatalf("frozen timing and partial cost: %+v, %v", h, err)
	}
	zero, err := read(healthWire(wire{"item_time": wire{"timed": 0, "items": 0}, "cost": wire{"value_usd": 0, "coverage": "full"}}))
	if err != nil || zero.Timed == nil || *zero.Timed != 0 || *zero.Items != 0 || zero.ValueUSD == nil || *zero.ValueUSD != 0 {
		t.Fatalf("a recorded zero was lost: %+v, %v", zero, err)
	}
	for source, reason := range map[string]string{"frozen": "snapshot_without_item_time", "unavailable": "no_snapshot"} {
		h, err := read(healthWire(wire{"source": source, "as_of": nil, "item_time": nil, "item_time_reason": reason, "cost": wire{"value_usd": nil, "coverage": "unavailable"}}))
		if err != nil || h.Source != source || !h.AsOf.IsZero() || h.Timed != nil || h.Items != nil || h.ValueUSD != nil || h.ItemTimeReason != reason || h.CostCoverage != "unavailable" {
			t.Errorf("%s: %+v, %v", source, h, err)
		}
	}
	rejected := []wire{
		{"campaign_id": 10}, {"schema_version": 2}, {"source": "live"}, {"source": "building"},
		{"source": "unavailable"}, // Must not carry numbers from another snapshot.
		{"as_of": "2026-02-31T12:00:00"}, {"item_time": wire{"items": 4}}, {"item_time": wire{"items": 2, "timed": 3}},
		{"item_time": wire{"items": -1, "timed": 0}}, {"cost": wire{"value_usd": "free", "coverage": "full"}}, {"cost": wire{"coverage": "full"}},
	}
	for _, changes := range rejected {
		if _, err := read(healthWire(changes)); !errors.Is(err, ErrSchema) {
			t.Errorf("%v: err %v, want a schema error", changes, err)
		}
	}
	// A JSON 9.0 is a number, not an ID: Go would write 9, so these two are raw text.
	for _, raw := range []string{`{"schema_version":1,"campaign_id":9.0,"source":"frozen"}`, `{"schema_version":1.0,"campaign_id":9,"source":"frozen"}`} {
		c := serve(t, func(w http.ResponseWriter, r *http.Request) { w.Write([]byte(raw)) })
		if _, err := c.CampaignHealth(t.Context(), finishedCampaign); !errors.Is(err, ErrSchema) {
			t.Errorf("%s: %v", raw, err)
		}
	}
	missing := healthWire(nil)
	delete(missing, "item_time")
	if _, err := read(missing); !errors.Is(err, ErrSchema) {
		t.Errorf("a missing item_time section: %v", err)
	}
}

func TestCampaignPaceKeepsTheLatestAnsweredSummaryAndOnlyNullMeansNone(t *testing.T) {
	read := func(body wire) (*CampaignPace, error) {
		c, _ := recordClient(t, body, 0)
		return c.CampaignPace(t.Context(), finishedCampaign)
	}
	// The outer status and author describe the current request; the stored summary keeps its own.
	pace, err := read(wire{"status": "open", "author_role": "supervisor", "pace_summary": summaryWire(nil)})
	if err != nil || pace == nil {
		t.Fatalf("%v", err)
	}
	if pace.AuthorRole != "leader" || pace.AuthorLabel != "L1" || pace.SnapshotVersionID != 31 || pace.SnapshotVersion != 2 || !pace.Stale ||
		!pace.CreatedAt.Equal(time.Date(2026, 3, 10, 5, 0, 0, 0, time.UTC)) || len(pace.Findings) != 1 {
		t.Fatalf("%+v", pace)
	}
	f := pace.Findings[0]
	quote, fallback := f.Figures[0], f.Figures[1]
	if f.Title != "Queue" || f.Reading != "The **queue** slowed the handoff." || quote.Label != "Flow, queued: median" || quote.Value != "9.0" || quote.Unit != "minutes" ||
		quote.Coverage != "partial" || *quote.SampleCount != 5 || fallback.Label != "flow.merges" || fallback.Value != "0" || fallback.Coverage != "" || fallback.SampleCount != nil {
		t.Errorf("finding %+v", f)
	}
	if none, err := read(wire{"status": "not_requested", "pace_summary": nil}); err != nil || none != nil {
		t.Errorf("an explicit null means no stored findings: %v, %v", none, err)
	}
	for _, body := range []wire{
		{}, {"status": "not_requested"}, {"pace_summary": false},
		{"pace_summary": summaryWire(wire{"snapshot_version_id": 0})}, {"pace_summary": summaryWire(wire{"snapshot_version": "2"})},
		{"pace_summary": summaryWire(wire{"stale": nil})}, {"pace_summary": summaryWire(wire{"author_label": ""})},
		{"pace_summary": summaryWire(wire{"findings": []any{}})},
		{"pace_summary": summaryWire(wire{"findings": []any{findingWire(wire{"reading": nil, "text": "wrong field"})}})},
		{"pace_summary": summaryWire(wire{"findings": []any{findingWire(wire{"title": "   "})}})},
		{"pace_summary": summaryWire(wire{"findings": []any{findingWire(wire{"figures": []any{wire{"path": "flow.merges", "value": true, "unit": "count"}}})}})},
	} {
		if got, err := read(body); !errors.Is(err, ErrSchema) || got != nil {
			t.Errorf("%v: %v, %v; want a schema error", body, got, err)
		}
	}
	c, _ := recordClient(t, wire{}, http.StatusNotFound)
	if got, err := c.CampaignPace(t.Context(), finishedCampaign); err == nil || got != nil {
		t.Errorf("a 404 must not look like no stored findings: %v, %v", got, err)
	}
}
