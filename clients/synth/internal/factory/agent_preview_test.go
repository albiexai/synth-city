package factory

import (
	"encoding/json"
	"errors"
	"net/http"
	"strings"
	"testing"
	"unicode/utf8"
)

func TestPreviewPaneExactReadOnlyTarget(t *testing.T) {
	t.Setenv("SYNTH_CITY_OPERATOR_TOKEN", "never-send")
	for _, target := range []string{"my team:0.2", "%17"} {
		c := serve(t, func(w http.ResponseWriter, r *http.Request) {
			if r.Method != "GET" || r.URL.Path != "/api/v1/agent-bridge/sessions/"+target+"/preview" || r.URL.RawQuery != "" || r.Header.Get("X-Synth-City-Operator-Token") != "" {
				t.Errorf("unexpected %s %s", r.Method, r.URL)
			}
			json.NewEncoder(w).Encode(map[string]string{"target": target, "content": " status\r\n\t\x1b[32mready\x1b[0m\x1b]52;c;secret\a\u009d8;;secret\u009c\u202e"})
		})
		pane := AgentPane{Pane: "%17"}
		if target != "%17" {
			pane.Target = target
		}
		got, err := c.PreviewPane(t.Context(), pane)
		if err != nil || got != " status\n    ready " {
			t.Errorf("got %q, %v", got, err)
		}
	}
	c := serve(t, func(w http.ResponseWriter, r *http.Request) { t.Error("sent invalid target") })
	for _, pane := range []AgentPane{{Pane: "%17", Target: "../token"}, {Pane: "%17", Target: "%18"}, {Pane: "unsafe", Target: "ok:1.0"}} {
		if _, err := c.PreviewPane(t.Context(), pane); err == nil {
			t.Error("accepted", pane)
		}
	}
}

func TestPreviewPaneDistinguishesErrorsFromBlank(t *testing.T) {
	for _, tc := range []struct {
		status int
		body   string
		schema bool
	}{
		{404, `not captured`, false}, {200, `{"target":"%9","content":"wrong pane"}`, true}, {200, `{"target":"%8"}`, true}, {200, `{"target":"%8","content":""}`, false},
	} {
		c := serve(t, func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(tc.status); w.Write([]byte(tc.body)) })
		got, err := c.PreviewPane(t.Context(), AgentPane{Pane: "%8"})
		if got != "" || (err != nil) != (tc.schema || tc.status != 200) || errors.Is(err, ErrSchema) != tc.schema {
			t.Errorf("%s: %q, %v", tc.body, got, err)
		}
	}
}

func TestPreviewTextBoundedAfterSanitization(t *testing.T) {
	for _, text := range []string{strings.Repeat("hi\n", previewLines+2), strings.Repeat("\t猫", previewBytes/3), strings.Repeat("猫", previewBytes)} {
		got := safePreview(text)
		if !utf8.ValidString(got) || len(got) > previewBytes || strings.Count(got, "\n") >= previewLines || !strings.HasSuffix(got, "[preview truncated]") {
			t.Fatalf("bad truncated result: bytes=%d", len(got))
		}
	}
}
