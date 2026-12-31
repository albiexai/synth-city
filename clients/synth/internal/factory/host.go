package factory

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"net/http"
	"slices"
	"strconv"
	"strings"
	"time"
)

// The host report is for admins only. The client reads it and states facts; the screen words them.

const hostPath = "/api/v1/health/host"

var (
	// ErrHostMissing says the controller has no host report (older than 4.8).
	ErrHostMissing = errors.New("this controller does not report the host")
	// ErrHostHidden says the user is not an admin, so there is nothing to show.
	ErrHostHidden = errors.New("only an admin reads the host")
	// ErrHostUnconfirmed says the role could not be read. The host is then not asked for.
	ErrHostUnconfirmed = errors.New("the role could not be read")
)

// HostDisk is a disk of the report. Current is false for a disk that only a stored sample names.
type HostDisk struct {
	Key                   string
	Main, Windows, System bool
	Current, Unreadable   bool
	Folders               []string
}

// HostProblem is a hold or a level: a source, its reason, and whether it is critical.
type HostProblem struct {
	Source, Reason string
	Critical       bool
}

// TimeAway is one recorded gap. Kind is computer, sleep or controller.
type TimeAway struct {
	Kind     string
	From, To time.Time
}

// Host is one host report. SentAt is the server's Date, and zero without one.
type Host struct {
	SentAt             time.Time
	Bounded, Restoring bool
	Current, LeftOut   bool // Current: the controller has a current reading of the disks
	Disks              []HostDisk
	Holds, Levels      []HostProblem
	MemoryAt           time.Time // the newest memory sample with values; zero without one
	Away               *TimeAway
	NotStarted         []string // teams of the newest computer restart that still need a start
}

type hostSample struct {
	At     string          `json:"observed_at"`
	Values json.RawMessage `json:"values"`
}

type hostWire struct {
	Step    *int `json:"step_seconds"`
	Current *[]struct {
		Key     *string         `json:"source_key"`
		Main    bool            `json:"main"`
		Folders [][]*string     `json:"folders"`
		Values  json.RawMessage `json:"values"`
	} `json:"current_readings"`
	Holds *struct {
		Restoring bool       `json:"restoring"`
		Held      [][]string `json:"held"`
	} `json:"current_holds"`
	Levels []struct {
		Source string `json:"source_key"`
		Reason string `json:"reason"`
		Level  string `json:"level"`
	} `json:"current_levels"`
	Readings []struct {
		Source string `json:"source_key"`
		Kind   string `json:"kind"`
		hostSample
		Latest *hostSample `json:"latest"`
	} `json:"readings"`
	Gaps []struct {
		ID   int64  `json:"id"`
		Kind string `json:"kind"`
		From string `json:"started_at"`
		To   string `json:"ended_at"`
	} `json:"gaps"`
	Teams []struct {
		Gap    int64 `json:"gap_id"`
		Preset int64 `json:"preset_id"`
		Needs  *bool `json:"needs_start"`
	} `json:"gap_teams"`
	LeftOut map[string]int `json:"left_out"`
}

// Host reads the report for a confirmed admin. It asks for nothing when the role is not known to be admin.
func (c *Client) Host(ctx context.Context) (Host, error) {
	id, signedIn, err := c.Identity(ctx)
	if err != nil {
		return Host{}, fmt.Errorf("%w: %w", ErrHostUnconfirmed, err)
	}
	if !signedIn || id.Role != "admin" {
		return Host{}, ErrHostHidden
	}
	var sent time.Time
	raw, _, err := c.send(ctx, call{method: http.MethodGet, path: hostPath, date: &sent})
	var status *HTTPError
	switch {
	case isNotFound(err):
		return Host{}, ErrHostMissing
	case errors.As(err, &status) && status.Status == http.StatusForbidden:
		return Host{}, ErrHostHidden
	case err != nil:
		return Host{}, err
	}
	var r hostWire
	if json.Unmarshal(raw, &r) != nil || r.Holds == nil {
		return Host{}, schema("host report")
	}
	h, teams := r.host()
	h.SentAt = sent
	if len(teams) == 0 {
		return h, nil
	}
	names := map[int64]string{}
	known, err := c.Teams(ctx)
	if err != nil && ctx.Err() != nil {
		return Host{}, err
	}
	for _, team := range known {
		names[team.ID] = team.Name
	}
	for _, id := range teams {
		name := names[id]
		if name == "" {
			name = "Team #" + strconv.FormatInt(id, 10)
		}
		h.NotStarted = append(h.NotStarted, name)
	}
	return h, nil
}

// host turns the answer into facts, and returns the teams that still need a start.
func (r hostWire) host() (Host, []int64) {
	h := Host{Bounded: r.Step != nil, Restoring: r.Holds.Restoring, Current: r.Current != nil}
	known := map[string]bool{}
	if r.Current != nil {
		for _, row := range *r.Current {
			d := hostDisk(row.Main, row.Folders)
			d.Current, d.Unreadable = true, len(row.Values) == 0 || string(row.Values) == "null"
			if row.Key != nil {
				d.Key = *row.Key
			}
			d.Windows = d.Windows || strings.HasPrefix(d.Key, "windows:")
			known[d.Key] = true
			h.Disks = append(h.Disks, d)
		}
	}
	// A hold can be on a disk without a current reading. Its newest stored sample names it.
	stored := map[string]HostDisk{}
	var memorySeen time.Time
	// The controller marks the sample that it stored last. It counts also against a later time: a clock can be set back.
	marked := map[string]bool{}
	for _, row := range r.Readings {
		sample := row.hostSample
		if row.Latest != nil {
			sample, marked[row.Source] = *row.Latest, true
		} else if marked[row.Source] {
			continue
		}
		var values *struct {
			Main    bool        `json:"main"`
			Folders [][]*string `json:"folders"`
		}
		if json.Unmarshal(sample.Values, &values) != nil || values == nil {
			values = nil
		}
		switch row.Kind {
		case "memory":
			// The newest sample counts, also when it has no values: the memory then cannot be read.
			if at := controllerUTC(sample.At); row.Latest != nil || !at.Before(memorySeen) {
				memorySeen, h.MemoryAt = at, time.Time{}
				if values != nil {
					h.MemoryAt = at
				}
			}
		case "disk":
			if values != nil && !known[row.Source] {
				d := hostDisk(values.Main, values.Folders)
				d.Key = row.Source
				d.Windows = d.Windows || strings.HasPrefix(d.Key, "windows:")
				stored[row.Source] = d
			}
		}
	}
	for _, key := range slices.Sorted(maps.Keys(stored)) {
		h.Disks = append(h.Disks, stored[key])
	}
	for _, l := range r.Levels {
		p := HostProblem{Source: l.Source, Reason: Plain(l.Reason), Critical: l.Level == "critical"}
		h.Levels = append(h.Levels, p)
	}
	for _, held := range r.Holds.Held {
		if len(held) == 2 {
			h.Holds = append(h.Holds, HostProblem{Source: held[0], Reason: Plain(held[1]), Critical: true})
		}
	}
	for _, name := range []string{"series", "current_readings", "current_folders", "current_levels", "current_holds", "gap_teams"} {
		h.LeftOut = h.LeftOut || r.LeftOut[name] > 0
	}
	var newest, restart int64
	for _, g := range r.Gaps {
		if g.ID > newest {
			newest = g.ID
			h.Away = &TimeAway{Kind: g.Kind, From: controllerUTC(g.From), To: controllerUTC(g.To)}
		}
		if g.Kind == "computer" {
			restart = max(restart, g.ID)
		}
	}
	var teams []int64
	for _, t := range r.Teams {
		if t.Gap == restart && restart > 0 && t.Needs != nil && *t.Needs {
			teams = append(teams, t.Preset)
		}
	}
	return h, teams
}

// hostDisk names the folders of a disk. A folder without a known path is told by its role.
func hostDisk(main bool, folders [][]*string) HostDisk {
	d := HostDisk{Main: main, System: len(folders) > 0}
	for _, f := range folders {
		if len(f) != 2 || f[0] == nil {
			continue
		}
		role, name := *f[0], strings.ReplaceAll(*f[0], "_", " ")
		if f[1] != nil && *f[1] != "" {
			name = *f[1]
		}
		d.Folders = append(d.Folders, Plain(name))
		d.Windows = d.Windows || role == "windows_drive"
		d.System = d.System && role == "system"
	}
	return d
}
