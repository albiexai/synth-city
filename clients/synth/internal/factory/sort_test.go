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
