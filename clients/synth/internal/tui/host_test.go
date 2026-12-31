package tui

import (
	"context"
	"errors"
	"strings"
	"testing"
	"time"

	tea "charm.land/bubbletea/v2"

	"synth.local/client/internal/factory"
)

// hostScript is the Overview test client with a host report.
type hostScript struct {
	*overviewScript
	host      factory.Host
	hostErr   error
	hostReads int
}

func (s *hostScript) Host(context.Context) (factory.Host, error) {
	s.hostReads++
	return s.host, s.hostErr
}

func healthyHost() factory.Host {
	return factory.Host{SentAt: epoch, Bounded: true, Current: true, MemoryAt: epoch,
		Disks: []factory.HostDisk{{Key: "a", Main: true, Current: true, Folders: []string{"/srv/data"}}}}
}

func newHostModel(t *testing.T, host factory.Host) (*model, *hostScript) {
	t.Helper()
	m, c := newOverviewModel(t, 12*time.Second)
	s := &hostScript{overviewScript: c, host: host}
	m.hoster = s
	return m, s
}

// readAll runs one refresh: the counts, the campaigns, and the host read that follows when it is due.
func readAll(t *testing.T, m *model, cmd tea.Cmd, now time.Time) {
	t.Helper()
	msg, ok := cmd().(overviewResult)
	if !ok {
		t.Fatal("the read is not an Overview read")
	}
	next := m.receiveOverview(msg, now)
	if next == nil {
		return
	}
	if host := m.receiveOverviewCampaigns(next().(overviewCampaignsResult), now); host != nil {
		m.receiveHost(host().(hostResult))
	}
}

// hostView is the Host section as one line per screen line, without the indent.
func hostView(m *model, now time.Time) string {
	var out []string
	for _, line := range hostLines(m.overview, now) {
		out = append(out, line.text)
	}
	return strings.Join(out, "\n")
}

func openedHost(t *testing.T, host factory.Host) string {
	t.Helper()
	m, _ := newHostModel(t, host)
	readAll(t, m, m.key("H", epoch), epoch)
	return hostView(m, epoch)
}

func TestHostIsHealthyOnlyWithACompleteCurrentReport(t *testing.T) {
	if got := openedHost(t, healthyHost()); got != "Host healthy" {
		t.Fatalf("got %q", got)
	}
	unknown := "The state of the host is not known"
	for name, tc := range map[string]struct {
		change func(*factory.Host)
		want   string
	}{
		"no server date":     {func(h *factory.Host) { h.SentAt = time.Time{} }, unknown},
		"unbounded report":   {func(h *factory.Host) { h.Bounded = false }, unknown},
		"no current reading": {func(h *factory.Host) { h.Current = false }, unknown},
		"after a start": {func(h *factory.Host) { h.Restoring = true },
			"The factory reads the host after a start. New work waits."},
		"after a start, before a reading": {func(h *factory.Host) { h.Restoring, h.Current = true, false },
			"The factory reads the host after a start. New work waits.\n" + unknown},
		"a memory sample of a later time": {func(h *factory.Host) { h.MemoryAt = epoch.Add(time.Hour) }, "Host healthy"},
		"left out": {func(h *factory.Host) { h.LeftOut = true },
			"The report left some disks, folders, levels or teams out."},
		"no memory sample": {func(h *factory.Host) { h.MemoryAt = time.Time{} }, "Memory cannot be read"},
		"old memory sample": {func(h *factory.Host) { h.MemoryAt = epoch.Add(-150 * time.Second) },
			"Memory cannot be read"},
		"unreadable disk": {func(h *factory.Host) { h.Disks[0].Unreadable = true }, "Main disk cannot be read"},
	} {
		h := healthyHost()
		tc.change(&h)
		if got := openedHost(t, h); got != tc.want {
			t.Errorf("%s: got %q, want %q", name, got, tc.want)
		}
	}
}

func TestHostWordsEachProblemOnItsOwnLine(t *testing.T) {
	h := healthyHost()
	h.Disks = []factory.HostDisk{{Key: "a", Main: true, Current: true}, {Key: "w", Windows: true, Current: true},
		{Key: "t", System: true, Current: true}, {Key: "p", Current: true, Folders: []string{"/srv/work"}}}
	h.Holds = []factory.HostProblem{{Source: "a", Reason: "free_space", Critical: true},
		{Source: "memory", Reason: "memory", Critical: true}}
	h.Levels = []factory.HostProblem{{Source: "a", Reason: "free_space", Critical: true},
		{Source: "a", Reason: "free_files", Critical: true}, {Source: "w", Reason: "read_only", Critical: true},
		{Source: "t", Reason: "growth", Critical: true}, {Source: "p", Reason: "free_space"},
		{Source: "p", Reason: "free_files"}, {Source: "p", Reason: "growth"}, {Source: "swap", Reason: "swap"},
		{Source: "memory", Reason: "memory", Critical: true}, {Source: "gone", Reason: "later_reason"}}
	want := strings.Join([]string{
		"Main disk is almost full (holds new work)",
		"Main disk has almost no file space left",
		"Windows drive is read-only",
		"Temporary files will be full soon",
		"/srv/work is low on space",
		"/srv/work is low on file space",
		"/srv/work fills unusually fast",
		"Swap use is high",
		"Memory is low (holds new work)",
		"A disk has a problem",
	}, "\n")
	if got := openedHost(t, h); got != want {
		t.Fatalf("got:\n%s\nwant:\n%s", got, want)
	}
	h = healthyHost()
	h.Disks = []factory.HostDisk{{Key: "x", System: true, Current: true, Unreadable: true, Folders: []string{"/tmp"}},
		{Key: "y", System: true, Current: true, Unreadable: true, Folders: []string{"/var/tmp"}}}
	if got := openedHost(t, h); got != "Temporary files (/tmp) cannot be read\nTemporary files (/var/tmp) cannot be read" {
		t.Errorf("two disks of one name: %q", got)
	}
}

// A held disk has the words of its level. A hold without a level is critical.
func TestHostWordsAHeldDiskByItsLevel(t *testing.T) {
	h := healthyHost()
	h.Holds = []factory.HostProblem{{Source: "a", Reason: "free_space", Critical: true},
		{Source: "a", Reason: "free_files", Critical: true}}
	h.Levels = []factory.HostProblem{{Source: "a", Reason: "free_space"}}
	want := "Main disk is low on space (holds new work)\nMain disk has almost no file space left (holds new work)"
	if got := openedHost(t, h); got != want {
		t.Fatalf("got:\n%s", got)
	}
}

// As on Android, the age of the memory sample counts on: the report is old 150 seconds after the sample.
func TestHostIsOldByTheAgeOfItsSample(t *testing.T) {
	for sampled, old := range map[time.Duration]time.Duration{
		100 * time.Second: 50 * time.Second, -time.Hour: 150 * time.Second,
	} {
		h := healthyHost()
		h.MemoryAt = epoch.Add(-sampled)
		m, _ := newHostModel(t, h)
		readAll(t, m, m.key("H", epoch), epoch)
		if got := hostView(m, epoch.Add(old-time.Second)); got != "Host healthy" {
			t.Errorf("sample of %v, before %v: %q", sampled, old, got)
		}
		if got := hostView(m, epoch.Add(old)); got != "The state of the host is not known" {
			t.Errorf("sample of %v, at %v: %q", sampled, old, got)
		}
		m.overview.due, m.overview.counts = time.Time{}, nil // only the host report sets the next wake
		if m.schedule(epoch); !m.wakeAt.Equal(epoch.Add(old)) {
			t.Errorf("sample of %v: wakes after %v", sampled, m.wakeAt.Sub(epoch))
		}
	}
}

func TestHostShowsTheLastTimeAwayAndTheTeams(t *testing.T) {
	h := healthyHost()
	from := time.Date(2026, 12, 14, 8, 0, 0, 0, time.UTC)
	h.Away = &factory.TimeAway{Kind: "computer", From: from, To: from.Add(90 * time.Minute)}
	h.NotStarted = []string{"Clients", "Main"}
	away := "Last away: 2026-12-14 08:00 to 09:30 UTC. "
	want := "Host healthy\n" + away + "The computer restarted.\nNot started yet: Clients, Main"
	if got := openedHost(t, h); got != want {
		t.Fatalf("got %q", got)
	}
	h.NotStarted = nil
	for kind, words := range map[string]string{"sleep": "The computer slept.", "controller": "The controller did not run."} {
		h.Away.Kind = kind
		if got := openedHost(t, h); got != "Host healthy\n"+away+words {
			t.Errorf("%s: %q", kind, got)
		}
	}
	h.Away.To = from.Add(24 * time.Hour)
	if got := openedHost(t, h); !strings.Contains(got, "2026-12-14 08:00 to 2026-12-15 08:00 UTC.") {
		t.Errorf("a gap over two days: %q", got)
	}
}

func TestHostOldOrFailedReportShowsOneLine(t *testing.T) {
	h := healthyHost()
	h.NotStarted = []string{"Main"}
	h.Away = &factory.TimeAway{Kind: "sleep", From: epoch, To: epoch}
	m, c := newHostModel(t, h)
	readAll(t, m, m.key("H", epoch), epoch)
	unknown := "The state of the host is not known"
	for after, want := range map[time.Duration]bool{149 * time.Second: false, 150 * time.Second: true, -time.Second: true} {
		if got := hostView(m, epoch.Add(after)); (got == unknown) != want {
			t.Errorf("after %v: %q", after, got)
		}
	}
	c.hostErr = errors.New("offline")
	readAll(t, m, m.key("r", epoch), epoch)
	if got := hostView(m, epoch); got != "The host state could not be read." {
		t.Errorf("after a failed read: %q", got)
	}
	c.hostErr = factory.ErrHostUnconfirmed
	readAll(t, m, m.key("r", epoch), epoch)
	if got := hostView(m, epoch); got != "The host state could not be read." {
		t.Errorf("an admin whose role read failed: %q", got)
	}
}

func TestHostIsForAdminsAndSaysWhenTheControllerHasNoReport(t *testing.T) {
	for err, want := range map[error]struct {
		text  string
		reads int
	}{
		factory.ErrHostHidden:      {"", 1},
		factory.ErrHostUnconfirmed: {"", 2},
		factory.ErrHostMissing:     {"This controller does not report the host. Update it to v4.8.", 1},
	} {
		m, c := newHostModel(t, factory.Host{})
		c.hostErr = err
		readAll(t, m, m.key("H", epoch), epoch)
		if got := hostView(m, epoch); got != want.text {
			t.Errorf("%v: %q", err, got)
		}
		if view := show(m, epoch); want.text == "" && strings.Contains(view, "Host") {
			t.Errorf("%v: a Host section is shown:\n%s", err, view)
		}
		readAll(t, m, m.readOverview(), epoch.Add(5*time.Minute))
		if c.hostReads != want.reads {
			t.Errorf("%v: %d reads", err, c.hostReads)
		}
	}
}

func TestHostReadsABoundedReportAtMostOnceAMinute(t *testing.T) {
	m, c := newHostModel(t, healthyHost())
	readAll(t, m, m.key("H", epoch), epoch)
	for _, after := range []time.Duration{30 * time.Second, 59 * time.Second} {
		readAll(t, m, m.readOverview(), epoch.Add(after))
	}
	if c.hostReads != 1 {
		t.Fatalf("%d reads within a minute", c.hostReads)
	}
	readAll(t, m, m.readOverview(), epoch.Add(time.Minute))
	if c.hostReads != 2 {
		t.Fatalf("%d reads after a minute", c.hostReads)
	}
	readAll(t, m, m.key("r", epoch), epoch.Add(time.Minute+time.Second))
	if c.hostReads != 3 {
		t.Errorf("%d reads after r", c.hostReads)
	}
	unbounded := healthyHost()
	unbounded.Bounded = false
	m, c = newHostModel(t, unbounded)
	readAll(t, m, m.key("H", epoch), epoch)
	readAll(t, m, m.readOverview(), epoch.Add(time.Hour))
	if c.hostReads != 1 {
		t.Errorf("an unbounded report was read %d times", c.hostReads)
	}
}

// The controller sends no disk key for a folder that it cannot see.
func TestHostNamesEachFolderWithoutADiskKey(t *testing.T) {
	h := healthyHost()
	h.Disks = nil
	for _, d := range []factory.HostDisk{{Main: true, Folders: []string{"/srv/data"}}, {Folders: []string{"/srv/db"}},
		{Folders: []string{"/home/agent"}}, {System: true, Folders: []string{"/tmp"}},
		{System: true, Folders: []string{"/var/tmp"}}} {
		d.Current, d.Unreadable = true, true
		h.Disks = append(h.Disks, d)
	}
	want := strings.Join([]string{"Main disk cannot be read", "/srv/db cannot be read", "/home/agent cannot be read",
		"Temporary files (/tmp) cannot be read", "Temporary files (/var/tmp) cannot be read"}, "\n")
	if got := openedHost(t, h); got != want {
		t.Fatalf("got:\n%s", got)
	}
}

func TestHostReadsAgainAMinuteAfterAFailedFirstRead(t *testing.T) {
	for _, failure := range []error{errors.New("offline"), factory.ErrHostUnconfirmed} {
		m, c := newHostModel(t, healthyHost())
		c.hostErr = failure
		readAll(t, m, m.key("H", epoch), epoch)
		c.hostErr = nil
		readAll(t, m, m.readOverview(), epoch.Add(59*time.Second))
		if c.hostReads != 1 {
			t.Fatalf("%v: %d reads within a minute", failure, c.hostReads)
		}
		readAll(t, m, m.readOverview(), epoch.Add(time.Minute))
		if got := hostView(m, epoch.Add(time.Minute)); got != "Host healthy" {
			t.Errorf("%v: after a minute %q", failure, got)
		}
	}
}

// The user can change on the board. The report of an admin does not stay for the next user.
func TestHostForgetsTheReportOnReturnFromACount(t *testing.T) {
	h := healthyHost()
	h.Disks[0].Unreadable = true
	m, c := newHostModel(t, h)
	readAll(t, m, m.key("H", epoch), epoch)
	m.key("enter", epoch)
	c.hostErr = factory.ErrHostHidden // a member signed in
	back := m.key("esc", epoch)
	if view := show(m, epoch); m.overview == nil || strings.Contains(view, "Host") || strings.Contains(view, "Main disk") {
		t.Fatalf("on return:\n%s", view)
	}
	readAll(t, m, back, epoch)
	if got := hostView(m, epoch); got != "" || c.hostReads != 2 {
		t.Errorf("after %d reads: %q", c.hostReads, got)
	}
}

// A member has no Host section. The reason for waiting work is on the work item, for every role.
func TestEveryoneReadsWhyWorkWaits(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	const why = "The host is low on memory. New work waits."
	w := factory.Work{ID: 8, Title: "Build index", Category: "queued", Waiting: why}
	view := render(screen{Width: 40, Height: 20, Items: []factory.Work{w}, Selected: 8, Detail: &w, Inspect: true})
	if !strings.Contains(strings.Join(strings.Fields(view), " "), why) {
		t.Errorf("the reason is not shown:\n%s", view)
	}
}

func TestHostGoldens(t *testing.T) {
	h := healthyHost()
	h.Holds = []factory.HostProblem{{Source: "a", Reason: "free_space", Critical: true}}
	h.Away = &factory.TimeAway{Kind: "computer", From: time.Date(2026, 12, 14, 8, 0, 0, 0, time.UTC),
		To: time.Date(2026, 12, 14, 9, 30, 0, 0, time.UTC)}
	h.NotStarted = []string{"Clients", "Main"}
	for name, size := range map[string][2]int{"overview_host": {80, 30}, "overview_host_narrow": {40, 16}} {
		m, _ := newHostModel(t, h)
		m.width, m.height = size[0], size[1]
		readAll(t, m, m.key("H", epoch), epoch)
		assertGolden(t, name, show(m, epoch))
	}
}
