package factory

import (
	"bytes"
	"errors"
	"net/http"
	"testing"
)

func TestWorkSortChecksControllerOrder(t *testing.T) {
	data := fixture(t, "active")
	c := serve(t, func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Query().Get("sort") {
		case "status":
			w.Write(data) // old controllers ignore unknown parameters
		case "priority":
			annotated := bytes.Replace(data, []byte(`"filters": {`), []byte(`"filters": {"sort":"priority",`), 1)
			w.Write(bytes.Replace(annotated, []byte(`"issue_title":`), []byte(`"dispatch_priority":17,"issue_title":`), 1))
		default:
			t.Errorf("missing or unexpected order: %s", r.URL)
			w.Write(data)
		}
	})
	if _, err := c.List(t.Context(), Query{Sort: "status"}); !errors.Is(err, ErrSortUnsupported) {
		t.Fatalf("silently accepted unsorted response: %v", err)
	}
	p, err := c.List(t.Context(), Query{Sort: "priority"})
	if err != nil || len(p.Items) != 1 || p.Items[0].Priority != 17 {
		t.Fatalf("missing priority from sorted row: %+v %v", p.Items, err)
	}
}

func TestDispositionCategoriesInFilteredListAndDetail(t *testing.T) {
	for _, category := range []string{"waiting", "split"} {
		t.Run(category, func(t *testing.T) {
			list := bytes.ReplaceAll(fixture(t, "active"), []byte(`"category": "active"`), []byte(`"category": "`+category+`"`))
			list = bytes.Replace(list, []byte(`"active":`), []byte(`"active": 0,"`+category+`":`), 1)
			list = bytes.Replace(list, []byte(`"filters": {`), []byte(`"filters": {"sort":"status",`), 1)
			detail := bytes.Replace(fixture(t, "pending"), []byte(`"category": "queued"`), []byte(`"category": "`+category+`"`), 1)
			c := serve(t, func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path == workPath+"/1" {
					w.Write(detail)
					return
				}
				if r.URL.Query().Get("category") != category || r.URL.Query().Get("sort") != "status" {
					t.Errorf("wrong work filters: %s", r.URL)
				}
				w.Write(list)
			})
			page, err := c.List(t.Context(), Query{Category: category, Sort: "status"})
			if err != nil || len(page.Items) != 1 || page.Items[0].Category != category || page.Counts[category] != page.Total {
				t.Fatalf("filtered list: items=%v counts=%v err=%v", page.Items, page.Counts, err)
			}
			item, err := c.Show(t.Context(), 1)
			if err != nil || item.Work.Category != category {
				t.Fatalf("detail: %+v, %v", item.Work, err)
			}
		})
	}
}
