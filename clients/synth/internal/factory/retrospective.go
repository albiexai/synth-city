package factory

import (
	"context"
	"encoding/json"
	"errors"
	"math"
	"strconv"
	"strings"
	"time"
)

// The retrospective of a finished campaign reads the two endpoints the Android
// retrospective reads, and decodes them with the same rules. Absence is stated
// only when the controller establishes it; anything else is unknown.

var ErrNotFinished = errors.New("Only finished campaigns have a retrospective.")

// CampaignHealth is the final snapshot of a finished campaign. Source is
// "frozen" or "unavailable". A nil Timed, Items or ValueUSD is not recorded or unknown.
type CampaignHealth struct {
	Source         string
	AsOf           time.Time
	Timed, Items   *int
	ItemTimeReason string
	ValueUSD       *float64
	CostCoverage   string // "full", "partial" or "unavailable"
}

type PaceFigure struct {
	Label, Value, Unit, Coverage string
	SampleCount                  *int
}

type PaceFinding struct {
	Title, Reading string
	Figures        []PaceFigure
}

// CampaignPace is the latest answered pace summary, with its own author and version.
type CampaignPace struct {
	AuthorRole, AuthorLabel            string
	SnapshotVersion, SnapshotVersionID int64
	CreatedAt                          time.Time
	Stale                              bool
	Findings                           []PaceFinding
}

// CampaignHealth reads the final snapshot. Another status never reaches the
// endpoint: the route can start a live snapshot build for an unfinished campaign.
func (c *Client) CampaignHealth(ctx context.Context, campaign Campaign) (CampaignHealth, error) {
	var h CampaignHealth
	if campaign.Status != "finished" {
		return h, ErrNotFinished
	}
	data, err := c.readCampaignObject(ctx, campaignsPath+"/"+strconv.FormatInt(campaign.ID, 10)+"/health")
	if err != nil {
		return h, err
	}
	err = guard("campaign health", func() {
		if v, ok := asInt(data["schema_version"]); !ok || v != 1 || positiveID(data["campaign_id"]) != campaign.ID {
			reject()
		}
		h.Source = requiredString(data["source"])
		if h.Source != "frozen" && h.Source != "unavailable" {
			reject()
		}
		_, hasAsOf := data["as_of"]
		_, hasItemTime := data["item_time"]
		if !hasAsOf || !hasItemTime {
			reject()
		}
		if data["item_time"] != nil {
			section := asObject(data["item_time"])
			items, timed := count(section["items"]), count(section["timed"])
			if timed > items {
				reject()
			}
			h.Items, h.Timed = &items, &timed
		}
		cost := asObject(data["cost"])
		h.CostCoverage = requiredString(cost["coverage"])
		_, hasValue := cost["value_usd"]
		if !hasValue || (h.CostCoverage != "full" && h.CostCoverage != "partial" && h.CostCoverage != "unavailable") {
			reject()
		}
		if cost["value_usd"] != nil {
			n, ok := cost["value_usd"].(json.Number)
			if !ok {
				reject()
			}
			f, err := n.Float64()
			if err != nil || math.IsInf(f, 0) || math.IsNaN(f) || f < 0 || h.CostCoverage == "unavailable" {
				reject()
			}
			h.ValueUSD = &f
		}
		if data["as_of"] != nil {
			h.AsOf = parseInstant(data["as_of"], true)
		}
		if h.Source == "unavailable" && (data["as_of"] != nil || data["item_time"] != nil || h.CostCoverage != "unavailable") {
			reject()
		}
		h.ItemTimeReason, _ = optionalString(data["item_time_reason"])
		h.ItemTimeReason = Plain(h.ItemTimeReason)
	})
	if err != nil {
		return CampaignHealth{}, err
	}
	return h, nil
}

// CampaignPace reads the stored pace summary. Only an explicit null means that
// no findings were stored; the result is then nil with no error.
func (c *Client) CampaignPace(ctx context.Context, campaign Campaign) (*CampaignPace, error) {
	if campaign.Status != "finished" {
		return nil, ErrNotFinished
	}
	data, err := c.readCampaignObject(ctx, "/api/v1/agent-teams/campaigns/"+strconv.FormatInt(campaign.ID, 10)+"/pace-summary")
	if err != nil {
		return nil, err
	}
	var pace *CampaignPace
	err = guard("pace summary", func() {
		raw, present := data["pace_summary"]
		if !present {
			reject()
		}
		if raw == nil {
			return
		}
		// The outer status and author describe the current request, not the
		// answered request that supplied these stored findings.
		s := asObject(raw)
		findings := asList(s["findings"])
		if len(findings) == 0 {
			reject()
		}
		stale, ok := s["stale"].(bool)
		if !ok {
			reject()
		}
		pace = &CampaignPace{
			AuthorRole: Plain(storedText(s["author_role"])), AuthorLabel: Plain(storedText(s["author_label"])),
			SnapshotVersion: positiveID(s["snapshot_version"]), SnapshotVersionID: positiveID(s["snapshot_version_id"]),
			CreatedAt: parseInstant(s["created_at"], false), Stale: stale,
		}
		for _, f := range findings {
			pace.Findings = append(pace.Findings, decodePaceFinding(asObject(f)))
		}
	})
	if err != nil {
		return nil, err
	}
	return pace, nil
}

func (c *Client) readCampaignObject(ctx context.Context, path string) (map[string]any, error) {
	raw, err := c.get(ctx, path, nil)
	if err != nil {
		return nil, err
	}
	data, ok := decodeObject(raw)
	if !ok {
		return nil, schema("campaign record")
	}
	return data, nil
}

func storedText(v any) string {
	s := requiredString(v)
	if strings.TrimSpace(s) == "" {
		reject()
	}
	return s
}

func decodePaceFinding(f map[string]any) PaceFinding {
	figures := asList(f["figures"])
	if len(figures) == 0 {
		reject()
	}
	out := PaceFinding{Title: Plain(storedText(f["title"])), Reading: Plain(storedText(f["reading"]))}
	for _, v := range figures {
		fig := asObject(v)
		path := storedText(fig["path"])
		label, _ := optionalString(fig["label"])
		if strings.TrimSpace(label) == "" {
			label = path
		}
		var value string
		if n, ok := fig["value"].(json.Number); ok {
			value = n.String()
		} else {
			value = storedText(fig["value"])
		}
		coverage, _ := optionalString(fig["coverage"])
		out.Figures = append(out.Figures, PaceFigure{Label: Plain(label), Value: Plain(value), Unit: Plain(requiredString(fig["unit"])),
			Coverage: Plain(coverage), SampleCount: optionalCount(fig["sample_count"])})
	}
	return out
}
