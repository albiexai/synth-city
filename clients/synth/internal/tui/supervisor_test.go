package tui

import (
	"context"
	"errors"
	"fmt"
	"io"
	"strings"
	"testing"
	"time"

	"github.com/charmbracelet/x/ansi"

	"synth.local/client/internal/agentterm"
	"synth.local/client/internal/factory"
)

type supervisorScript struct {
	*script
	observation factory.SupervisorObservation
	err         error
	team        int64
	ctx         context.Context
}

func (r *supervisorScript) Supervisor(ctx context.Context, team int64) (factory.SupervisorObservation, error) {
	r.ctx, r.team = ctx, team
	return r.observation, r.err
}

func supervisorModel(t *testing.T) (*model, *supervisorScript) {
	t.Helper()
	t.Setenv("NO_COLOR", "1")
	m, script := testModel(t, 0)
	r := &supervisorScript{script: script}
	m.client, m.width, m.height = r, 100, 20
	return m, r
}

func TestSupervisorDeadlineAndControllerFinding(t *testing.T) {
	m, r := supervisorModel(t)
	due := epoch.Add(13 * time.Minute)
	r.observation = factory.SupervisorObservation{
		Status: "healthy", ActorID: 8, ActorName: "Observer", CheckedAt: epoch.Add(-7 * time.Minute),
		NextCheckAt: due, GraceSeconds: 30, Note: "Reviewed the queue",
	}
	m.receiveSupervisor(m.openSupervisor(factory.Team{ID: 9, Name: "Infra"})().(supervisorResult), epoch)
	view := render(m.screen(epoch))
	for _, want := range []string{"Infra (#9)", "Healthy", "Actor: Observer #8 · Binding version: not reported", "Last check-in: 7 min ago", "Next check due: in 13 min", due.Local().Format("2006-01-02 15:04:05 -0700"), "Grace period: 30 s", "Last report", "Reviewed the queue", "No managed console"} {
		if !strings.Contains(view, want) {
			t.Fatalf("missing %q:\n%s", want, view)
		}
	}
	if r.team != 9 || strings.Contains(view, "overdue") {
		t.Fatal("wrong scope or invented finding")
	}
	// Crossing the promise changes the clock label, not a received healthy status.
	view = render(m.screen(due))
	if !strings.Contains(view, "Next check due: now") || !strings.Contains(view, "Healthy") || strings.Contains(view, "overdue") {
		t.Fatal(view)
	}
	// The controller can suppress attention while the team is quiet. Even past
	// the grace boundary the client must not promote the cached late state.
	r.observation.Status = "late"
	m.receiveSupervisor(m.supervisorKey("r")().(supervisorResult), due)
	boundary := due.Add(30 * time.Second)
	view = render(m.screen(boundary))
	if !strings.Contains(view, "Check-in: Late") || !strings.Contains(view, "Next check due: 30 s ago") || strings.Contains(view, "overdue") || strings.Contains(view, "Missed check-in") {
		t.Fatal(view)
	}
	r.observation.Status, r.observation.Overdue = "absent", true
	m.receiveSupervisor(m.supervisorKey("r")().(supervisorResult), boundary)
	view = render(m.screen(boundary))
	if !strings.Contains(view, "Missed check-in · grace expired now") || !strings.Contains(view, "Supervisor check-in overdue") || !strings.Contains(view, "Reviewed the queue") || !strings.Contains(view, "Last check-in: 20 min ago") {
		t.Fatal(view)
	}
	view = render(m.screen(boundary.Add(45*time.Minute + 51*time.Second)))
	if !strings.Contains(view, "Missed check-in · grace expired 46 min ago") {
		t.Fatal(view)
	}
	view = render(m.screen(boundary.Add(-time.Minute)))
	if !strings.Contains(view, "Missed check-in") || strings.Contains(view, "grace expired") {
		t.Fatal(view)
	}
}

func TestSupervisorUnboundIsNotMissingCheckIn(t *testing.T) {
	m, r := supervisorModel(t)
	zero := int64(0)
	r.observation = factory.SupervisorObservation{Status: "none", BindingVersion: &zero}
	m.receiveSupervisor(m.openSupervisor(factory.Team{ID: 9})().(supervisorResult), epoch)
	view := render(m.screen(epoch))
	if !strings.Contains(view, "No binding") || !strings.Contains(view, "Actor: not bound · Binding version: 0") || strings.Contains(view, "No check-in recorded") {
		t.Fatal(view)
	}
	r.observation = factory.SupervisorObservation{Status: "absent", ActorID: 7, GraceSeconds: 120}
	m.receiveSupervisor(m.supervisorKey("r")().(supervisorResult), epoch)
	view = render(m.screen(epoch))
	for _, want := range []string{"No check-in recorded", "Actor: #7", "Binding version: not reported", "Last check-in: not reported", "Next check due: not reported"} {
		if !strings.Contains(view, want) {
			t.Fatalf("missing %q:\n%s", want, view)
		}
	}
	if strings.Contains(view, "No binding") || strings.Contains(view, "overdue") {
		t.Fatal(view)
	}
	r.observation.CheckedAt = epoch
	m.receiveSupervisor(m.supervisorKey("r")().(supervisorResult), epoch)
	view = render(m.screen(epoch))
	if !strings.Contains(view, "No next check-in reported") || strings.Contains(view, "No check-in recorded") || strings.Contains(view, "Missed check-in") {
		t.Fatal(view)
	}
}

func TestSupervisorRetainsLastGoodAndDistinguishesReadFailures(t *testing.T) {
	m, r := supervisorModel(t)
	r.err = fmt.Errorf("%w: secret response body", factory.ErrSupervisorAuth)
	m.receiveSupervisor(m.openSupervisor(factory.Team{ID: 4})().(supervisorResult), epoch)
	view := render(m.screen(epoch))
	if !strings.Contains(view, "Authentication required") || strings.Contains(view, "secret") || strings.Contains(view, "Stale") || strings.Contains(view, "No binding") {
		t.Fatal(view)
	}
	r.observation = factory.SupervisorObservation{Status: "healthy", Note: "Last good snapshot"}
	r.err = nil
	m.receiveSupervisor(m.supervisorKey("r")().(supervisorResult), epoch)
	now := epoch.Add(2 * time.Minute)
	for _, tc := range []struct {
		err  error
		want string
	}{
		{factory.ErrUnavailable, "Disconnected"},
		{factory.ErrSchema, "Incompatible Supervisor observation"},
		{factory.ErrSupervisorAuth, "Authentication required"},
	} {
		r.err, r.observation.Note = tc.err, "failed read"
		m.receiveSupervisor(m.supervisorKey("r")().(supervisorResult), now)
		view = render(m.screen(now))
		if !strings.Contains(view, tc.want) || !strings.Contains(view, "Stale · last successful read: 2 min ago") || !strings.Contains(view, epoch.Local().Format("2006-01-02 15:04:05 -0700")) || !strings.Contains(view, "Last good snapshot") || strings.Contains(view, "failed read") {
			t.Fatal(view)
		}
	}
	r.err, r.observation.Note = nil, "New snapshot"
	m.receiveSupervisor(m.supervisorKey("r")().(supervisorResult), now)
	view = render(m.screen(now))
	if !strings.Contains(view, "New snapshot") || strings.Contains(view, "Stale") || strings.Contains(view, "Last good snapshot") {
		t.Fatal(view)
	}
}

func TestSupervisorPollCloseAndStaleResults(t *testing.T) {
	m, r := supervisorModel(t)
	if m.openSupervisor(factory.Team{}) != nil || m.supervisor != nil {
		t.Fatal("read without a team")
	}
	r.observation = factory.SupervisorObservation{Status: "healthy", Note: "team one"}
	late := m.openSupervisor(factory.Team{ID: 1})().(supervisorResult)
	if m.supervisorKey("r") != nil || !m.supervisor.due.IsZero() {
		t.Fatal("queued an overlapping read")
	}
	m.supervisorKey("esc")
	if !errors.Is(r.ctx.Err(), context.Canceled) || m.supervisor != nil || m.readSupervisor() != nil {
		t.Fatal("closed panel retained a read")
	}
	m.receiveSupervisor(late, epoch)
	r.observation.Note = "team two"
	current := m.openSupervisor(factory.Team{ID: 2})().(supervisorResult)
	m.receiveSupervisor(late, epoch)
	if r.ctx.Err() != nil || m.supervisorKey("r") != nil || !m.supervisor.lastGood.IsZero() {
		t.Fatal("old team response interrupted the current read")
	}
	m.receiveSupervisor(current, epoch)
	if !m.supervisor.due.Equal(epoch.Add(m.interval)) {
		t.Fatal("wrong refresh deadline:", m.supervisor.due)
	}
	m.frozen = true
	r.observation.Note = "frozen manual read"
	manual := m.supervisorKey("r")().(supervisorResult)
	m.receiveSupervisor(current, epoch)
	if r.ctx.Err() != nil {
		t.Fatal("replayed result cancelled the newer request")
	}
	m.receiveSupervisor(manual, epoch)
	view := render(m.screen(epoch))
	if !m.supervisor.due.IsZero() || !strings.Contains(view, "frozen manual read") || !strings.Contains(view, "Polling frozen") || strings.Contains(view, "team one") {
		t.Fatal(view)
	}
}

func TestSupervisorScrollResizeAndReadOnlyKeys(t *testing.T) {
	m, r := supervisorModel(t)
	m.width, m.height = 30, 7
	r.observation = factory.SupervisorObservation{
		Status: "healthy", ActorID: 1, ActorName: "Actor\x1b[2Jname", CheckedAt: epoch, NextCheckAt: epoch.Add(time.Minute), GraceSeconds: 60,
		Note: "\x1b]52;c;private\a\u202e" + strings.Repeat("walk the queue 界 ", 12) + "report-end",
	}
	m.receiveSupervisor(m.openSupervisor(factory.Team{ID: 4, Name: "team\nname\x1b[2J"})().(supervisorResult), epoch)
	for _, key := range []string{"enter", "w", "m", "l", "i", "o", "y", "v", "n", "t", "a", "/"} {
		if m.key(key, epoch) != nil || m.supervisor == nil || m.agents != nil || m.inbox != nil || m.inspect != nil {
			t.Fatalf("%q escaped read-only panel", key)
		}
	}
	frame := func() string {
		t.Helper()
		view := render(m.screen(epoch))
		lines := strings.Split(view, "\n")
		if len(lines) != m.height || strings.ContainsAny(view, "\x1b\a\u202e") || strings.Contains(view, "private") {
			t.Fatalf("unsafe or wrong-sized frame:\n%s", view)
		}
		for _, line := range lines {
			if ansi.StringWidth(line) > m.width {
				t.Fatalf("row wider than %d: %q", m.width, line)
			}
		}
		return view
	}
	if v := frame(); strings.Contains(v, "report-end") || !strings.Contains(v, "team name") {
		t.Fatal(v)
	}
	m.supervisorKey("end")
	if v := frame(); !strings.Contains(v, "report-end") {
		t.Fatal(v)
	}
	// Widening while scrolled to the bottom must not strand the viewport below its content.
	m.width, m.height = 100, 20
	if v := frame(); !strings.Contains(v, "Actorname #1") || !strings.Contains(v, "Last report") || !strings.Contains(v, "report-end") {
		t.Fatal(v)
	}
	m.supervisorKey("home")
	m.width, m.height = 1, 1
	frame()
}

type openedTerminal struct {
	id     int64
	typing bool
}

// consoleScript adds the managed consoles to a Supervisor script. Its terminals open nowhere.
type consoleScript struct {
	*supervisorScript
	sessions   []factory.SupervisorSession
	waiting    map[int64]factory.SupervisorSession
	listErr    error
	detailErr  error
	opened     []openedTerminal
	detailRead int
}

func (r *consoleScript) SupervisorSessions(context.Context) ([]factory.SupervisorSession, error) {
	return r.sessions, r.listErr
}

func (r *consoleScript) SupervisorSession(_ context.Context, id int64) (factory.SupervisorSession, error) {
	r.detailRead++
	if w, ok := r.waiting[id]; ok {
		return w, r.detailErr
	}
	return factory.SupervisorSession{ID: id}, r.detailErr
}

func (r *consoleScript) OpenSupervisorTerminal(_ context.Context, id int64, typing bool) (agentterm.Stream, error) {
	r.opened = append(r.opened, openedTerminal{id, typing})
	return nil, errors.New("no terminal in this test")
}

func consoleModel(t *testing.T, sessions ...factory.SupervisorSession) (*model, *consoleScript) {
	t.Helper()
	local := time.Local
	time.Local = time.UTC // goldens hold local times
	t.Cleanup(func() { time.Local = local })
	m, base := supervisorModel(t)
	r := &consoleScript{supervisorScript: base, sessions: sessions, waiting: map[int64]factory.SupervisorSession{}}
	r.observation = factory.SupervisorObservation{Status: "none"}
	m.client = r
	m.receiveSupervisor(m.openSupervisor(factory.Team{ID: 3, Name: "Core"})().(supervisorResult), epoch)
	return m, r
}

func console(id int64, role string) factory.SupervisorSession {
	return factory.SupervisorSession{ID: id, PresetID: 3, State: "running", Role: role, Provider: "claude-code", Model: "sonnet"}
}

func TestSupervisorConsolesListOwnFirstForThisTeamOnly(t *testing.T) {
	other, ended := console(9, "type"), console(10, "type")
	other.PresetID, ended.State = 4, "stopped"
	m, r := consoleModel(t, console(8, "watch"), other, ended, console(7, "type"))
	if got := m.supervisor.sessions; len(got) != 2 || got[0].ID != 7 || got[1].ID != 8 {
		t.Fatalf("consoles: %+v", got)
	}
	view := render(m.screen(epoch))
	if strings.Contains(view, "No managed console") || strings.Index(view, "Console #7") > strings.Index(view, "Console #8") || strings.Contains(view, "#9") || strings.Contains(view, "#10") {
		t.Fatal(view)
	}
	assertGolden(t, "supervisor_own_running", view)
	if r.detailRead != 2 {
		t.Fatalf("detail reads: %d", r.detailRead)
	}
}

func TestSupervisorWatchAndTypeDialTheOwnConsole(t *testing.T) {
	m, r := consoleModel(t, console(8, "watch"), console(7, "type"))
	for key, want := range map[string]bool{"w": false, "t": true} {
		if m.supervisorKey(key) == nil {
			t.Fatalf("%s opened nothing", key)
		}
		if _, err := m.supervisor.dial(t.Context()); err == nil || len(r.opened) == 0 {
			t.Fatal("the terminal did not dial the controller")
		}
		if got := r.opened[len(r.opened)-1]; got != (openedTerminal{7, want}) {
			t.Fatalf("%s dialled %+v", key, got)
		}
	}
	if !strings.Contains(render(m.screen(epoch)), "w watch  t type") {
		t.Fatal("help line lacks the new keys")
	}
}

func TestSupervisorWatcherCannotType(t *testing.T) {
	m, r := consoleModel(t, console(8, "watch"))
	m.supervisor.dial = nil
	if m.supervisorKey("t") != nil || m.supervisor.dial != nil || len(r.opened) != 0 {
		t.Fatal("a watcher's t opened a terminal")
	}
	view := render(m.screen(epoch))
	if !strings.Contains(view, "Watch only · only the Supervisor's owner can type") || strings.Contains(view, "t type") || !strings.Contains(view, "w watch") {
		t.Fatal(view)
	}
	assertGolden(t, "supervisor_watch_only", view)
	if m.supervisorKey("w") == nil || m.supervisor.notice != "" {
		t.Fatal("a watcher cannot watch")
	}
}

func TestSupervisorKeysWithoutAConsoleOpenNothing(t *testing.T) {
	m, _ := consoleModel(t)
	for _, key := range []string{"w", "t"} {
		if m.supervisorKey(key) != nil || m.supervisor.dial != nil || m.supervisor.notice != "" {
			t.Fatalf("%s did something without a console: %q", key, m.supervisor.notice)
		}
	}
}

// Without sign-in the controller lists no consoles. The screen and its keys are then what they were before consoles.
func TestSupervisorWithoutConsolesIsUnchanged(t *testing.T) {
	local := time.Local
	time.Local = time.UTC
	t.Cleanup(func() { time.Local = local })
	screens := make([]string, 2)
	for i, withConsoles := range []bool{false, true} {
		m, base := supervisorModel(t)
		base.observation = factory.SupervisorObservation{Status: "healthy", ActorID: 8, ActorName: "Observer", CheckedAt: epoch.Add(-time.Minute), NextCheckAt: epoch.Add(time.Minute), GraceSeconds: 30, Note: "Reviewed"}
		if withConsoles { // the real client: it implements the console reads and returns none
			m.client = &consoleScript{supervisorScript: base}
		}
		m.receiveSupervisor(m.openSupervisor(factory.Team{ID: 3, Name: "Core"})().(supervisorResult), epoch)
		for _, key := range []string{"w", "t"} {
			if m.supervisorKey(key) != nil {
				t.Fatalf("%s opened a terminal", key)
			}
		}
		screens[i] = render(m.screen(epoch))
	}
	if screens[0] != screens[1] || !strings.Contains(screens[0], "No managed console") || strings.Contains(screens[0], "w watch") {
		t.Fatalf("the screen changed:\n%s\n---\n%s", screens[0], screens[1])
	}
}

func TestSupervisorShowsWaitingForInput(t *testing.T) {
	m, r := consoleModel(t, console(7, "type"))
	r.waiting[7] = factory.SupervisorSession{ID: 7, WaitingReason: "approval needed", WaitingSince: epoch.Add(-4 * time.Minute)}
	m.receiveSupervisor(m.supervisorKey("r")().(supervisorResult), epoch)
	view := render(m.screen(epoch))
	if !strings.Contains(view, "Waiting for input · approval needed · since 4 min ago") {
		t.Fatal(view)
	}
	assertGolden(t, "supervisor_waiting_input", view)
	r.detailErr = errors.New("detail failed")
	m.receiveSupervisor(m.supervisorKey("r")().(supervisorResult), epoch)
	if view = render(m.screen(epoch)); !strings.Contains(view, "Console #7") || strings.Contains(view, "Waiting for input") {
		t.Fatal("a failed detail read changed the console row:\n" + view)
	}
}

func TestSupervisorTerminalEndingsSayWhy(t *testing.T) {
	for _, tc := range []struct {
		name string
		err  error
		want string // empty: the screen says nothing
	}{
		{"detached with Ctrl-]", nil, ""},
		{"ended normally", io.EOF, ""},
		{"writer busy", factory.ErrWriterBusy, "Someone else is typing (another window or a paste)"},
		{"writer lost", factory.ErrWriterLost, "Someone else took over typing"},
		{"signed out while typing", factory.ErrSignInNeeded, "Sign in needed"},
		{"console gone", factory.ErrPaneGone, "The Supervisor terminal has ended"},
		{"not allowed", factory.ErrNotAllowed, "Not allowed"},
		{"connection lost", factory.ErrDisconnected, "Disconnected from the Supervisor terminal"},
		{"unknown failure", errors.New("boom\x1b[31m"), "Terminal ended · boom"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			m, _ := consoleModel(t, console(7, "type"))
			panel := m.supervisor
			m.receiveSupervisor(supervisorResult{panel: panel, detached: true, err: tc.err}, epoch)
			view := render(m.screen(epoch))
			if tc.want == "" && panel.notice != "" || !strings.Contains(view, tc.want) || strings.ContainsRune(view, 0x1b) {
				t.Fatalf("notice %q:\n%s", panel.notice, view)
			}
			if !panel.due.Equal(epoch) {
				t.Fatal("the screen did not schedule a read after the terminal ended")
			}
			if tc.name == "writer busy" {
				assertGolden(t, "supervisor_writer_busy", view)
			}
			if m.supervisorKey("down"); panel.notice != "" {
				t.Fatal("the notice stayed after the next key")
			}
		})
	}
	m, _ := consoleModel(t, console(7, "type"))
	old := m.supervisor
	m.closeSupervisor()
	m.supervisor = &supervisorPanel{team: factory.Team{ID: 3}}
	m.receiveSupervisor(supervisorResult{panel: old, detached: true, err: factory.ErrWriterLost}, epoch)
	if m.supervisor.notice != "" {
		t.Fatal("a closed screen's terminal changed the new screen")
	}
}

func TestSupervisorConsolesAreClearedWhenTheReadFails(t *testing.T) {
	m, r := consoleModel(t, console(7, "type"))
	r.listErr = fmt.Errorf("%w: expired", factory.ErrSignInNeeded)
	m.receiveSupervisor(m.supervisorKey("r")().(supervisorResult), epoch)
	view := render(m.screen(epoch))
	if len(m.supervisor.sessions) != 0 || !strings.Contains(view, "Sign in needed") || strings.Contains(view, "Console #7") || strings.Contains(view, "t type") {
		t.Fatal("a stale role stayed:\n" + view)
	}
	if m.supervisorKey("t") != nil || len(r.opened) != 0 {
		t.Fatal("typing opened without a current role")
	}
	r.listErr = factory.ErrUnavailable
	m.receiveSupervisor(m.supervisorKey("r")().(supervisorResult), epoch)
	if view = render(m.screen(epoch)); !strings.Contains(view, "Managed console unavailable") || strings.Contains(view, "Sign in needed") {
		t.Fatal(view)
	}
}
