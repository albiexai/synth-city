package factory

import (
	"errors"
	"fmt"
	"io"
	"net/http"
	"reflect"
	"slices"
	"testing"
)

// chainAnswer is the chain of campaign 7. scope is "null" when the reader has to choose.
func chainAnswer(scope, repositories, stations, longest string) string {
	return fmt.Sprintf(`{"schema_version":1,"generated_at":"2026-12-26T06:00:00Z","campaign":{"id":7},"scope_id":%s,"repositories":[%s],"stations":[%s],"longest":%s}`,
		scope, repositories, stations, longest)
}

const appRepository = `{"scope_id":3,"repository":"octo/app"}`

// The chain that is left has no delivered issue, also not one in its middle.
func TestCampaignChainListsTheIssuesThatAreLeft(t *testing.T) {
	c := serve(t, func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/v1/factory/campaigns/7/chain" || r.URL.RawQuery != "" {
			t.Errorf("unexpected read %s", r.URL)
		}
		io.WriteString(w, chainAnswer("3", appRepository,
			`{"issue_number":11,"title":"Bu\u001b[2Jilt now","states":["under_way","blocked"]},`+
				`{"issue_number":12,"title":"Done before","states":["delivered"]},{"issue_number":13,"title":"Waits","states":["blocked"]}`,
			`{"issue_numbers":[11,12,13,14],"length":3,"incomplete":true}`))
	})
	want := []Chain{{Scope: 3, Repository: "octo/app", Incomplete: true,
		Issues: []ChainIssue{{Number: 11, Title: "Built now", UnderWay: true}, {Number: 13, Title: "Waits"}, {Number: 14}}}}
	got, err := c.CampaignChains(t.Context(), 7)
	if err != nil || !reflect.DeepEqual(got, want) {
		t.Fatalf("chains %#v, %v", got, err)
	}
}

// Unread links and an incomplete backlog reading can hide a longer chain. A
// cancelled blocker and a cycle add nothing: longest.incomplete speaks for them.
func TestCampaignChainCanBeLongerThanTheUnknownsShow(t *testing.T) {
	for name, tc := range map[string]struct {
		fields     string
		incomplete bool
	}{
		"all known":         {`"note":null,"problems":[]`, false},
		"links not read":    {`"problems":[{"reason":"cycle"},{"reason":"links_unread"}]`, true},
		"unknown blocker":   {`"problems":[{"reason":"blocker_unknown"}]`, true},
		"note":              {`"note":"partial","problems":[]`, true},
		"cancelled blocker": {`"problems":[{"reason":"blocker_cancelled"},{"reason":"cycle"}]`, false},
	} {
		body := chainAnswer("3", appRepository, "", `{"issue_numbers":[1,2],"length":2,"incomplete":false}`)
		c := serve(t, func(w http.ResponseWriter, _ *http.Request) { io.WriteString(w, "{"+tc.fields+","+body[1:]) })
		got, err := c.CampaignChains(t.Context(), 7)
		if err != nil || len(got) != 1 || got[0].Incomplete != tc.incomplete {
			t.Errorf("%s: %#v, %v", name, got, err)
		}
	}
}

// With several repositories the controller asks which one. Each is read.
func TestCampaignChainReadsEachRepository(t *testing.T) {
	const both = appRepository + `,{"scope_id":4,"repository":"octo/docs"}`
	var asked []string
	failDocs := false
	c := serve(t, func(w http.ResponseWriter, r *http.Request) {
		scope := r.URL.Query().Get("scope_id")
		asked = append(asked, scope)
		switch {
		case scope == "":
			io.WriteString(w, chainAnswer("null", both, "", `{"issue_numbers":[],"length":0,"incomplete":false}`))
		case scope == "4" && failDocs:
			http.Error(w, "offline", 503)
		default:
			io.WriteString(w, chainAnswer(scope, both, "", `{"issue_numbers":[`+scope+`],"length":1,"incomplete":false}`))
		}
	})
	got, err := c.CampaignChains(t.Context(), 7)
	want := []Chain{{Scope: 3, Repository: "octo/app", Issues: []ChainIssue{{Number: 3}}},
		{Scope: 4, Repository: "octo/docs", Issues: []ChainIssue{{Number: 4}}}}
	if err != nil || !reflect.DeepEqual(got, want) || !slices.Equal(asked, []string{"", "3", "4"}) {
		t.Fatalf("chains %#v after %q, %v", got, asked, err)
	}
	failDocs = true
	if got, err := c.CampaignChains(t.Context(), 7); err == nil || got != nil {
		t.Errorf("a half reading: %#v, %v", got, err)
	}
}

// The chain of one repository is never taken for that of another.
func TestCampaignChainRefusesTheScopeItDidNotAskFor(t *testing.T) {
	c := serve(t, func(w http.ResponseWriter, r *http.Request) {
		scope := "null"
		if r.URL.Query().Has("scope_id") {
			scope = "3"
		}
		io.WriteString(w, chainAnswer(scope, appRepository+`,{"scope_id":4,"repository":"octo/docs"}`, "",
			`{"issue_numbers":[],"length":0,"incomplete":false}`))
	})
	if got, err := c.CampaignChains(t.Context(), 7); !errors.Is(err, ErrSchema) {
		t.Errorf("%#v, %v", got, err)
	}
}

func TestCampaignChainWithoutTheAPIOrARepositoryIsNoChain(t *testing.T) {
	for name, answer := range map[string]func(http.ResponseWriter, *http.Request){
		"4.6 controller": http.NotFound,
		"no repository": func(w http.ResponseWriter, _ *http.Request) {
			io.WriteString(w, chainAnswer("null", "", "", `{"issue_numbers":[],"length":0,"incomplete":false}`))
		},
	} {
		if got, err := serve(t, answer).CampaignChains(t.Context(), 7); err != nil || got != nil {
			t.Errorf("%s: %#v, %v", name, got, err)
		}
	}
}

func TestCampaignChainRefusesAnotherAnswer(t *testing.T) {
	none := `{"issue_numbers":[],"length":0,"incomplete":false}`
	good := chainAnswer("3", appRepository, "", none)
	for name, body := range map[string]string{
		"other campaign":     `{"schema_version":1,"campaign":{"id":8},"scope_id":3,"repositories":[` + appRepository + `],"longest":` + none + `}`,
		"other version":      `{"schema_version":2` + good[len(`{"schema_version":1`):],
		"unlisted scope":     chainAnswer("5", appRepository, "", none),
		"no longest chain":   `{"schema_version":1,"campaign":{"id":7},"scope_id":3,"repositories":[` + appRepository + `]}`,
		"not a chain answer": `{}`,
	} {
		c := serve(t, func(w http.ResponseWriter, _ *http.Request) { io.WriteString(w, body) })
		if got, err := c.CampaignChains(t.Context(), 7); !errors.Is(err, ErrSchema) {
			t.Errorf("%s: %#v, %v", name, got, err)
		}
	}
	c := serve(t, func(w http.ResponseWriter, _ *http.Request) { http.Error(w, "offline", 503) })
	if _, err := c.CampaignChains(t.Context(), 7); err == nil {
		t.Error("a failed read is no chain")
	}
}
