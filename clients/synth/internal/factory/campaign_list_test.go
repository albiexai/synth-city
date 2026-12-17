package factory

import (
	"encoding/json"
	"errors"
	"net/http"
	"net/url"
	"testing"
	"time"
)

// The cases follow clients/mobile/test/campaign_list_test.dart.

func campaignRow(id int, status string) wire {
	return wire{
		"id": id, "team": wire{"id": 42, "name": "Fixture team"}, "selector": "label:mobile", "status": status,
		"started_at": "2026-03-08T02:30:00", "finished_at": nil,
		"merged":   wire{"value": 34, "reason": nil, "coverage": "partial", "unknown_count": 2, "reasons": []any{"unread_outcome"}},
		"in_scope": wire{"value": 63, "coverage": "full", "unknown_count": 0},
		"source":   wire{"kind": "live", "as_of": "2026-03-09T12:15:00.001"},
	}
}

func campaignPage(rows []wire, live, finished int, next string) wire {
	items := make([]any, len(rows))
	for i, r := range rows {
		items[i] = r
	}
	p := wire{"schema_version": 1, "generated_at": "2026-03-10T00:00:00", "campaigns": items, "total": live,
		"counts": wire{"live": live, "finished": finished}, "has_more": next != "", "next_cursor": nil}
	if next != "" {
		p["next_cursor"] = next
	}
	return p
}

func listClient(t *testing.T, page wire, seen *url.Values) *Client {
	t.Helper()
	body, err := json.Marshal(page)
	if err != nil {
		t.Fatal(err)
	}
	return serve(t, func(w http.ResponseWriter, r *http.Request) {
		if seen != nil {
			*seen = r.URL.Query()
		}
		if r.URL.Path != campaignsPath {
			http.NotFound(w, r)
			return
		}
		w.Write(body)
	})
}

func readOne(t *testing.T, row wire) Campaign {
	t.Helper()
	page, err := listClient(t, campaignPage([]wire{row}, 1, 0, ""), nil).CampaignList(t.Context(), CampaignQuery{})
	if err != nil || len(page.Items) != 1 {
		t.Fatalf("read: %+v, %v", page, err)
	}
	return page.Items[0]
}

func TestCampaignListDecodesAndNeverDefaultsMissingFacts(t *testing.T) {
	t.Run("live values, coverage and naive UTC times", func(t *testing.T) {
		c := readOne(t, campaignRow(17, "finishing"))
		if c.ID != 17 || c.TeamID != 42 || c.TeamName != "Fixture team" || c.Selector != "label:mobile" || c.Status != "finishing" || !c.FinishedAt.IsZero() {
			t.Errorf("%+v", c)
		}
		if !c.StartedAt.Equal(time.Date(2026, 3, 8, 2, 30, 0, 0, time.UTC)) || c.Source == nil || c.Source.Kind != "live" ||
			!c.Source.AsOf.Equal(time.Date(2026, 3, 9, 12, 15, 0, 1000000, time.UTC)) {
			t.Errorf("times %+v %+v", c.StartedAt, c.Source)
		}
		if m := c.Merged; *m.Value != 34 || m.Coverage != "partial" || *m.UnknownCount != 2 || len(m.Reasons) != 1 || m.Reasons[0] != "unread_outcome" {
			t.Errorf("merged %+v", m)
		}
		if *c.InScope.Value != 63 || *c.InScope.UnknownCount != 0 {
			t.Errorf("in scope %+v", c.InScope)
		}
	})
	t.Run("the frozen as_of is not the storage or finish time", func(t *testing.T) {
		row := campaignRow(3, "finished")
		row["finished_at"] = "2026-03-10T13:00:00"
		row["source"] = wire{"kind": "frozen", "as_of": "2026-03-10T06:00:00-03:00", "frozen_at": "2026-03-10T14:00:00"}
		c := readOne(t, row)
		if c.Status != "finished" || c.Source.Kind != "frozen" || !c.Source.AsOf.Equal(time.Date(2026, 3, 10, 9, 0, 0, 0, time.UTC)) ||
			!c.FinishedAt.Equal(time.Date(2026, 3, 10, 13, 0, 0, 0, time.UTC)) {
			t.Errorf("%+v %+v", c, c.Source)
		}
	})
	for _, reason := range []string{"not_read_yet", "no_snapshot", "before_recording", "future_controller_reason"} {
		t.Run("an absent count source keeps "+reason+" and has no as_of", func(t *testing.T) {
			row := campaignRow(9, "active")
			row["source"] = nil
			row["merged"] = wire{"value": nil, "reason": reason, "unknown_count": 7}
			row["in_scope"] = wire{"value": nil, "reason": "scope_unavailable", "unknown_count": 11}
			c := readOne(t, row)
			if c.Source != nil || c.Merged.Value != nil || c.Merged.Reason != reason || *c.Merged.UnknownCount != 7 ||
				c.InScope.Value != nil || c.InScope.Reason != "scope_unavailable" || *c.InScope.UnknownCount != 11 {
				t.Errorf("%+v", c)
			}
		})
	}
	t.Run("a retired team, a future status and absent measures stay unknown", func(t *testing.T) {
		row := campaignRow(6, "future_status")
		row["team"], row["merged"], row["in_scope"], row["source"] = nil, nil, nil, nil
		c := readOne(t, row)
		if c.TeamName != "" || c.Status != "unknown" || c.Merged.Value != nil || c.InScope.Value != nil || c.InScope.UnknownCount != nil {
			t.Errorf("%+v", c)
		}
	})
}

func TestCampaignListRejectsInconsistentPagesAndAsksForTheRightPage(t *testing.T) {
	rows := []wire{campaignRow(1, "active")}
	bad := map[string]wire{
		"more without a cursor": {"has_more": true},
		"cursor without more":   {"has_more": false, "next_cursor": "c"},
		"empty cursor":          {"has_more": true, "next_cursor": ""},
		"total below the rows":  {"total": 0},
		"unknown schema":        {"schema_version": 2},
	}
	for name, change := range bad {
		page := campaignPage(rows, 1, 0, "")
		for k, v := range change {
			page[k] = v
		}
		if _, err := listClient(t, page, nil).CampaignList(t.Context(), CampaignQuery{}); !errors.Is(err, ErrSchema) {
			t.Errorf("%s: err %v, want a schema error", name, err)
		}
	}
	cached := campaignRow(1, "active")
	cached["source"] = wire{"kind": "cached", "as_of": "2026-03-09T12:15:00"}
	if _, err := listClient(t, campaignPage([]wire{cached}, 1, 0, ""), nil).CampaignList(t.Context(), CampaignQuery{}); !errors.Is(err, ErrSchema) {
		t.Errorf("unknown source kind: %v", err)
	}
	empty := campaignPage(nil, 0, 0, "")
	empty["has_more"], empty["next_cursor"] = true, "c"
	if _, err := listClient(t, empty, nil).CampaignList(t.Context(), CampaignQuery{}); !errors.Is(err, ErrSchema) {
		t.Errorf("more but no rows: %v", err)
	}

	var seen url.Values
	incomplete := campaignPage(nil, 1, 0, "")
	incomplete["total"] = 0
	if _, err := listClient(t, incomplete, nil).CampaignList(t.Context(), CampaignQuery{Team: 42}); !errors.Is(err, ErrSchema) {
		t.Errorf("missing live campaign: %v", err)
	}
	// The wire total (2) counts the finished filter; the list adds the 2 live campaigns.
	c := listClient(t, campaignPage(rows, 2, 3, "next"), &seen)
	page, err := c.CampaignList(t.Context(), CampaignQuery{Finished: true, Team: 7, Cursor: "a&b=c d"})
	if err != nil || page.NextCursor != "next" || page.Total != 2+2 || page.Finished != 3 {
		t.Fatalf("page %+v, %v", page, err)
	}
	if seen.Get("status") != "finished" || seen.Get("team_id") != "7" || seen.Get("cursor") != "a&b=c d" || seen.Get("limit") != "25" {
		t.Errorf("query %v", seen)
	}
	if _, err := teamClient(t, nil).CampaignList(t.Context(), CampaignQuery{Team: 7}); !errors.Is(err, ErrUnknownTeam) {
		t.Errorf("unknown team: %v", err)
	}
}
