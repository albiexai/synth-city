package factory

import (
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"net/url"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"

	"synth.local/client/internal/githubissue"
)

// CampaignProgress is one team's visible campaign. ToDo is the queued and the not
// started issues. BacklogKnown is false when the backlog or the total is unknown.
// InScope, Closed and Elsewhere are zero when the answer has no such count. When Err is set,
// the team's progress is unavailable.
type CampaignProgress struct {
	Team                            Team
	Name, Status                    string
	ParentIssue                     string // owner/repo#number, when configured
	Selector                        string // "milestone:v2"; empty without a campaign record
	Done, UnderWay, ToDo, Attention int
	Queued, InScope, Closed         int // Closed counts the issues closed without delivery
	Elsewhere                       int // issues that another factory has, beside InScope
	BacklogKnown, BacklogStale      bool
	StartedAt, AsOf                 time.Time // UTC; from the same live campaign list snapshot
	ID                              int64     // zero when the answer names no open campaign
	Next                            []QueuedIssue
	Delivered                       []Delivery  // newest first; nil when the answer has none
	PerHour                         []int       // deliveries of each full hour, the oldest first; nil without counts
	PerHourAtLeast                  bool        // some merge times are unknown
	NotStarted                      []AreaCount // largest first
	NeedsYou                        int         // the rows of Needs you in the same summary
	NeedsUnknown                    bool        // that summary cannot say all that needs you
	Err                             error

	// SinceStart counts the done issues delivered at or after the campaign start.
	// It means nothing when SinceStartKnown is false.
	SinceStart      int
	SinceStartKnown bool
}

// Delivery is one delivered issue. At is zero when the answer has no merge
// time, and Number when it has no issue number.
type Delivery struct {
	Title  string
	At     time.Time
	Number int64
}

// AreaCount is the number of issues of one area that are not started.
type AreaCount struct {
	Area  string
	Count int
}

// QueuedIssue is an issue that waits for dispatch. Position counts within its
// repository. A nil list in CampaignProgress means the answer has none.
type QueuedIssue struct {
	Position   int64  `json:"dispatch_position"`
	Number     int64  `json:"issue_number"`
	Title      string `json:"title"`
	Repository string `json:"repository"` // "owner/name", empty when the answer has none
}

// Campaigns reads one selected team or, for teamID zero, every team in roster
// order. A failed summary remains a row; only roster or cancellation failures
// prevent returning the other teams' observations.
func (c *Client) Campaigns(ctx context.Context, teamID int64) ([]CampaignProgress, error) {
	rows, err := readByTeam(ctx, c, teamID, c.readCampaign)
	return slices.DeleteFunc(rows, func(r CampaignProgress) bool { return r.Status == "" && r.Err == nil }), err
}

// Keep team reads bounded and results in roster order, including per-team failures.
func readByTeam[T any](ctx context.Context, c *Client, teamID int64, read func(context.Context, Team) T) ([]T, error) {
	if teamID < 0 {
		return nil, errors.New("team ID must be positive")
	}
	if teamID != 0 {
		// The summary identifies the team by ID, but does not include its name.
		row := read(ctx, Team{ID: teamID, Name: fmt.Sprintf("Team #%d", teamID)})
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		return []T{row}, nil
	}
	teams, err := c.Teams(ctx)
	if err != nil {
		return nil, err
	}
	rows := make([]T, len(teams))
	const maxParallel = 4
	jobs := make(chan int)
	var wg sync.WaitGroup
	for range min(len(teams), maxParallel) {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for i := range jobs {
				rows[i] = read(ctx, teams[i])
			}
		}()
	}
submit:
	for i := range teams {
		select {
		case <-ctx.Done():
			break submit
		case jobs <- i:
		}
	}
	close(jobs)
	wg.Wait()
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	return rows, nil
}

func (c *Client) readCampaign(ctx context.Context, team Team) CampaignProgress {
	raw, err := c.get(ctx, "/api/v1/agent-teams/presets/"+strconv.FormatInt(team.ID, 10)+"/summary", nil)
	if err != nil {
		return CampaignProgress{Team: team, Err: err}
	}
	row := decodeCampaign(raw, team)
	inbox := decodeInbox(raw, team)
	row.NeedsYou, row.NeedsUnknown = len(inbox.Rows), inbox.err != nil || len(inbox.Warnings) > 0
	if row.Status == "active" || row.Status == "finishing" {
		c.readCampaignClock(ctx, &row)
	}
	return row
}

// Only recorded campaigns have a start. Failure to resolve timing must not
// discard independently observed counts, or borrow a previous campaign's date.
func (c *Client) readCampaignClock(ctx context.Context, row *CampaignProgress) {
	raw, err := c.get(ctx, "/api/v1/factory/campaigns", url.Values{
		"status": {"live"}, "team_id": {strconv.FormatInt(row.Team.ID, 10)}, "limit": {"1"},
	})
	if err != nil {
		return
	}
	var result struct {
		Version   int    `json:"schema_version"`
		AsOf      string `json:"generated_at"`
		Total     int
		Campaigns []struct {
			Team   Team
			Status string
			Start  string `json:"started_at"`
		}
	}
	if json.Unmarshal(raw, &result) != nil || result.Version != 1 || result.Total != 1 || len(result.Campaigns) != 1 {
		return
	}
	rec := result.Campaigns[0]
	if rec.Team.ID == row.Team.ID && rec.Status == row.Status {
		row.StartedAt, row.AsOf = controllerUTC(rec.Start), controllerUTC(result.AsOf)
	}
}

func controllerUTC(s string) time.Time {
	t, err := time.Parse(time.RFC3339Nano, s)
	if err != nil {
		// The controller also emits ISO datetimes normalized to UTC without a suffix.
		t, _ = time.Parse("2006-01-02T15:04:05", s)
	}
	return t.UTC()
}

func campaignParentRef(raw string) string {
	path, ok := strings.CutPrefix(raw, "https://github.com/")
	if !ok {
		return ""
	}
	parts := strings.SplitN(strings.TrimSuffix(path, "/"), "/", 4)
	if len(parts) != 4 || parts[2] != "issues" {
		return ""
	}
	number, err := strconv.ParseInt(parts[3], 10, 64)
	if err != nil || !githubissue.ValidRef(parts[0], parts[1], number) {
		return ""
	}
	return fmt.Sprintf("%s/%s#%d", parts[0], parts[1], number)
}

func decodeCampaign(raw json.RawMessage, team Team) CampaignProgress {
	var summary struct {
		PresetID       int64 `json:"preset_id"`
		Description    string
		ParentIssueURL string `json:"parent_issue_url"`
		Campaign       *struct {
			ID       int64   `json:"campaign_id"`
			Status   *string `json:"campaign_status"`
			Selector string
			Closed   *int `json:"closed_without_delivery_count"`
			Counts   *struct {
				Elsewhere *int `json:"with_another_factory"`
			} `json:"counts"`
			Done          *int           `json:"done_count"`
			UnderWay      *int           `json:"under_way_count"`
			Attention     *int           `json:"attention_count"`
			Queued        *int           `json:"queued_count"`
			NotStarted    *int           `json:"not_started_count"`
			DispatchOrder []QueuedIssue  `json:"dispatch_order"`
			BacklogState  string         `json:"backlog_state"`
			BacklogStale  bool           `json:"backlog_stale"`
			LatestDone    []deliveryWire `json:"latest_done"`
			Recent        []deliveryWire `json:"delivered_recent"`
			Groups        []AreaCount    `json:"not_started_groups"`

			PerHour *struct {
				Counts     []int
				Incomplete bool
			} `json:"delivered_per_hour"`

			SinceStart *struct {
				Count      *int
				Incomplete *bool
			} `json:"delivered_since_start"`

			InScope json.RawMessage `json:"in_scope_count"`
		}
	}
	invalid := func(why string) CampaignProgress {
		return CampaignProgress{Team: team, Err: fmt.Errorf("%w: %s", ErrSchema, why)}
	}
	if json.Unmarshal(raw, &summary) != nil || summary.PresetID != team.ID || summary.Campaign == nil {
		return invalid("invalid team campaign summary")
	}
	c := summary.Campaign
	status := "observed"
	if c.Status != nil {
		switch *c.Status {
		case "finished":
			return CampaignProgress{}
		case "active", "finishing":
			status = *c.Status
		default:
			return invalid("invalid campaign status")
		}
	}
	for _, n := range [...]*int{c.Done, c.UnderWay, c.Attention, c.Queued} {
		if n == nil || *n < 0 {
			return invalid("invalid campaign count")
		}
	}
	if c.NotStarted != nil && *c.NotStarted < 0 {
		return invalid("invalid not-started count")
	}
	todo := *c.Queued
	switch c.BacklogState {
	case "available":
		if c.NotStarted == nil || *c.NotStarted > math.MaxInt-todo {
			return invalid("invalid available backlog count")
		}
		todo += *c.NotStarted
	case "backlog unavailable": // Only the queue is known.
	default:
		return invalid("invalid backlog state")
	}
	if status == "observed" && *c.UnderWay == 0 && *c.Attention == 0 && *c.Queued == 0 && len(c.DispatchOrder) == 0 {
		return CampaignProgress{}
	}
	// A null total says the controller cannot count it (#2718). An older answer has no total.
	var inScope *int
	if len(c.InScope) > 0 && json.Unmarshal(c.InScope, &inScope) != nil {
		return invalid("invalid in-scope count")
	}
	uncertain := len(c.InScope) > 0 && inScope == nil
	optional := func(n *int) int {
		if n == nil {
			return 0
		}
		return max(0, *n)
	}
	for i := range c.DispatchOrder {
		c.DispatchOrder[i].Title = strings.TrimSpace(Plain(c.DispatchOrder[i].Title))
		c.DispatchOrder[i].Repository = strings.TrimSpace(Plain(c.DispatchOrder[i].Repository))
	}
	// A 4.6 controller has only latest_done: at most three rows, without numbers.
	rows := c.Recent
	if rows == nil {
		rows = c.LatestDone[:min(3, len(c.LatestDone))]
	}
	var delivered []Delivery
	if rows != nil {
		delivered = []Delivery{}
	}
	for _, d := range rows {
		delivered = append(delivered, Delivery{strings.TrimSpace(Plain(d.Title)), controllerUTC(d.MergedAt), d.Number})
	}
	var areas []AreaCount
	for _, g := range c.Groups {
		if g.Count > 0 {
			areas = append(areas, AreaCount{strings.TrimSpace(Plain(g.Area)), g.Count})
		}
	}
	slices.SortStableFunc(areas, func(a, b AreaCount) int { return cmp.Compare(b.Count, a.Count) })
	// The count is usable only when it is complete and fits inside the done issues.
	var since int
	sinceKnown := false
	if d := c.SinceStart; d != nil && d.Count != nil && d.Incomplete != nil &&
		!*d.Incomplete && *d.Count >= 0 && *d.Count <= *c.Done {
		since, sinceKnown = *d.Count, true
	}
	// The hours hold at most the done issues. Other counts give no chart.
	var perHour []int
	atLeast := false
	if h := c.PerHour; h != nil && len(h.Counts) > 0 && len(h.Counts) <= 12 {
		left := *c.Done
		for _, n := range h.Counts {
			if n < 0 || n > left {
				left = -1
				break
			}
			left -= n
		}
		if left >= 0 {
			perHour, atLeast = h.Counts, h.Incomplete
		}
	}
	var elsewhere *int
	if c.Counts != nil {
		elsewhere = c.Counts.Elsewhere
	}
	name := strings.TrimSpace(Plain(summary.Description))
	if name == "" {
		name = team.Name
	}
	return CampaignProgress{
		Team: team, Name: name, Status: status,
		ParentIssue: campaignParentRef(summary.ParentIssueURL),
		Selector:    strings.TrimSpace(Plain(c.Selector)),
		Done:        *c.Done, UnderWay: *c.UnderWay, Attention: *c.Attention, ToDo: todo,
		Queued: *c.Queued, InScope: optional(inScope), Closed: optional(c.Closed), Elsewhere: optional(elsewhere),
		BacklogKnown: c.BacklogState == "available" && !uncertain, BacklogStale: c.BacklogStale,
		ID: max(0, c.ID), Next: c.DispatchOrder, Delivered: delivered, NotStarted: areas,

		SinceStart: since, SinceStartKnown: sinceKnown,
		PerHour: perHour, PerHourAtLeast: atLeast,
	}
}

type deliveryWire struct {
	Number   int64 `json:"issue_number"`
	Title    string
	MergedAt string `json:"merged_at"`
}
