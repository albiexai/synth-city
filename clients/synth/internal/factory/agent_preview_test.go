package factory

import (
	"encoding/json"
	"errors"
	"net/http"
	"strconv"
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

func TestSafePreviewTailKeepsNewest(t *testing.T) {
	var lines []string
	for i := range 2000 {
		lines = append(lines, "line "+strconv.Itoa(i))
	}
	got := safePreviewTail(strings.Join(lines, "\n") + "\n")
	parts := strings.Split(got, "\n")
	if parts[0] != "[earlier output omitted]" || len(parts) != previewLines+1 || parts[1] != "line 1488" || parts[len(parts)-1] != "line 1999" {
		t.Fatalf("the newest lines are not kept: %d lines, first %q, second %q, last %q", len(parts), parts[0], parts[1], parts[len(parts)-1])
	}
	if got := safePreviewTail("a\nb\n"); got != "a\nb" {
		t.Errorf("a short text changed: %q", got)
	}
	// The byte limit holds on whole lines, and on one very long line.
	long := strings.Repeat("猫", previewBytes)
	for _, text := range []string{strings.Repeat("0123456789\n", previewBytes/5), long, "x\n" + long} {
		got := safePreviewTail(text)
		if !utf8.ValidString(got) || len(got) > previewBytes || !strings.HasPrefix(got, "[earlier output omitted]\n") {
			t.Errorf("bad result: %d bytes, valid %v", len(got), utf8.ValidString(got))
		}
	}
}

func TestSafePreviewTailNoEscapeAcrossCut(t *testing.T) {
	// An OSC payload that runs across the cut must be removed whole, not cut in the middle.
	text := "head\n\x1b]52;c;" + strings.Repeat("secret\n", previewLines+50) + "\a" + strings.Repeat("tail\n", 10) + "\x1b[2J\u009d0;t\u009c‮"
	got := safePreviewTail(text)
	for _, bad := range []string{"\x1b", "\a", "\u009d", "\u009c", "‮", "secret"} {
		if strings.Contains(got, bad) {
			t.Errorf("the tail holds %q: %q", bad, got[:min(len(got), 120)])
		}
	}
	if !strings.HasSuffix(got, "tail") {
		t.Errorf("the newest text is lost: %q", got[max(0, len(got)-30):])
	}
}

func TestPreviewPaneTailUsesTheSameTargetChecks(t *testing.T) {
	c := serve(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "GET" || r.URL.Path != "/api/v1/agent-bridge/sessions/%17/preview" {
			t.Errorf("unexpected %s %s", r.Method, r.URL)
		}
		json.NewEncoder(w).Encode(map[string]string{"target": "%17", "content": "old\n" + strings.Repeat("new\n", previewLines)})
	})
	got, err := c.PreviewPaneTail(t.Context(), AgentPane{Pane: "%17"})
	if err != nil || !strings.HasPrefix(got, "[earlier output omitted]\nnew") {
		t.Errorf("got %q, %v", got[:min(len(got), 40)], err)
	}
	bad := serve(t, func(w http.ResponseWriter, r *http.Request) { t.Error("sent invalid target") })
	for _, pane := range []AgentPane{{Pane: "%17", Target: "../token"}, {Pane: "%17", Target: "%18"}, {Pane: "unsafe", Target: "ok:1.0"}} {
		if _, err := bad.PreviewPaneTail(t.Context(), pane); err == nil {
			t.Error("accepted", pane)
		}
	}
	wrong := serve(t, func(w http.ResponseWriter, r *http.Request) {
		json.NewEncoder(w).Encode(map[string]string{"target": "%9", "content": "wrong pane"})
	})
	if got, err := wrong.PreviewPaneTail(t.Context(), AgentPane{Pane: "%17"}); got != "" || !errors.Is(err, ErrSchema) {
		t.Errorf("an answer for another pane: %q, %v", got, err)
	}
}
