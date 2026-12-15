package factory

import (
	"context"
	"errors"
	"net/http"
	"net/url"
	"strconv"
	"time"
)

// The campaigns list reads /api/v1/factory/campaigns, as the Android list does,
// and decodes it with the same rules. A value the controller does not report
// stays absent; none is defaulted.

const campaignsPath = "/api/v1/factory/campaigns"

const CampaignPageSize = 25

// CampaignMeasure is one count with its coverage. A nil Value is unknown.
type CampaignMeasure struct {
	Value        *int
	Reason       string // Why the value is absent, as the controller states it.
	Coverage     string
	UnknownCount *int
	Reasons      []string
}

// CampaignSource says which snapshot the counts come from.
type CampaignSource struct {
	Kind string // "live" or "frozen"
	AsOf time.Time
}

// Campaign is one campaign of the list. TeamName is empty for a retired team.
// Status is "active", "finishing", "finished", or "unknown" for a future status.
type Campaign struct {
	ID, TeamID         int64
	TeamName, Selector string
	Status             string
	StartedAt          time.Time
	FinishedAt         time.Time // Zero when not reported.
	Merged, InScope    CampaignMeasure
	Source             *CampaignSource // Nil when no snapshot exists.
}

// CampaignPage is one page of one filter. Total counts both filters, as Android does.
type CampaignPage struct {
	Items      []Campaign
	NextCursor string
	Total      int
	Finished   int // Finished campaigns the controller counts, over all pages.
}

// CampaignQuery selects a page. Team zero lists every team.
type CampaignQuery struct {
	Finished bool
	Team     int64
	Cursor   string
}

// CampaignList reads one page of live or finished campaigns.
func (c *Client) CampaignList(ctx context.Context, q CampaignQuery) (CampaignPage, error) {
	status := "live"
	if q.Finished {
		status = "finished"
	}
	params := url.Values{"status": {status}, "limit": {strconv.Itoa(CampaignPageSize)}}
	if q.Team < 0 {
		return CampaignPage{}, ErrUnknownTeam
	}
	if q.Team > 0 {
		params.Set("team_id", strconv.FormatInt(q.Team, 10))
	}
	if q.Cursor != "" {
		params.Set("cursor", q.Cursor)
	}
	raw, err := c.get(ctx, campaignsPath, params)
	if err != nil {
		if q.Team > 0 && isNotFound(err) {
			return CampaignPage{}, ErrUnknownTeam
		}
		return CampaignPage{}, err
	}
	data, ok := decodeObject(raw)
	if !ok {
		return CampaignPage{}, schema("campaign list")
	}
	var page CampaignPage
	err = guard("campaign list", func() {
		if v, ok := asInt(data["schema_version"]); !ok || v != 1 {
			reject()
		}
		parseInstant(data["generated_at"], true)
		rows := asList(data["campaigns"])
		total := count(data["total"])
		counts := asObject(data["counts"])
		live, finished := count(counts["live"]), count(counts["finished"])
		// An empty team page must not hide a reported live campaign.
		if q.Team != 0 && !q.Finished && total != live {
			reject()
		}
		hasMore, ok := data["has_more"].(bool)
		cursor, hasCursor := optionalString(data["next_cursor"])
		if !ok || total < len(rows) || hasMore != hasCursor || (hasMore && (cursor == "" || len(rows) == 0)) {
			reject()
		}
		// The wire total counts only this filter; the list shows both.
		other := finished
		if q.Finished {
			other = live
		}
		page = CampaignPage{Items: make([]Campaign, 0, len(rows)), NextCursor: cursor, Total: total + other, Finished: finished}
		for _, v := range rows {
			page.Items = append(page.Items, decodeCampaignRow(asObject(v)))
		}
	})
	if err != nil {
		return CampaignPage{}, err
	}
	return page, nil
}

func decodeCampaignRow(row map[string]any) Campaign {
	c := Campaign{ID: positiveID(row["id"]), Selector: Plain(requiredString(row["selector"]))}
	if row["team"] != nil {
		team := asObject(row["team"])
		if team["id"] != nil {
			c.TeamID = positiveID(team["id"])
		}
		c.TeamName = Plain(requiredString(team["name"]))
	}
	c.Status = "unknown"
	switch s := requiredString(row["status"]); s {
	case "active", "finishing", "finished":
		c.Status = s
	}
	c.StartedAt = parseInstant(row["started_at"], true)
	c.FinishedAt = optionalInstant(row["finished_at"])
	c.Merged, c.InScope = decodeMeasure(row["merged"]), decodeMeasure(row["in_scope"])
	if row["source"] != nil {
		source := asObject(row["source"])
		kind := requiredString(source["kind"])
		if kind != "live" && kind != "frozen" {
			reject()
		}
		c.Source = &CampaignSource{Kind: kind, AsOf: parseInstant(source["as_of"], true)}
	}
	return c
}

func decodeMeasure(v any) CampaignMeasure {
	if v == nil {
		return CampaignMeasure{}
	}
	data := asObject(v)
	m := CampaignMeasure{Value: optionalCount(data["value"]), UnknownCount: optionalCount(data["unknown_count"])}
	m.Reason, _ = optionalString(data["reason"])
	m.Coverage, _ = optionalString(data["coverage"])
	if data["reasons"] != nil {
		for _, r := range asList(data["reasons"]) {
			m.Reasons = append(m.Reasons, Plain(requiredString(r)))
		}
	}
	m.Reason = Plain(m.Reason)
	return m
}

func isNotFound(err error) bool {
	var he *HTTPError
	return errors.As(err, &he) && he.Status == http.StatusNotFound
}
