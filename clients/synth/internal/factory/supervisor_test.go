package factory

import (
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"
)

func TestSupervisorReadsActorAndTiming(t *testing.T) {
	t.Setenv("SYNTH_CITY_OPERATOR_TOKEN", "fixture-operator")
	const healthy = `{"status":"healthy","actor_id":5,"address":{"actor_id":5,"display_name":"\u001b[31mNorth"},"note":"ready\nnow","checked_at":"2026-12-03T08:00:00","next_check_at":"2026-12-03T10:15:00+02:00","grace_seconds":90,"binding_version":0,"team_context_key":"scope"}`
	c := serveSignInOff(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "GET" || r.URL.RequestURI() != "/api/v1/agent-teams/presets/9/supervisor" || r.Header.Get("X-Synth-City-Operator-Token") != "fixture-operator" {
			t.Errorf("unexpected observation request")
		}
		io.WriteString(w, healthy)
	})
	o, err := c.Supervisor(t.Context(), 9)
	if err != nil || o.ActorName != "North" || o.ActorID != 5 || o.BindingVersion == nil || *o.BindingVersion != 0 || o.CheckedAt.Hour() != 8 || o.NextCheckAt.Sub(o.CheckedAt) != 15*time.Minute || strings.ContainsAny(o.Note, "\x1b\n") || o.Overdue {
		t.Fatalf("bad observation: %+v %v", o, err)
	}
}
func TestSupervisorStatuses(t *testing.T) {
	t.Setenv("SYNTH_CITY_OPERATOR_TOKEN", "fixture")
	for _, tc := range []struct {
		name, wire  string
		ok, overdue bool
	}{{"legacy unbound", `{"status":"none","grace_seconds":60}`, true, false}, {"absent without promise", `{"status":"absent","actor_id":2,"grace_seconds":60,"attention":"Supervisor check-in overdue"}`, true, true}, {"quiet late", `{"status":"late","actor_id":2,"checked_at":"2026-12-03T08:00:00Z","next_check_at":"2026-12-03T08:10:00Z","grace_seconds":120,"attention":null}`, true, false}, {"unknown status", `{"status":"offline","actor_id":2,"grace_seconds":120}`, false, false}, {"actor mismatch", `{"status":"absent","actor_id":2,"address":{"actor_id":7},"grace_seconds":60}`, false, false}, {"invalid timestamp", `{"status":"absent","actor_id":5,"checked_at":"never","grace_seconds":90}`, false, false}} {
		t.Run(tc.name, func(t *testing.T) {
			c := serveSignInOff(t, func(w http.ResponseWriter, r *http.Request) { io.WriteString(w, tc.wire) })
			o, err := c.Supervisor(t.Context(), 4)
			if (err == nil) != tc.ok || (!tc.ok && !errors.Is(err, ErrSchema)) || o.BindingVersion != nil || o.Overdue != tc.overdue {
				t.Fatalf("%+v %v", o, err)
			}
		})
	}
}
func TestSupervisorCredentialBoundary(t *testing.T) {
	const token = "fixture-secret"
	t.Setenv("SYNTH_CITY_OPERATOR_TOKEN", token)
	c, _ := New("http://controller.example")
	c.http.Transport = signInOffTransport(func(*http.Request) (*http.Response, error) {
		t.Error("request escaped credential boundary")
		return nil, errors.New("unexpected request")
	})
	if _, err := c.Supervisor(t.Context(), 1); err == nil || !strings.Contains(err.Error(), "HTTPS") {
		t.Fatal(err)
	}
	t.Setenv("SYNTH_CITY_OPERATOR_TOKEN", "")
	if _, err := c.Supervisor(t.Context(), 1); !errors.Is(err, ErrSupervisorAuth) {
		t.Fatal(err)
	}
	t.Setenv("SYNTH_CITY_OPERATOR_TOKEN", token)
	target := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { t.Error("followed protected redirect") }))
	defer target.Close()
	for _, status := range []int{401, 403, 404, 302} {
		t.Run(fmt.Sprint(status), func(t *testing.T) {
			c := serveSignInOff(t, func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Location", target.URL)
				http.Error(w, token, status)
			})
			_, err := c.Supervisor(t.Context(), 1)
			if err == nil || strings.Contains(err.Error(), token) || errors.Is(err, ErrSupervisorAuth) != (status == 401 || status == 403) {
				t.Fatalf("wrong error class for %d", status)
			}
		})
	}
	c, _ = New("https://controller.example")
	c.http.Transport = signInOffTransport(func(r *http.Request) (*http.Response, error) {
		if r.Header.Get("X-Synth-City-Operator-Token") != token {
			t.Error("missing HTTPS auth")
		}
		return nil, errors.New("tunnel closed")
	})
	if _, err := c.Supervisor(t.Context(), 1); !errors.Is(err, ErrUnavailable) {
		t.Fatal(err)
	}
}

func TestSupervisorKeepsTheUsersRefusals(t *testing.T) {
	t.Setenv("SYNTH_CITY_OPERATOR_TOKEN", "fixture")
	for name, tc := range map[string]struct {
		status int
		body   string
		want   func(error) bool
	}{
		"not the director": {403, `{"detail":"not_team_director"}`, func(err error) bool {
			var he *HTTPError
			return errors.As(err, &he) && he.Code == "not_team_director" && !errors.Is(err, ErrSupervisorAuth)
		}},
		"other 403": {403, `{"detail":"forbidden"}`, func(err error) bool { return errors.Is(err, ErrSupervisorAuth) }},
	} {
		t.Run(name, func(t *testing.T) {
			c := serveSignInOff(t, func(w http.ResponseWriter, r *http.Request) { http.Error(w, tc.body, tc.status) })
			if _, err := c.Supervisor(t.Context(), 1); !tc.want(err) {
				t.Fatalf("got %v", err)
			}
		})
	}
	t.Run("session rejected", func(t *testing.T) {
		c, _, store := newDevice(t)
		store.Save(c.origin, "stored-session")
		c.http.Transport = transportFunc(func(r *http.Request) (*http.Response, error) {
			return &http.Response{StatusCode: 401, Body: io.NopCloser(strings.NewReader(`{}`)), Header: http.Header{}, Request: r}, nil
		})
		if _, err := c.Supervisor(t.Context(), 1); !errors.Is(err, ErrSignInNeeded) || errors.Is(err, ErrSupervisorAuth) {
			t.Fatalf("got %v", err)
		}
	})
}

func TestSupervisorSessionsCarryTheCallersRole(t *testing.T) {
	const list = `[{"id":7,"preset_id":3,"state":"running","provider":"claude-code","model":"m\u001b[1","my_role":"type","permission_mode":"ask","can_restart":true},{"id":8,"preset_id":3,"state":"running","provider":"codex-cli","model":null,"my_role":"watch"}]`
	const detail = `{"id":7,"preset_id":3,"state":"running","provider":"claude-code","model":"m","my_role":"type","waiting_input":{"reason":"approval","since":"2026-12-16T09:30:00"}}`
	c := serve(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "GET" || r.Header.Get("X-Synth-City-User-Session") != "fake-session" {
			t.Errorf("unexpected request %s %s", r.Method, r.URL.Path)
		}
		switch r.URL.Path {
		case "/api/v1/supervisor-sessions":
			io.WriteString(w, list)
		case "/api/v1/supervisor-sessions/7":
			io.WriteString(w, detail)
		default:
			http.NotFound(w, r)
		}
	})
	signedIn(t, c)
	rows, err := c.SupervisorSessions(t.Context())
	if err != nil || len(rows) != 2 || rows[0].Role != "type" || rows[1].Role != "watch" || rows[0].PresetID != 3 || strings.ContainsRune(rows[0].Model, 0x1b) || rows[1].WaitingReason != "" ||
		rows[0].PermissionMode != "ask" || !rows[0].CanRestart || rows[1].PermissionMode != "" || rows[1].CanRestart {
		t.Fatalf("list: %+v %v", rows, err)
	}
	one, err := c.SupervisorSession(t.Context(), 7)
	if err != nil || one.WaitingReason != "approval" || one.WaitingSince.Hour() != 9 {
		t.Fatalf("detail: %+v %v", one, err)
	}
	var he *HTTPError
	if _, err := c.SupervisorSession(t.Context(), 8); !errors.As(err, &he) || he.Status != 404 {
		t.Errorf("a missing session: %v", err)
	}
}

func TestSupervisorSessionsRefuseInvalidRows(t *testing.T) {
	for name, wire := range map[string]string{
		"unknown role": `[{"id":1,"preset_id":3,"state":"running","my_role":"admin"}]`,
		"no id":        `[{"id":0,"preset_id":3,"state":"running","my_role":"watch"}]`,
		"no team":      `[{"id":1,"state":"running","my_role":"watch"}]`,
		"not a list":   `{"id":1}`,
		"null":         `null`,
	} {
		t.Run(name, func(t *testing.T) {
			c := serve(t, func(w http.ResponseWriter, r *http.Request) { io.WriteString(w, wire) })
			signedIn(t, c)
			if _, err := c.SupervisorSessions(t.Context()); !errors.Is(err, ErrSchema) {
				t.Errorf("got %v; want a schema error", err)
			}
		})
	}
}

func TestSupervisorSessionsStayQuietWithoutSignIn(t *testing.T) {
	// No stored session: the read sends nothing, and the screen stays as it is without sign-in.
	c := serve(t, func(http.ResponseWriter, *http.Request) { t.Error("sent a request without a user session") })
	c.sessions = FileSessionStore(filepath.Join(t.TempDir(), "sessions.json"))
	if rows, err := c.SupervisorSessions(t.Context()); rows != nil || err != nil {
		t.Fatalf("no session: %v, %v", rows, err)
	}
	// Sign-in off: the controller answers 409. That is no consoles, not a failure.
	c = serve(t, func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusConflict)
		io.WriteString(w, `{"detail":"supervisor_sessions_require_signin"}`)
	})
	signedIn(t, c)
	if rows, err := c.SupervisorSessions(t.Context()); rows != nil || err != nil {
		t.Fatalf("409: %v, %v", rows, err)
	}
	// Any other refusal still reaches the screen.
	c = serve(t, func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(http.StatusInternalServerError) })
	signedIn(t, c)
	var he *HTTPError
	if _, err := c.SupervisorSessions(t.Context()); !errors.As(err, &he) || he.Status != 500 {
		t.Fatalf("500: %v", err)
	}
}

func TestSupervisorLifecycleCallsEachRouteOnceWithItsBody(t *testing.T) {
	var calls []string
	c := serve(t, func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		if r.Header.Get("X-Synth-City-User-Session") != "fake-session" || r.Header.Get("X-Synth-City-Operator-Token") != "" {
			t.Errorf("credentials on %s: %v", r.URL.Path, r.Header)
		}
		calls = append(calls, r.Method+" "+r.URL.Path+" "+string(body))
		if strings.HasSuffix(r.URL.Path, "/stop") {
			io.WriteString(w, `{"id":12,"state":"stopping"}`)
			return
		}
		w.WriteHeader(http.StatusCreated)
		io.WriteString(w, `{"id":12,"state":"running"}`)
	})
	signedIn(t, c)
	id, err := c.LaunchSupervisor(t.Context(), SupervisorLaunch{PresetID: 3, ScopeID: 5, Provider: "codex-cli", Model: "m1", PermissionMode: "ask", ConfirmExternalStopped: true})
	if err != nil || id != 12 {
		t.Fatalf("launch: %d %v", id, err)
	}
	// The answer's state says whether the Supervisor has stopped.
	if state, err := c.StopSupervisor(t.Context(), 12); err != nil || state != "stopping" {
		t.Fatalf("stop: %q %v", state, err)
	}
	// Without a mode the body has no permission_mode key, so the factory default applies.
	if _, err := c.LaunchSupervisor(t.Context(), SupervisorLaunch{PresetID: 3, ScopeID: 5, Provider: "claude-code"}); err != nil {
		t.Fatal(err)
	}
	if id, err = c.RestartSupervisor(t.Context(), 12, "resume"); err != nil || id != 12 {
		t.Fatalf("restart: %d %v", id, err)
	}
	want := []string{
		`POST /api/v1/supervisor-sessions {"preset_id":3,"scope_id":5,"provider":"codex-cli","model":"m1","permission_mode":"ask","confirm_external_stopped":true}`,
		`POST /api/v1/supervisor-sessions/12/stop {}`,
		`POST /api/v1/supervisor-sessions {"preset_id":3,"scope_id":5,"provider":"claude-code","confirm_external_stopped":false}`,
		`POST /api/v1/supervisor-sessions/12/restart {"mode":"resume"}`,
	}
	if strings.Join(calls, "\n") != strings.Join(want, "\n") {
		t.Errorf("calls:\n%s", strings.Join(calls, "\n"))
	}
	for _, bad := range []func() error{
		func() error { _, err := c.LaunchSupervisor(t.Context(), SupervisorLaunch{PresetID: 3}); return err },
		func() error { _, err := c.StopSupervisor(t.Context(), 0); return err },
		func() error { _, err := c.RestartSupervisor(t.Context(), 12, "now"); return err },
	} {
		if bad() == nil {
			t.Error("an invalid request was sent")
		}
	}
	if len(calls) != 4 {
		t.Errorf("an invalid request reached the controller: %d calls", len(calls))
	}
}

// An accepted stop with an answer that cannot be read is no error and claims no state.
func TestSupervisorStopWithoutAReadableState(t *testing.T) {
	for _, body := range []string{"", "[]", `{"id":4}`, `{"id":4,"state":5}`} {
		c := serve(t, func(w http.ResponseWriter, r *http.Request) { io.WriteString(w, body) })
		signedIn(t, c)
		if state, err := c.StopSupervisor(t.Context(), 4); err != nil || state != "" {
			t.Errorf("%q: %q %v", body, state, err)
		}
	}
}

func TestSupervisorRefusalsKeepOnlyTheirCode(t *testing.T) {
	for code, text := range supervisorRefusals {
		if text == "" {
			t.Errorf("%s has no text", code)
		}
	}
	for _, code := range []string{"external_supervisor_recent", "supervisor_resume_unverified", "supervisor_stop_pending", "supervisor_session_active", "supervisor_permission_mode_not_allowed", "supervisor_end_unproven", "supervisor_restart_unbound"} {
		c2 := serve(t, func(w http.ResponseWriter, r *http.Request) {
			w.WriteHeader(http.StatusConflict)
			io.WriteString(w, `{"detail":"`+code+`"}`)
		})
		signedIn(t, c2)
		_, err := c2.StopSupervisor(t.Context(), 4)
		text, ok := SupervisorRefusalText(err)
		if !ok || text != supervisorRefusals[code] {
			t.Errorf("%s: %q %v", code, text, err)
		}
	}
	// Text the controller sends for a code this client does not know is never kept.
	c3 := serve(t, func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusConflict)
		io.WriteString(w, `{"detail":"secret internal text"}`)
	})
	signedIn(t, c3)
	_, err := c3.StopSupervisor(t.Context(), 4)
	var he *HTTPError
	if _, ok := SupervisorRefusalText(err); ok || !errors.As(err, &he) || he.Code != "" || strings.Contains(err.Error(), "secret") {
		t.Errorf("unknown code: %v", err)
	}
}

func TestSupervisorChoicesComeFromTheTeamAndTheHarness(t *testing.T) {
	team := "" // what the controller says of the team's models; empty is a 4.6.0 controller
	c := serve(t, func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/api/v1/supervisor-sessions/launch-options":
			if team == "" {
				http.NotFound(w, r)
			} else if q := r.URL.Query(); q.Get("provider") != "claude-code" || q.Get("preset_id") != "3" {
				t.Errorf("team options read with %v", q)
			}
			io.WriteString(w, team)
		case "/api/v1/agent-teams/presets/3/github-scopes":
			io.WriteString(w, `{"scopes":[{"id":5,"preset_id":3,"repo_owner":"acme","repo_name":"app"},{"id":6,"preset_id":9,"repo_owner":"x","repo_name":"other"}]}`)
		case "/api/v1/providers/claude-code/launch-options":
			io.WriteString(w, `{"model_options":[{"value":"m1","label":"Model \u001b[31mOne"},{"value":"","label":"none"}],"reasoning_effort_options":[{"value":"high","label":"High"}]}`)
		default:
			http.NotFound(w, r)
		}
	})
	signedIn(t, c)
	repos, err := c.SupervisorRepositories(t.Context(), 3)
	if err != nil || len(repos) != 1 || repos[0].ID != 5 || repos[0].Name != "acme/app" {
		t.Fatalf("repositories: %+v %v", repos, err)
	}
	o, err := c.SupervisorLaunchOptions(t.Context(), 3, "claude-code")
	if err != nil || len(o.Models) != 1 || o.Models[0].Value != "m1" || strings.ContainsRune(o.Models[0].Label, 0x1b) || len(o.Efforts) != 1 || o.Efforts[0].Value != "high" || o.DefaultModel != "" {
		t.Fatalf("options of a controller without team models: %+v %v", o, err)
	}
	// A controller that gives the team's models: they replace the examples, and the default is resolved.
	team = `{"default_model":"gpt-6.1-terra","default_effort":"high","permission_modes":["ask","","full_access"],"team_models":[` +
		`{"model":"gpt-6.1-terra","slot_names":["CL1","CB2"],"selectable":true},` +
		`{"model":"other-platform","slot_names":["CV1"],"selectable":false}]}`
	o, err = c.SupervisorLaunchOptions(t.Context(), 3, "claude-code")
	if err != nil || len(o.Models) != 1 || o.Models[0] != (SupervisorChoice{Value: "gpt-6.1-terra", Label: "gpt-6.1-terra (CL1, CB2)"}) ||
		o.DefaultModel != "gpt-6.1-terra" || o.DefaultEffort != "high" || len(o.Efforts) != 1 || !slices.Equal(o.Modes, []string{"ask", "full_access"}) {
		t.Fatalf("options with team models: %+v %v", o, err)
	}
	// A reply with defaults but without team_models is not the team's models: the examples stay.
	team = `{"default_model":"gpt-6.1-terra","default_effort":"high"}`
	o, err = c.SupervisorLaunchOptions(t.Context(), 3, "claude-code")
	if err != nil || len(o.Models) != 1 || o.Models[0].Value != "m1" || o.DefaultModel != "" || o.DefaultEffort != "" {
		t.Fatalf("options of a reply without team_models: %+v %v", o, err)
	}
	if _, err := c.SupervisorLaunchOptions(t.Context(), 3, "../x"); err == nil {
		t.Error("an unknown harness was read")
	}
}

func TestSupervisorHostWarning(t *testing.T) {
	const words = "The host is low on memory. New work waits until this ends. You can start anyway."
	answer, status, asked := "", http.StatusOK, 0
	c := serve(t, func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/api/v1/supervisor-sessions/launch-options":
			if q := r.URL.Query(); q.Get("provider") != "codex-cli" || q.Get("preset_id") != "3" {
				t.Errorf("warning read with %v", q)
			}
			asked++
			w.WriteHeader(status)
			io.WriteString(w, answer)
		case "/api/v1/providers/codex-cli/launch-options":
			io.WriteString(w, `{"model_options":[],"reasoning_effort_options":[]}`)
		default:
			http.NotFound(w, r)
		}
	})
	signedIn(t, c)
	for name, tc := range map[string]struct {
		status       int
		answer, want string
	}{
		"warning":            {200, `{"host_warning":"` + words + `","team_models":[]}`, words},
		"without team list":  {200, `{"host_warning":"` + words + `"}`, words},
		"no warning":         {200, `{"host_warning":null,"team_models":[]}`, ""},
		"older factory":      {200, `{"team_models":[]}`, ""},
		"no route":           {404, `{}`, ""},
		"refused":            {403, `{"detail":"not_team_director"}`, ""},
		"unreadable":         {200, `{"host_warning":7}`, ""},
		"control characters": {200, `{"host_warning":"Low \u001b[31mdisk\nspace"}`, Plain("Low \x1b[31mdisk\nspace")},
		"too long":           {200, `{"host_warning":"` + strings.Repeat("é", 400) + `"}`, strings.Repeat("é", 300)},
	} {
		status, answer = tc.status, tc.answer
		if got := c.SupervisorHostWarning(t.Context(), 3, "codex-cli"); got != tc.want {
			t.Errorf("%s: restart got %q", name, got)
		}
		o, err := c.SupervisorLaunchOptions(t.Context(), 3, "codex-cli")
		if err != nil || o.HostWarning != tc.want {
			t.Errorf("%s: launch form got %q %v", name, o.HostWarning, err)
		}
	}
	before := asked
	if got := c.SupervisorHostWarning(t.Context(), 3, "../x"); got != "" || asked != before {
		t.Errorf("an unknown harness was read: %q", got)
	}
}
