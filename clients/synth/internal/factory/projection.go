package factory

import (
	"encoding/json"
	"fmt"
	"net/url"
	"slices"
	"strconv"

	"synth.local/client/internal/githubissue"
)

var categories = [...]string{"attention", "review", "active", "queued", "waiting", "split", "deferred", "finished", "unknown"}

// BoardCategories lists row categories in the controller's status sort order. Treat as read-only.
func BoardCategories() []string { return categories[:] }

func ValidCategoryFilter(s string) bool {
	return s == "all" || s == "open" || slices.Contains(BoardCategories(), s)
}

// Decode the fields the client consumes; additive fields remain in Raw for
// machine output. Pointers distinguish required strings from missing/null.
type projection struct {
	Item struct {
		ID          int64
		IssueNumber int64   `json:"issue_number"`
		Priority    int     `json:"dispatch_priority"`
		PR          int64   `json:"pr_number"`
		Title       *string `json:"issue_title"`
		Status      *string `json:"dispatch_status"`
	}
	Category string
	Team     struct {
		ID   int64
		Name *string
	}
	Repository struct {
		Name   *string `json:"display_name"`
		GitHub struct{ Owner, Name string }
	}
	Owner *struct {
		SlotID int64 `json:"slot_id"`
		Name   *string
	}
	Waiting *struct {
		Actor, Summary *string
		Reason         string `json:"reason_code"`
	}
	Session struct{ State *string }
}

// GitHubRef returns the repository-scoped issue reference, not the Factory ID.
func (w Work) GitHubRef() string {
	if w.IssueNumber <= 0 {
		return ""
	}
	return fmt.Sprintf("%s/%s#%d", w.GitHubOwner, w.GitHubRepo, w.IssueNumber)
}

func (p projection) work() (Work, error) {
	if p.Item.ID <= 0 || p.Item.Title == nil || p.Item.Status == nil || p.Category == "" || p.Team.Name == nil || p.Repository.Name == nil || p.Session.State == nil {
		return Work{}, fmt.Errorf("%w: invalid work projection", ErrSchema)
	}
	w := Work{ID: p.Item.ID, Title: Plain(*p.Item.Title), Category: p.Category, Team: Plain(*p.Team.Name), TeamID: p.Team.ID, Repository: Plain(*p.Repository.Name), Status: Plain(*p.Item.Status), Session: Plain(*p.Session.State)}
	// A category added by a newer controller must not fail the page. It shows as unknown; the raw value stays.
	if !slices.Contains(BoardCategories(), p.Category) {
		w.Category, w.RawCategory = "unknown", Plain(p.Category)
	}
	if p.Item.Priority > 0 && p.Item.Priority <= 9999 {
		w.Priority = p.Item.Priority
	}
	if ref := p.Repository.GitHub; githubissue.ValidRef(ref.Owner, ref.Name, p.Item.IssueNumber) {
		w.GitHubOwner, w.GitHubRepo, w.IssueNumber = ref.Owner, ref.Name, p.Item.IssueNumber
		if p.Item.PR > 0 {
			w.PR = p.Item.PR
		}
	}
	if p.Owner != nil {
		if p.Owner.Name == nil {
			return Work{}, fmt.Errorf("%w: invalid owner", ErrSchema)
		}
		w.Owner = Plain(*p.Owner.Name)
		w.OwnerSlotID = p.Owner.SlotID
	}
	if p.Waiting != nil {
		if p.Waiting.Actor == nil || p.Waiting.Summary == nil {
			return Work{}, fmt.Errorf("%w: invalid waiting observation", ErrSchema)
		}
		w.Actor = Plain(*p.Waiting.Actor)
		w.Waiting = Plain(*p.Waiting.Summary)
		w.Reason = Plain(p.Waiting.Reason)
	}
	return w, nil
}

type envelope struct {
	Version int `json:"schema_version"`
}

func (e envelope) validate() error {
	if e.Version != 1 {
		return fmt.Errorf("%w: expected schema_version 1", ErrSchema)
	}
	return nil
}

func decodePage(raw json.RawMessage, params url.Values) (Page, error) {
	var r struct {
		envelope
		Filters struct {
			Sort     string
			Team     int64 `json:"team_id"`
			Campaign int64 `json:"campaign_id"`
		}
		Campaign struct {
			ID       int64
			Selector string
		}
		Total      *int
		Counts     map[string]*int
		HasMore    *bool   `json:"has_more"`
		NextCursor *string `json:"next_cursor"`
		Items      []projection
	}
	if json.Unmarshal(raw, &r) != nil {
		return Page{}, fmt.Errorf("%w: invalid list JSON", ErrSchema)
	}
	if err := r.validate(); err != nil {
		return Page{}, err
	}
	if sort := params.Get("sort"); sort != "" && r.Filters.Sort != sort {
		return Page{}, ErrSortUnsupported
	}
	if r.Total == nil || *r.Total < len(r.Items) || r.Items == nil || r.HasMore == nil || *r.HasMore != (r.NextCursor != nil && *r.NextCursor != "") {
		return Page{}, fmt.Errorf("%w: invalid list envelope", ErrSchema)
	}
	page := Page{Raw: raw, Total: *r.Total, Items: make([]Work, len(r.Items)), Counts: make(map[string]int, len(r.Counts))}
	if id := params.Get("campaign_id"); id != "" {
		// Older controllers can silently ignore a filter.
		team := params.Get("team_id")
		page.CampaignSelector = Plain(r.Campaign.Selector)
		if id != strconv.FormatInt(r.Campaign.ID, 10) || r.Filters.Campaign != r.Campaign.ID ||
			(team != "" && team != strconv.FormatInt(r.Filters.Team, 10)) || page.CampaignSelector == "" {
			return Page{}, fmt.Errorf("%w: unconfirmed campaign filter", ErrSchema)
		}
	}
	for key, n := range r.Counts {
		if n == nil || *n < 0 {
			return Page{}, fmt.Errorf("%w: invalid count", ErrSchema)
		}
		page.Counts[key] = *n
	}
	if _, ok := page.Counts["total"]; !ok {
		return Page{}, fmt.Errorf("%w: missing total count", ErrSchema)
	}
	for _, key := range categories {
		// The v1 wire omits zero counts for the disposition categories.
		if _, ok := page.Counts[key]; !ok && key != "split" && key != "waiting" && key != "deferred" {
			return Page{}, fmt.Errorf("%w: missing category count", ErrSchema)
		}
	}
	if r.NextCursor != nil {
		page.NextCursor = *r.NextCursor
	}
	seen := make(map[int64]struct{}, len(r.Items))
	for i, entry := range r.Items {
		w, err := entry.work()
		if err != nil {
			return Page{}, err
		}
		if page.CampaignSelector != "" && r.Filters.Team != 0 && w.TeamID != r.Filters.Team {
			return Page{}, fmt.Errorf("%w: work outside selected team", ErrSchema)
		}
		if _, ok := seen[w.ID]; ok {
			return Page{}, fmt.Errorf("%w: duplicate work ID", ErrSchema)
		}
		seen[w.ID] = struct{}{}
		page.Items[i] = w
	}
	return page, nil
}

func decodeDetail(raw json.RawMessage, id int64) (Detail, error) {
	var r struct {
		envelope
		Item projection `json:"work_item"`
	}
	if json.Unmarshal(raw, &r) != nil {
		return Detail{}, fmt.Errorf("%w: invalid detail JSON", ErrSchema)
	}
	if err := r.validate(); err != nil {
		return Detail{}, err
	}
	w, err := r.Item.work()
	if err != nil {
		return Detail{}, err
	}
	if w.ID != id {
		return Detail{}, fmt.Errorf("%w: unexpected work ID", ErrSchema)
	}
	return Detail{Raw: raw, Work: w}, nil
}
