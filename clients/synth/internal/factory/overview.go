package factory

import (
	"context"
	"errors"
	"net/http"
	"strconv"
	"sync"
	"time"
)

// The Overview follows the Android Overview (overview_controller.dart). It makes
// exactly three kinds of read: the overview, the live campaign list, and one
// team summary for each team the list names. It never reads campaign health.

const overviewPath = "/api/v1/factory/overview"

// ErrOverviewMissing says the controller has no Overview route (an older controller).
var ErrOverviewMissing = errors.New("Overview needs 4.5 or later")

// Overview is the controller's own count of the work, and when it observed it.
// The client never recounts. Counts holds every name in OverviewCounts.
type Overview struct {
	GeneratedAt time.Time
	Counts      map[string]int
}

// OverviewCounts lists the count names an Overview always holds.
var OverviewCounts = [...]string{"total", "attention", "review", "active", "queued", "waiting", "split", "finished", "unknown"}

// Overview reads GET /api/v1/factory/overview. A 404 is ErrOverviewMissing.
func (c *Client) Overview(ctx context.Context) (Overview, error) {
	raw, err := c.get(ctx, overviewPath, nil)
	if err != nil {
		if isNotFound(err) {
			return Overview{}, ErrOverviewMissing
		}
		return Overview{}, err
	}
	var o Overview
	err = guard("overview", func() {
		data, ok := decodeObject(raw)
		if !ok {
			reject()
		}
		if v, ok := asInt(data["schema_version"]); !ok || v != 1 {
			reject()
		}
		o.GeneratedAt = parseInstant(data["generated_at"], true)
		counts := asObject(data["counts"])
		o.Counts = make(map[string]int, len(OverviewCounts))
		for _, name := range OverviewCounts {
			// The v1 wire leaves out these two additive counts at zero.
			if _, present := counts[name]; !present && (name == "waiting" || name == "split") {
				o.Counts[name] = 0
				continue
			}
			o.Counts[name] = count(counts[name])
		}
	})
	return o, err
}

// Progress is a team's report for its active campaign. A nil count is unknown.
type Progress struct {
	Done, InScope, Closed *int
	BacklogStale          bool
}

// ActiveCampaign is one live campaign of the list. Progress is nil when the
// team's summary cannot be joined to this campaign or could not be read.
// ProgressFailed says the summary read failed: the caller may keep an earlier one.
type ActiveCampaign struct {
	ID, TeamID     int64 // TeamID is zero when the list does not name one team
	Team, Selector string
	Progress       *Progress
	ProgressFailed bool
}

// ActiveCampaigns is the live list. Incomplete says some campaigns may be missing or unnamed.
type ActiveCampaigns struct {
	Rows       []ActiveCampaign
	Incomplete bool
}

// ActiveCampaigns reads the live campaign list and, for each team it names,
// that team's summary. A refused read (sign-in, permission) is an error. So is
// a failed first page. A failure on a later page makes the result incomplete.
func (c *Client) ActiveCampaigns(ctx context.Context) (ActiveCampaigns, error) {
	var (
		rows         []Campaign
		ids          = map[int64]bool{}
		repeated     = map[int64]bool{}
		teamCounts   = map[int64]int{}
		readable     = map[int64]bool{}
		cursors      = map[string]bool{}
		cursor       string
		received     int
		expected     int
		incomplete   bool
		unidentified bool
	)
	for {
		page, err := c.CampaignList(ctx, CampaignQuery{Cursor: cursor})
		if err != nil {
			if cursor == "" || ctx.Err() != nil || refused(err) {
				return ActiveCampaigns{}, err
			}
			incomplete = true
			break
		}
		expected = max(expected, page.Total-page.Finished)
		received += len(page.Items)
		for _, row := range page.Items {
			if row.Status == "finished" {
				continue
			}
			if ids[row.ID] {
				repeated[row.ID] = true
			} else {
				ids[row.ID] = true
				rows = append(rows, row)
			}
			if row.TeamID != 0 {
				teamCounts[row.TeamID]++
			}
			if row.TeamID == 0 || row.Status == "unknown" {
				unidentified = true
			} else {
				readable[row.TeamID] = true
			}
		}
		cursor = page.NextCursor
		if cursor == "" {
			break
		}
		if cursors[cursor] {
			incomplete = true
			break
		}
		cursors[cursor] = true
	}
	if received < expected {
		incomplete = true
	}
	summaries, err := c.readSummaries(ctx, readable)
	if err != nil {
		return ActiveCampaigns{}, err
	}
	out := ActiveCampaigns{Incomplete: incomplete || unidentified}
	for _, row := range rows {
		item := ActiveCampaign{ID: row.ID, Selector: row.Selector}
		team, name := row.TeamID, row.TeamName
		if repeated[row.ID] { // two rows share the id: name neither team
			team, name = 0, ""
		}
		if item.Selector == "" || repeated[row.ID] {
			item.Selector = "Campaign #" + strconv.FormatInt(row.ID, 10)
		}
		item.TeamID = team
		item.Team = teamTitle(team, name)
		if !incomplete && row.Status != "unknown" && team != 0 && teamCounts[team] == 1 {
			if s, ok := summaries[team]; ok {
				item.Progress, item.ProgressFailed = s.progress, s.failed
			}
		}
		out.Rows = append(out.Rows, item)
	}
	return out, nil
}

func teamTitle(id int64, name string) string {
	switch {
	case id == 0 && name == "":
		return "Team unknown"
	case id == 0:
		return name
	case name == "":
		return "Team #" + strconv.FormatInt(id, 10)
	}
	return name + " · #" + strconv.FormatInt(id, 10)
}

type summaryRead struct {
	progress *Progress
	failed   bool
}

// readSummaries reads each team's summary once, at most four at a time. A team
// the controller no longer knows (404) has no entry; any other failure is "failed".
func (c *Client) readSummaries(ctx context.Context, teams map[int64]bool) (map[int64]summaryRead, error) {
	const maxParallel = 4
	var (
		mu      sync.Mutex
		wg      sync.WaitGroup
		out     = make(map[int64]summaryRead, len(teams))
		blocked error
		jobs    = make(chan int64)
	)
	for range min(len(teams), maxParallel) {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for id := range jobs {
				p, err := c.readSummaryProgress(ctx, id)
				mu.Lock()
				switch {
				case err == nil:
					out[id] = summaryRead{progress: p}
				case refused(err):
					blocked = err
				case !isNotFound(err):
					out[id] = summaryRead{failed: true}
				}
				mu.Unlock()
			}
		}()
	}
submit:
	for id := range teams {
		select {
		case <-ctx.Done():
			break submit
		case jobs <- id:
		}
	}
	close(jobs)
	wg.Wait()
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	return out, blocked
}

func (c *Client) readSummaryProgress(ctx context.Context, team int64) (*Progress, error) {
	raw, err := c.get(ctx, "/api/v1/agent-teams/presets/"+strconv.FormatInt(team, 10)+"/summary", nil)
	if err != nil {
		return nil, err
	}
	var p *Progress
	err = guard("team summary", func() {
		data, ok := decodeObject(raw)
		if !ok || positiveID(data["preset_id"]) != team {
			reject()
		}
		if data["campaign"] == nil {
			return
		}
		campaign := asObject(data["campaign"])
		if status, _ := campaign["campaign_status"].(string); status != "active" && status != "finishing" {
			return
		}
		stale, _ := campaign["backlog_stale"].(bool)
		p = &Progress{
			Done: optionalCount(campaign["done_count"]), InScope: optionalCount(campaign["in_scope_count"]),
			Closed: optionalCount(campaign["closed_without_delivery_count"]), BacklogStale: stale,
		}
	})
	return p, err
}

// refused says the controller refused the read: sign-in is needed or not allowed.
func refused(err error) bool {
	var he *HTTPError
	return errors.Is(err, ErrSignInNeeded) ||
		(errors.As(err, &he) && (he.Status == http.StatusUnauthorized || he.Status == http.StatusForbidden))
}
