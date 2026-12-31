package tui

import (
	"context"
	"errors"
	"slices"
	"strings"
	"time"

	tea "charm.land/bubbletea/v2"
	"charm.land/lipgloss/v2"

	"synth.local/client/internal/factory"
)

// The Host section of the Overview, for admins. It never says "healthy" unless the whole report is current.

// hostReader is the part of the client that reads the host report. A client without it shows no Host section.
type hostReader interface {
	Host(context.Context) (factory.Host, error)
}

const (
	hostStale   = 150 * time.Second // the controller's own limit for a reading
	hostPace    = time.Minute
	hostUnknown = "The state of the host is not known"
)

type hostResult struct {
	panel *overviewPanel
	data  factory.Host
	err   error
	sent  time.Time
}

// readHost follows an Overview refresh, at most once a minute. A member, a controller without the report and an
// unbounded report are not read again by themselves. A failed read is.
func (m *model) readHost(now time.Time) tea.Cmd {
	p := m.overview
	if p == nil || m.hoster == nil || p.hostCancel != nil {
		return nil
	}
	if !p.hostTried.IsZero() && (now.Sub(p.hostTried) < hostPace || p.host != nil && !p.host.Bounded ||
		errors.Is(p.hostErr, factory.ErrHostHidden) || errors.Is(p.hostErr, factory.ErrHostMissing)) {
		return nil
	}
	ctx, cancel := context.WithCancel(m.ctx)
	p.hostCancel, p.hostTried = cancel, now
	client := m.hoster
	return func() tea.Msg {
		data, err := client.Host(ctx)
		return hostResult{p, data, err, now}
	}
}

func (m *model) receiveHost(msg hostResult) {
	p := m.overview
	if p == nil || p != msg.panel || p.hostCancel == nil {
		return
	}
	p.hostCancel()
	p.hostCancel, p.hostErr = nil, msg.err
	switch {
	case msg.err == nil:
		// A folder that the controller cannot see has no disk key. Its folder tells it apart, as on Android.
		for i, d := range msg.data.Disks {
			if d.Key == "" && len(d.Folders) > 0 {
				msg.data.Disks[i].Key = "folder:" + d.Folders[0]
			}
		}
		p.host, p.hostSent = &msg.data, msg.sent
	case errors.Is(msg.err, factory.ErrHostHidden), errors.Is(msg.err, factory.ErrHostMissing):
		p.host = nil
	}
}

type hostLine struct {
	text  string
	style lipgloss.Style
}

// memorySample says if the memory was read, and how old its sample was when the report was sent.
func memorySample(h *factory.Host) (bool, time.Duration) {
	var age time.Duration
	if !h.MemoryAt.IsZero() && !h.SentAt.IsZero() {
		age = h.SentAt.Sub(h.MemoryAt)
	}
	if h.MemoryAt.IsZero() || age >= hostStale {
		return false, 0
	}
	return true, max(age, 0) // a sample of a later time has no age
}

func hostLines(o *overviewPanel, now time.Time) []hostLine {
	one := func(text string, style lipgloss.Style) []hostLine { return []hostLine{{text, style}} }
	switch {
	case errors.Is(o.hostErr, factory.ErrHostMissing):
		return one("This controller does not report the host. Update it to v4.8.", quiet)
	case errors.Is(o.hostErr, factory.ErrHostHidden),
		o.host == nil && errors.Is(o.hostErr, factory.ErrHostUnconfirmed): // nobody has shown that this is an admin
		return nil
	case o.hostErr != nil:
		return one("The host state could not be read.", alert)
	case o.host == nil:
		return nil
	}
	h := o.host
	// As on Android, the age of the memory sample counts on. The wall clock also counts a sleep of the computer,
	// and a clock that was set back proves no age.
	memory, sampled := memorySample(h)
	age := now.Round(0).Sub(o.hostSent.Round(0))
	if age < 0 || age+sampled >= hostStale {
		return one(hostUnknown, alert)
	}
	var lines []hostLine
	add := func(style lipgloss.Style, text string) { lines = append(lines, hostLine{text, style}) }
	if h.Restoring {
		add(alert, "The factory reads the host after a start. New work waits.")
	}
	if !h.Current || !h.Bounded || h.SentAt.IsZero() {
		add(alert, hostUnknown)
	}
	names := diskNames(h.Disks)
	for _, d := range h.Disks {
		if d.Current && d.Unreadable {
			add(alert, names[d.Key]+" cannot be read")
		}
	}
	of := func(p factory.HostProblem) func(factory.HostProblem) bool {
		return func(other factory.HostProblem) bool { return other.Source == p.Source && other.Reason == p.Reason }
	}
	// A level has the words. A hold adds that it holds new work, and a hold without a level is critical.
	for _, p := range h.Levels {
		switch {
		case slices.ContainsFunc(h.Holds, of(p)):
			add(danger, problemText(p, names)+" (holds new work)")
		case p.Critical:
			add(danger, problemText(p, names))
		default:
			add(alert, problemText(p, names))
		}
	}
	for _, p := range h.Holds {
		if !slices.ContainsFunc(h.Levels, of(p)) {
			add(danger, problemText(p, names)+" (holds new work)")
		}
	}
	if !memory {
		add(alert, "Memory cannot be read")
	}
	if h.LeftOut {
		add(alert, "The report left some disks, folders, levels or teams out.")
	}
	if len(lines) == 0 {
		add(ready, "Host healthy")
	}
	if a := h.Away; a != nil {
		from, to := a.From.UTC(), a.To.UTC()
		end := to.Format("2006-01-02 15:04")
		if to.Format(time.DateOnly) == from.Format(time.DateOnly) {
			end = to.Format("15:04") // a narrow screen then does not split the second date
		}
		text := "Last away: " + from.Format("2006-01-02 15:04") + " to " + end + " UTC."
		switch a.Kind {
		case "computer":
			text += " The computer restarted."
		case "sleep":
			text += " The computer slept."
		case "controller":
			text += " The controller did not run."
		}
		add(quiet, text)
	}
	if len(h.NotStarted) > 0 {
		add(alert, "Not started yet: "+strings.Join(h.NotStarted, ", "))
	}
	return lines
}

var (
	hostCritical = map[string]string{"free_space": "is almost full", "free_files": "has almost no file space left",
		"read_only": "is read-only", "growth": "will be full soon"}
	hostWarning = map[string]string{"free_space": "is low on space", "free_files": "is low on file space",
		"growth": "fills unusually fast"}
)

func problemText(p factory.HostProblem, names map[string]string) string {
	switch p.Reason {
	case "memory":
		return "Memory is low"
	case "swap":
		return "Swap use is high"
	}
	name := names[p.Source]
	if name == "" {
		name = "A disk"
	}
	words := hostWarning
	if p.Critical {
		words = hostCritical
	}
	if text, ok := words[p.Reason]; ok {
		return name + " " + text
	}
	return name + " has a problem"
}

// diskNames names each disk. Disks of one name also show their folders.
func diskNames(disks []factory.HostDisk) map[string]string {
	names, count := map[string]string{}, map[string]int{}
	for _, d := range disks {
		name := "A disk"
		switch {
		case d.Windows:
			name = "Windows drive"
		case d.Main:
			name = "Main disk"
		case d.System:
			name = "Temporary files"
		case len(d.Folders) > 0:
			name = d.Folders[0]
		}
		names[d.Key] = name
		count[name]++
	}
	for _, d := range disks {
		if count[names[d.Key]] > 1 && len(d.Folders) > 0 {
			names[d.Key] += " (" + strings.Join(d.Folders, ", ") + ")"
		}
	}
	return names
}
