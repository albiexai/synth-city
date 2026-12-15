package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestListKeepsUnknownWireFieldsInJSON(t *testing.T) {
	const body = `{"schema_version":1,"generated_at":"2026-01-02T03:04:05Z","items":[],"total":0,"has_more":false,"next_cursor":null,"counts":{"total":0,"queued":0,"active":0,"review":0,"attention":0,"finished":0,"unknown":0},"future_field":{"answer":42}}`
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/health" {
			fmt.Fprint(w, `{"status":"running"}`)
			return
		}
		if r.Method != "GET" || r.URL.Path != "/api/v1/factory/work-items" || r.URL.Query().Get("team_id") != "7" || r.URL.Query().Get("category") != "attention" || r.URL.Query().Get("cursor") != "a/b=c" {
			t.Errorf("unexpected request: %s %s", r.Method, r.URL)
		}
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprint(w, body)
	}))
	defer server.Close()
	var out bytes.Buffer
	err := run(context.Background(), []string{"--server", server.URL, "work", "list", "--team", "7", "--attention", "--json", "--cursor", "a/b=c"}, &out)
	if err != nil {
		t.Fatal(err)
	}
	var envelope struct {
		Future struct{ Answer int } `json:"future_field"`
	}
	if err := json.Unmarshal(out.Bytes(), &envelope); err != nil || envelope.Future.Answer != 42 {
		t.Fatalf("not a preserved JSON envelope: %v, %s", err, out.String())
	}
}

func TestWatchNeverRendersIntoAPipe(t *testing.T) {
	var out bytes.Buffer
	err := run(context.Background(), nil, &out)
	if err == nil || !strings.Contains(err.Error(), "work list --json") || out.Len() != 0 {
		t.Fatalf("unexpected pipe behavior: %v, %q", err, &out)
	}
}

func TestVersionAfterSchemaError(t *testing.T) {
	t.Setenv("XDG_CACHE_HOME", t.TempDir())
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	before := version
	version = "4.6.1"
	defer func() { version = before }()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/health":
			fmt.Fprint(w, `{"version":"4.7.0"}`)
		case "/api/v1/factory/work-items":
			fmt.Fprint(w, `{"schema_version":2}`)
		default:
			t.Error("unexpected request")
		}
	}))
	defer server.Close()
	var out bytes.Buffer
	report := func(want string) {
		t.Helper()
		if err := run(t.Context(), []string{"--version", "--server", server.URL}, &out); err != nil || !strings.Contains(out.String(), "synth 4.6.1") || !strings.Contains(out.String(), "Controller (last seen): "+want) {
			t.Fatalf("version: %q, %v", out.String(), err)
		}
		out.Reset()
	}
	report("Unknown")
	err := run(t.Context(), []string{"--server", server.URL, "work", "list", "--json"}, &out)
	if err == nil || !strings.Contains(err.Error(), "Update the TUI") || strings.Contains(err.Error(), "incompatible Factory") || out.Len() != 0 {
		t.Fatalf("schema error: %v, %q", err, out.String())
	}
	server.Close()
	report("4.7.0")
}

func TestRejectsAmbiguousOrUnsafeArguments(t *testing.T) {
	for _, input := range []string{"work show 0", "watch work -1", "watch --interval 0s", "work list --team 0", "watch work 3 --team 1", "work list --category active --attention", "watch --json", "work list --category garbage"} {
		t.Run(input, func(t *testing.T) {
			if _, err := parse(strings.Fields(input)); err == nil {
				t.Fatal("invalid arguments accepted")
			}
		})
	}
}
