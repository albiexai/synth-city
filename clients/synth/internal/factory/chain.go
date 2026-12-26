package factory

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"slices"
	"strconv"
	"strings"
)

// Chain is the longest chain of issues that is left in one repository of a
// campaign: each one waits for the one before it.
type Chain struct {
	Scope      int64
	Repository string // "owner/name"
	Issues     []ChainIssue
	Incomplete bool // the chain can be longer than the listed issues
}

// ChainIssue is one issue of a chain. Title is empty when the answer has none.
type ChainIssue struct {
	Number   int64
	Title    string
	UnderWay bool
}

type chainRepository struct {
	Scope      int64 `json:"scope_id"`
	Repository string
}

type chainWire struct {
	Version  int `json:"schema_version"`
	Campaign struct {
		ID int64
	}
	Scope        *int64 `json:"scope_id"` // nil: the reader has to choose a repository
	Repositories []chainRepository
	Stations     []struct {
		Number int64 `json:"issue_number"`
		Title  string
		States []string
	}
	Longest *struct {
		Numbers    []int64 `json:"issue_numbers"`
		Incomplete bool
	}
	Note     *string // why the backlog reading is not complete
	Problems []struct{ Reason string }
}

// longer says that the chain can be longer than the listed issues. Besides the
// path itself, unread links and an incomplete backlog reading can hide a part.
func (w chainWire) longer() bool {
	more := w.Longest.Incomplete || w.Note != nil
	for _, problem := range w.Problems {
		more = more || problem.Reason == "links_unread" || problem.Reason == "blocker_unknown"
	}
	return more
}

// CampaignChains reads the longest chain of each repository of a campaign. A
// controller without the chain API answers 404, and then there is no chain.
func (c *Client) CampaignChains(ctx context.Context, campaign int64) ([]Chain, error) {
	first, err := c.readChain(ctx, campaign, 0)
	var status *HTTPError
	switch {
	case errors.As(err, &status) && status.Status == http.StatusNotFound:
		return nil, nil
	case err != nil:
		return nil, err
	case first.Scope != nil:
		chain, err := first.chain()
		if err != nil {
			return nil, err
		}
		return []Chain{chain}, nil
	}
	var chains []Chain
	for _, repository := range first.Repositories {
		answer, err := c.readChain(ctx, campaign, repository.Scope)
		if err != nil {
			return nil, err
		}
		chain, err := answer.chain()
		if err != nil {
			return nil, err
		}
		chains = append(chains, chain)
	}
	return chains, nil
}

// readChain reads one answer. scope is 0 when the controller may choose.
func (c *Client) readChain(ctx context.Context, campaign, scope int64) (chainWire, error) {
	params := url.Values{}
	if scope != 0 {
		params.Set("scope_id", strconv.FormatInt(scope, 10))
	}
	var answer chainWire
	raw, err := c.get(ctx, "/api/v1/factory/campaigns/"+strconv.FormatInt(campaign, 10)+"/chain", params)
	if err != nil {
		return answer, err
	}
	if json.Unmarshal(raw, &answer) != nil || answer.Version != 1 || answer.Campaign.ID != campaign ||
		answer.Longest == nil || scope != 0 && (answer.Scope == nil || *answer.Scope != scope) {
		return answer, fmt.Errorf("%w: invalid campaign chain", ErrSchema)
	}
	return answer, nil
}

// chain is the part of the longest path that is not delivered.
func (w chainWire) chain() (Chain, error) {
	at := slices.IndexFunc(w.Repositories, func(r chainRepository) bool { return r.Scope == *w.Scope })
	if at < 0 {
		return Chain{}, fmt.Errorf("%w: the chain names no repository", ErrSchema)
	}
	chain := Chain{Scope: *w.Scope, Repository: strings.TrimSpace(Plain(w.Repositories[at].Repository)), Incomplete: w.longer()}
	for _, number := range w.Longest.Numbers {
		issue, delivered := ChainIssue{Number: number}, false
		for _, station := range w.Stations {
			if station.Number == number {
				issue.Title = strings.TrimSpace(Plain(station.Title))
				issue.UnderWay = slices.Contains(station.States, "under_way")
				delivered = slices.Contains(station.States, "delivered")
			}
		}
		if !delivered {
			chain.Issues = append(chain.Issues, issue)
		}
	}
	return chain, nil
}
