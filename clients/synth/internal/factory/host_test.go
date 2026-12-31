package factory

import (
	"encoding/json"
	"errors"
	"net/http"
	"path/filepath"
	"slices"
	"testing"
	"time"
)

// hostController answers /auth/me, the host report and the team list, and counts the host requests.
type hostController struct {
	me       string
	meCode   int
	report   wire
	code     int
	date     string
	requests int
}

func (h *hostController) client(t *testing.T, signedIn bool) *Client {
	t.Helper()
	c := serve(t, func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/api/v1/auth/me":
			if h.meCode != 0 {
				w.WriteHeader(h.meCode)
				return
			}
			w.Write([]byte(h.me))
		case hostPath:
			h.requests++
			w.Header()["Date"] = nil // the server adds none of its own
			if h.date != "" {
				w.Header().Set("Date", h.date)
			}
			if h.code != 0 {
				w.WriteHeader(h.code)
				return
			}
			raw, _ := json.Marshal(h.report)
			w.Write(raw)
		case "/api/v1/agent-teams/presets":
			w.Write([]byte(`{"presets":[{"id":7,"name":"Clients"},{"id":8,"name":"Main"}]}`))
		default:
			t.Errorf("unexpected read %s", r.URL.Path)
		}
	})
	c.sessions = FileSessionStore(filepath.Join(t.TempDir(), "sessions.json"))
	if signedIn {
		c.sessions.Save(c.origin, "stored-session")
	}
	return c
}

func adminHost() *hostController {
	me := `{"display_name":"Ada","role":"admin","instance_id":"` + factoryA + `"}`
	return &hostController{me: me, date: "Thu, 31 Dec 2026 12:00:00 GMT", report: fullReport()}
}

func gap(id int, kind, from, to string) wire {
	return wire{"id": id, "kind": kind, "started_at": from, "ended_at": to}
}

func gapTeam(gapID, preset int, needs any) wire {
	row := wire{"gap_id": gapID, "preset_id": preset, "started_at": nil, "reminder": nil}
	if needs != nil {
		row["needs_start"] = needs
	}
	return row
}

func fullReport() wire {
	sample := func(at string, values any) wire { return wire{"observed_at": at, "values": values} }
	space := wire{"free_bytes": 1, "total_bytes": 2, "free_files": 1, "total_files": 2, "read_only": false}
	return wire{
		"step_seconds": 1800,
		"current_readings": []any{
			wire{"source_key": "a", "main": true, "folders": []any{[]any{"data", "/srv/data"}}, "values": space},
			wire{"source_key": nil, "main": false, "folders": []any{[]any{"agent_home", nil}}, "values": nil},
		},
		"current_holds":  wire{"restoring": false, "held": []any{[]any{"a", "free_space"}}},
		"current_levels": []any{wire{"source_key": "a", "reason": "free_space", "level": "critical"}},
		"readings": []any{
			wire{"source_key": "memory", "kind": "memory", "observed_at": "2026-12-31T11:00:00", "values": wire{},
				"latest": sample("2026-12-31T11:59:30", wire{"free_bytes": 1})},
			wire{"source_key": "b", "kind": "disk", "observed_at": "2026-12-31T11:30:00",
				"values": wire{"main": false, "folders": []any{[]any{"windows_drive", nil}}}},
		},
		"gaps": []any{
			gap(3, "sleep", "2026-12-31T09:00:00", "2026-12-31T10:00:00"),
			gap(2, "computer", "2026-12-30T08:00:00", "2026-12-30T09:00:00"),
			gap(1, "computer", "2026-12-29T08:00:00", "2026-12-29T09:00:00"),
		},
		"gap_teams": []any{gapTeam(2, 7, true), gapTeam(2, 8, false), gapTeam(2, 9, true), gapTeam(1, 8, true)},
		"left_out":  wire{"readings": 40, "gaps": 3, "current_levels": 0},
	}
}

func TestHostReadsTheReportForAnAdmin(t *testing.T) {
	h := adminHost()
	got, err := h.client(t, true).Host(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	noon := time.Date(2026, 12, 31, 12, 0, 0, 0, time.UTC)
	if !got.SentAt.Equal(noon) || !got.Bounded || !got.Current || got.Restoring || got.LeftOut {
		t.Errorf("%+v", got)
	}
	if !got.MemoryAt.Equal(noon.Add(-30 * time.Second)) {
		t.Errorf("memory sample of %v, want the latest one", got.MemoryAt)
	}
	if len(got.Disks) != 3 || !got.Disks[0].Main || got.Disks[0].Unreadable || !got.Disks[1].Unreadable ||
		!slices.Equal(got.Disks[1].Folders, []string{"agent home"}) || !got.Disks[2].Windows || got.Disks[2].Current {
		t.Errorf("disks: %+v", got.Disks)
	}
	if !slices.Equal(got.Holds, []HostProblem{{Source: "a", Reason: "free_space", Critical: true}}) ||
		!slices.Equal(got.Levels, got.Holds) {
		t.Errorf("holds %+v, levels %+v", got.Holds, got.Levels)
	}
	if got.Away == nil || got.Away.Kind != "sleep" || !got.Away.To.Equal(noon.Add(-2*time.Hour)) {
		t.Errorf("the newest gap: %+v", got.Away)
	}
	// Only the newest computer restart, and only needs_start true. A team that the list does not name keeps its number.
	if !slices.Equal(got.NotStarted, []string{"Clients", "Team #9"}) {
		t.Errorf("not started: %q", got.NotStarted)
	}
}

func TestHostNamesNoTeamWithoutNeedsStart(t *testing.T) {
	h := adminHost()
	h.report["gap_teams"] = []any{gapTeam(2, 7, nil), gapTeam(2, 8, nil)}
	got, err := h.client(t, true).Host(t.Context())
	if err != nil || len(got.NotStarted) != 0 || got.Away == nil {
		t.Errorf("%q %+v %v", got.NotStarted, got.Away, err)
	}
}

func TestHostSaysWhatIsMissing(t *testing.T) {
	h := adminHost()
	h.date = ""
	delete(h.report, "step_seconds")
	h.report["current_readings"] = nil
	h.report["readings"] = []any{}
	h.report["left_out"] = wire{"current_folders": 1}
	got, err := h.client(t, true).Host(t.Context())
	if err != nil || !got.SentAt.IsZero() || got.Bounded || got.Current || !got.MemoryAt.IsZero() || !got.LeftOut {
		t.Errorf("%+v %v", got, err)
	}
}

// A clock that was set back gives older points later times. The sample that the controller marks as latest counts.
func TestHostTakesTheMarkedLatestSampleAfterAClockWasSetBack(t *testing.T) {
	disk := func(folder string) wire { return wire{"main": false, "folders": []any{[]any{"added", folder}}} }
	row := func(source, kind, at string, values any) wire {
		return wire{"source_key": source, "kind": kind, "observed_at": at, "values": values}
	}
	marked := func(r wire, values any) wire {
		r["latest"] = wire{"observed_at": "2026-12-31T11:59:30", "values": values}
		return r
	}
	earlier := []any{row("memory", "memory", "2026-12-31T13:00:00", wire{}), row("b", "disk", "2026-12-31T13:00:00", disk("/old"))}
	latest := []any{marked(row("memory", "memory", "2026-12-31T11:30:00", wire{}), nil),
		marked(row("b", "disk", "2026-12-31T11:30:00", disk("/old")), disk("/new"))}
	for name, readings := range map[string][]any{
		"the earlier point comes first": append(slices.Clone(earlier), latest...),
		"the earlier point comes last":  append(slices.Clone(latest), earlier...),
	} {
		h := adminHost()
		h.report["readings"] = readings
		got, err := h.client(t, true).Host(t.Context())
		if err != nil || !got.MemoryAt.IsZero() {
			t.Errorf("%s: the memory cannot be read, got a sample of %v, %v", name, got.MemoryAt, err)
		}
		if len(got.Disks) != 3 || !slices.Equal(got.Disks[2].Folders, []string{"/new"}) {
			t.Errorf("%s: disks %+v", name, got.Disks)
		}
	}
}

func TestHostRejectsAReportWithoutHolds(t *testing.T) {
	h := adminHost()
	delete(h.report, "current_holds")
	if _, err := h.client(t, true).Host(t.Context()); !errors.Is(err, ErrSchema) {
		t.Errorf("got %v", err)
	}
}

func TestHostMakesNoRequestWithoutAConfirmedAdmin(t *testing.T) {
	for name, tc := range map[string]struct {
		change   func(*hostController)
		signedIn bool
		want     error
	}{
		"member": {func(h *hostController) {
			h.me = `{"display_name":"Bo","role":"member","instance_id":"` + factoryA + `"}`
		}, true, ErrHostHidden},
		"no session":          {func(*hostController) {}, false, ErrHostHidden},
		"identity read fails": {func(h *hostController) { h.meCode = 500 }, true, ErrHostUnconfirmed},
	} {
		t.Run(name, func(t *testing.T) {
			h := adminHost()
			tc.change(h)
			_, err := h.client(t, tc.signedIn).Host(t.Context())
			if !errors.Is(err, tc.want) || h.requests != 0 {
				t.Errorf("got %v after %d host requests", err, h.requests)
			}
		})
	}
}

func TestHostOfAnOlderController(t *testing.T) {
	for code, want := range map[int]error{http.StatusNotFound: ErrHostMissing, http.StatusForbidden: ErrHostHidden} {
		h := adminHost()
		h.code = code
		if _, err := h.client(t, true).Host(t.Context()); !errors.Is(err, want) {
			t.Errorf("%d: got %v", code, err)
		}
	}
}
