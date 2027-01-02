package tui

import (
	"context"
	"errors"
	"fmt"
	"io"
	"slices"
	"strings"
	"testing"
	"time"

	tea "charm.land/bubbletea/v2"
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
	for _, want := range []string{"Infra (#9)", "Healthy", aligned("Actor", "Observer #8"), aligned("Binding version", "not reported"), aligned("Last check-in", "7 min ago"), aligned("Next check due", "in 13 min"), due.Local().Format("2006-01-02 15:04:05 -0700"), aligned("Grace period", "30 s"), "Last report", "Reviewed the queue", "No managed console"} {
		if !strings.Contains(view, want) {
			t.Fatalf("missing %q:\n%s", want, view)
		}
	}
	if r.team != 9 || strings.Contains(view, "overdue") {
		t.Fatal("wrong scope or invented finding")
	}
	// Crossing the promise changes the clock label, not a received healthy status.
	view = render(m.screen(due))
	if !strings.Contains(view, aligned("Next check due", "now")) || !strings.Contains(view, "Healthy") || strings.Contains(view, "overdue") {
		t.Fatal(view)
	}
	// The controller can suppress attention while the team is quiet. Even past
	// the grace boundary the client must not promote the cached late state.
	r.observation.Status = "late"
	m.receiveSupervisor(m.supervisorKey("r")().(supervisorResult), due)
	boundary := due.Add(30 * time.Second)
	view = render(m.screen(boundary))
	if !strings.Contains(view, aligned("Check-in", "Late")) || !strings.Contains(view, aligned("Next check due", "30 s ago")) || strings.Contains(view, "overdue") || strings.Contains(view, "Missed check-in") {
		t.Fatal(view)
	}
	r.observation.Status, r.observation.Overdue = "absent", true
	m.receiveSupervisor(m.supervisorKey("r")().(supervisorResult), boundary)
	view = render(m.screen(boundary))
	if !strings.Contains(view, "Missed check-in · grace expired now") || !strings.Contains(view, "Supervisor check-in overdue") || !strings.Contains(view, "Reviewed the queue") || !strings.Contains(view, aligned("Last check-in", "20 min ago")) {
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
	if !strings.Contains(view, "No binding") || !strings.Contains(view, aligned("Actor", "not bound")) || !strings.Contains(view, aligned("Binding version", "0")) || strings.Contains(view, "No check-in recorded") {
		t.Fatal(view)
	}
	r.observation = factory.SupervisorObservation{Status: "absent", ActorID: 7, GraceSeconds: 120}
	m.receiveSupervisor(m.supervisorKey("r")().(supervisorResult), epoch)
	view = render(m.screen(epoch))
	for _, want := range []string{"No check-in recorded", aligned("Actor", "#7"), aligned("Binding version", "not reported"), aligned("Last check-in", "not reported"), aligned("Next check due", "not reported")} {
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
		if m.key(key, epoch) != nil || m.supervisor == nil || m.agents != nil || m.inbox != nil || m.panes.open[paneDetails] {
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

// aligned is a field of the Supervisor screen: the label in its 16-column label column, then the value.
func aligned(label, value string) string { return fmt.Sprintf("%-16s%s", label, value) }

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

// supervisorOwnRunningScreen is the input of the supervisor_own_running golden.
func supervisorOwnRunningScreen(t *testing.T) screen {
	t.Helper()
	other, ended := console(9, "type"), console(10, "type")
	other.PresetID, ended.State = 4, "stopped"
	watched, own := console(8, "watch"), console(7, "type")
	watched.PermissionMode, own.PermissionMode = "unattended", "ask"
	m, _ := consoleModel(t, watched, other, ended, own)
	return m.screen(epoch)
}

func TestSupervisorConsolesListOwnFirstForThisTeamOnly(t *testing.T) {
	other, ended := console(9, "type"), console(10, "type")
	other.PresetID, ended.State = 4, "stopped"
	watched, own := console(8, "watch"), console(7, "type")
	watched.PermissionMode, own.PermissionMode = "unattended", "ask"
	m, r := consoleModel(t, watched, other, ended, own)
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
	if !strings.Contains(render(m.screen(epoch)), "w watch  t type  Ctrl-] returns") {
		t.Fatal("help line lacks the new keys or the way back")
	}
}

func TestSupervisorWatcherCannotType(t *testing.T) {
	m, r := consoleModel(t, console(8, "watch"))
	m.supervisor.dial = nil
	if m.supervisorKey("t") != nil || m.supervisor.dial != nil || len(r.opened) != 0 {
		t.Fatal("a watcher's t opened a terminal")
	}
	view := render(m.screen(epoch))
	if !strings.Contains(view, "Watch only · only the Supervisor's owner can type") || strings.Contains(view, "t type") || !strings.Contains(view, "w watch  Ctrl-] returns") {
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
		{"ended without being asked", io.EOF, "The Supervisor terminal ended unexpectedly."},
		{"writer busy", factory.ErrWriterBusy, "Someone else is typing (another window or a paste)"},
		{"writer lost", factory.ErrWriterLost, "Someone else took over typing · press t to type again"},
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

// Another connection takes over typing: the terminal stayed open as a watcher, so Ctrl-] is not
// silent, and nothing opens a typing terminal again by itself.
func TestSupervisorLostTypingIsExplainedAndNeverReconnects(t *testing.T) {
	if terminalEnd(nil, false) != nil || terminalEnd(nil, true) != factory.ErrWriterLost {
		t.Fatal("Ctrl-] is silent only when typing was not taken over")
	}
	m, r := consoleModel(t, console(7, "type"))
	m.supervisorKey("t")
	m.supervisor.dial(t.Context())
	m.receiveSupervisor(supervisorResult{panel: m.supervisor, detached: true, err: terminalEnd(nil, true)}, epoch)
	if view := render(m.screen(epoch)); !strings.Contains(view, "Someone else took over typing · press t to type again") {
		t.Fatalf("the screen does not say typing was taken over:\n%s", view)
	}
	if len(r.opened) != 1 || r.opened[0] != (openedTerminal{7, true}) {
		t.Fatalf("a terminal opened by itself: %+v", r.opened)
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

type restartCall struct {
	id   int64
	mode string
}

// actionScript adds the Supervisor actions to a console script. Each failure it holds answers one action.
type actionScript struct {
	*consoleScript
	launches  []factory.SupervisorLaunch
	stops     []int64
	restarts  []restartCall
	failures  []error
	repos     []factory.SupervisorRepository
	reposErr  error
	team      *factory.SupervisorOptions // what a controller that knows the team's settings gives for claude-code
	modes     []string                   // the permission modes the controller lists; none is an older controller
	stopState string                     // the state the stop answer carries
	warning   string                     // the host warning that a restart reads
	warned    []string                   // "team harness" of each warning read
	warnLimit time.Duration              // the time limit of the last warning read
}

func (r *actionScript) SupervisorHostWarning(ctx context.Context, team int64, harness string) string {
	r.warned = append(r.warned, fmt.Sprint(team, " ", harness))
	if deadline, ok := ctx.Deadline(); ok {
		r.warnLimit = time.Until(deadline)
	}
	return r.warning
}

func (r *actionScript) fail() error {
	if len(r.failures) == 0 {
		return nil
	}
	err := r.failures[0]
	r.failures = r.failures[1:]
	return err
}

func (r *actionScript) LaunchSupervisor(_ context.Context, req factory.SupervisorLaunch) (int64, error) {
	r.launches = append(r.launches, req)
	return 12, r.fail()
}

func (r *actionScript) StopSupervisor(_ context.Context, id int64) (string, error) {
	r.stops = append(r.stops, id)
	return r.stopState, r.fail()
}

func (r *actionScript) RestartSupervisor(_ context.Context, id int64, mode string) (int64, error) {
	r.restarts = append(r.restarts, restartCall{id, mode})
	return 13, r.fail()
}

func (r *actionScript) SupervisorRepositories(context.Context, int64) ([]factory.SupervisorRepository, error) {
	return r.repos, r.reposErr
}

func (r *actionScript) SupervisorLaunchOptions(_ context.Context, _ int64, harness string) (factory.SupervisorOptions, error) {
	if r.team != nil && harness == "claude-code" {
		return *r.team, nil
	}
	if harness == "codex-cli" {
		return factory.SupervisorOptions{
			Models:  []factory.SupervisorChoice{{Value: "gpt-x", Label: "GPT X"}},
			Efforts: []factory.SupervisorChoice{{Value: "high", Label: "High"}},
			Modes:   r.modes,
		}, nil
	}
	return factory.SupervisorOptions{Models: []factory.SupervisorChoice{{Value: "sonnet", Label: "Sonnet"}}, Modes: r.modes}, nil
}

// actionModel opens the Supervisor screen of team 3 for a signed-in user. The console list is empty, not absent.
func actionModel(t *testing.T, sessions ...factory.SupervisorSession) (*model, *actionScript) {
	t.Helper()
	local := time.Local
	time.Local = time.UTC
	t.Cleanup(func() { time.Local = local })
	m, base := supervisorModel(t)
	base.observation = factory.SupervisorObservation{Status: "none"}
	r := &actionScript{
		consoleScript: &consoleScript{supervisorScript: base, sessions: append([]factory.SupervisorSession{}, sessions...), waiting: map[int64]factory.SupervisorSession{}},
		repos:         []factory.SupervisorRepository{{ID: 5, Name: "acme/app"}, {ID: 6, Name: "acme/site"}},
	}
	m.client = r
	m.receiveSupervisor(m.openSupervisor(factory.Team{ID: 3, Name: "Core"})().(supervisorResult), epoch)
	return m, r
}

// press sends a key and runs the command it returns, as the program would.
func press(m *model, key string) {
	if cmd := m.supervisorKey(key); cmd != nil {
		if msg, ok := cmd().(supervisorResult); ok {
			m.receiveSupervisor(msg, epoch)
		}
	}
}

func ended(id int64, state string) factory.SupervisorSession {
	s := console(id, "type")
	s.State = state
	return s
}

func TestSupervisorLaunchFormSendsOneLaunch(t *testing.T) {
	m, r := actionModel(t)
	press(m, "L")
	view := render(m.screen(epoch))
	for _, want := range []string{"Launch your Supervisor", "> Repository", "acme/app", "claude-code", "Harness default", "Enter launch", "Esc cancel"} {
		if !strings.Contains(view, want) {
			t.Fatalf("missing %q:\n%s", want, view)
		}
	}
	// Repository, then harness, then model, each with its own choices.
	press(m, "right")
	press(m, "down")
	press(m, "right")
	press(m, "down")
	press(m, "right")
	press(m, "down")
	press(m, "right")
	if got := render(m.screen(epoch)); !strings.Contains(got, "acme/site") || !strings.Contains(got, "codex-cli") || !strings.Contains(got, "GPT X") || !strings.Contains(got, "High") {
		t.Fatalf("choices:\n%s", got)
	}
	// A second launch key and a second Enter, before the first request ends, send nothing more.
	cmd := m.supervisorKey("enter")
	if cmd == nil || m.supervisorKey("L") != nil || m.supervisorKey("enter") != nil {
		t.Fatal("the launch did not start once")
	}
	m.receiveSupervisor(cmd().(supervisorResult), epoch)
	want := factory.SupervisorLaunch{PresetID: 3, ScopeID: 6, Provider: "codex-cli", Model: "gpt-x", Effort: "high"}
	if len(r.launches) != 1 || r.launches[0] != want {
		t.Fatalf("launches: %+v", r.launches)
	}
	if view := render(m.screen(epoch)); !strings.Contains(view, "Supervisor launched · console #12") || m.supervisor.busy || !m.supervisor.due.Equal(epoch) {
		t.Fatalf("after the launch (busy %v, due %v):\n%s", m.supervisor.busy, m.supervisor.due, view)
	}
	m.supervisorKey("x")
	if strings.Contains(render(m.screen(epoch)), "launched") {
		t.Fatal("the result stayed after a key")
	}
}

// A controller that knows the team's settings: the first model choice says what it resolves to,
// the team's models are listed with their slot names, and the fixed examples are not offered.
func TestSupervisorLaunchFormShowsTheTeamDefaultAndModels(t *testing.T) {
	m, r := actionModel(t)
	r.team = &factory.SupervisorOptions{
		Models:       []factory.SupervisorChoice{{Value: "gpt-6.1-terra", Label: "gpt-6.1-terra (CL1, CB2)"}},
		DefaultModel: "gpt-6.1-terra", DefaultEffort: "high",
	}
	press(m, "L")
	press(m, "down")
	press(m, "down") // the Model field
	if view := render(m.screen(epoch)); !strings.Contains(view, "Team default: gpt-6.1-terra (high)") {
		t.Fatalf("the default is not named:\n%s", view)
	}
	if view := render(m.screen(epoch)); !strings.Contains(view, "Effort") || !strings.Contains(view, "‹ Team default: high ›") {
		t.Fatalf("the effort default is not named:\n%s", view)
	}
	press(m, "right")
	view := render(m.screen(epoch))
	if !strings.Contains(view, "gpt-6.1-terra (CL1, CB2)") || strings.Contains(view, "Sonnet") {
		t.Fatalf("the team's models are not the choices:\n%s", view)
	}
	m.receiveSupervisor(m.supervisorKey("enter")().(supervisorResult), epoch)
	if want := (factory.SupervisorLaunch{PresetID: 3, ScopeID: 5, Provider: "claude-code", Model: "gpt-6.1-terra"}); len(r.launches) != 1 || r.launches[0] != want {
		t.Fatalf("launches: %+v", r.launches)
	}
}

func TestSupervisorLaunchFormNeedsARepository(t *testing.T) {
	m, r := actionModel(t)
	r.repos = nil
	press(m, "L")
	if press(m, "enter"); len(r.launches) != 0 || !strings.Contains(render(m.screen(epoch)), "This team has no repository") {
		t.Fatal("a launch started without a repository")
	}
	press(m, "esc")
	r.reposErr = factory.ErrUnavailable
	press(m, "L")
	if press(m, "enter"); len(r.launches) != 0 || !strings.Contains(render(m.screen(epoch)), "Cannot read the repositories") {
		t.Fatal("a launch started after a failed read")
	}
	if press(m, "esc"); m.supervisor.form != nil || m.supervisor == nil {
		t.Fatal("Esc did not close the form")
	}
}

func TestSupervisorExternalRefusalAsksOnceThenResends(t *testing.T) {
	m, r := actionModel(t)
	r.failures = []error{&factory.HTTPError{Status: 409, Code: "external_supervisor_recent"}}
	press(m, "L")
	press(m, "enter")
	view := render(m.screen(epoch))
	if !strings.Contains(view, "Did you stop the other Supervisor? (y/N)") || m.supervisor.busy {
		t.Fatal(view)
	}
	assertGolden(t, "supervisor_external_recent", view)
	// Any other key is no, and nothing is sent again.
	if press(m, "n"); len(r.launches) != 1 || m.supervisor.prompt != "" {
		t.Fatal("no did not cancel")
	}
	r.failures = []error{&factory.HTTPError{Status: 409, Code: "external_supervisor_recent"}}
	press(m, "L")
	press(m, "enter")
	press(m, "y")
	if len(r.launches) != 3 || r.launches[1].ConfirmExternalStopped || !r.launches[2].ConfirmExternalStopped || r.launches[2].ScopeID != r.launches[1].ScopeID {
		t.Fatalf("launches: %+v", r.launches)
	}
	if !strings.Contains(render(m.screen(epoch)), "Supervisor launched") {
		t.Fatal("the confirmed launch did not end")
	}
	// A second refusal after the confirmation is shown, not asked again.
	r.failures = []error{&factory.HTTPError{Status: 409, Code: "external_supervisor_recent"}, &factory.HTTPError{Status: 409, Code: "external_supervisor_recent"}}
	press(m, "L")
	press(m, "enter")
	press(m, "y")
	if m.supervisor.prompt != "" || !strings.Contains(render(m.screen(epoch)), "Another Supervisor checked in recently") {
		t.Fatal("the refusal asked again")
	}
}

func TestSupervisorStopAndRestartAskFirstAndSendOnce(t *testing.T) {
	m, r := actionModel(t, console(7, "type"))
	r.stopState = "stopped"
	press(m, "X")
	if !strings.Contains(render(m.screen(epoch)), "Stop your Supervisor? (y/N)") || len(r.stops) != 0 {
		t.Fatal("stop did not ask")
	}
	press(m, "n")
	cmd := func() tea.Cmd { m.supervisorKey("X"); return m.supervisorKey("y") }()
	if cmd == nil || m.supervisorKey("y") != nil || m.supervisorKey("X") != nil {
		t.Fatal("stop did not start once")
	}
	m.receiveSupervisor(cmd().(supervisorResult), epoch)
	if len(r.stops) != 1 || r.stops[0] != 7 || !strings.Contains(render(m.screen(epoch)), "Supervisor stopped") {
		t.Fatalf("stops: %v", r.stops)
	}
	press(m, "R")
	press(m, "r")
	press(m, "R")
	press(m, "p")
	press(m, "R")
	press(m, "x") // any other key cancels
	if want := []restartCall{{7, "resume"}, {7, "plain"}}; len(r.restarts) != 2 || r.restarts[0] != want[0] || r.restarts[1] != want[1] {
		t.Fatalf("restarts: %+v", r.restarts)
	}
}

// The controller accepts a stop before the Supervisor has ended. Only "stopped" says that it ended.
func TestSupervisorStopClaimsOnlyWhatTheFactoryAnswers(t *testing.T) {
	for state, want := range map[string]string{
		"stopped":  "Supervisor stopped",
		"stopping": "The Supervisor is still stopping · Press r to read again",
		"":         "The factory did not confirm the stop · Press r to read again",
		"running":  "The factory did not confirm the stop · Press r to read again",
	} {
		m, r := actionModel(t, console(7, "type"))
		r.stopState = state
		press(m, "X")
		press(m, "y")
		view := render(m.screen(epoch))
		if !strings.Contains(view, want) || state != "stopped" && strings.Contains(view, "Supervisor stopped") {
			t.Errorf("%q: %s", state, view)
		}
	}
}

func TestSupervisorRefusedResumeOffersAFreshStart(t *testing.T) {
	m, r := actionModel(t, console(7, "type"))
	r.failures = []error{&factory.HTTPError{Status: 409, Code: "supervisor_resume_unverified"}}
	press(m, "R")
	press(m, "r")
	view := render(m.screen(epoch))
	if !strings.Contains(view, "The last conversation cannot be resumed") || !strings.Contains(view, "Start a fresh conversation instead? (y/N)") {
		t.Fatal(view)
	}
	press(m, "y")
	if want := []restartCall{{7, "resume"}, {7, "plain"}}; len(r.restarts) != 2 || r.restarts[1] != want[1] {
		t.Fatalf("restarts: %+v", r.restarts)
	}
}

func TestSupervisorOnlyTheOwnerStopsRestartsOrLaunches(t *testing.T) {
	m, r := actionModel(t, console(8, "watch"))
	for _, key := range []string{"X", "R", "L"} {
		press(m, key)
		if m.supervisor.prompt != "" || m.supervisor.form != nil || !strings.Contains(render(m.screen(epoch)), "Watch only") {
			t.Fatalf("%s: %s", key, render(m.screen(epoch)))
		}
	}
	if view := render(m.screen(epoch)); strings.Contains(view, "X stop") || strings.Contains(view, "L launch") {
		t.Fatal(view)
	}
	if len(r.stops)+len(r.restarts)+len(r.launches) != 0 {
		t.Fatal("a watcher sent an action")
	}
	press(m, "t") // the S7b rule is unchanged
	if !strings.Contains(render(m.screen(epoch)), "Watch only") {
		t.Fatal("typing was not refused")
	}
}

func TestSupervisorFailuresUseFixedText(t *testing.T) {
	codes := []string{"supervisor_session_active", "external_supervisor_recent", "team_has_other_supervisor", "supervisor_identity_unproven",
		"supervisor_resume_unverified", "supervisor_stop_pending", "supervisor_launch_failed", "supervisor_launch_unconfirmed",
		"supervisor_launch_context_changed", "supervisor_scope_mismatch", "supervisor_session_missing", "supervisor_session_not_owner",
		"supervisor_sessions_require_signin", "signin_required"}
	seen := map[string]bool{}
	for _, code := range codes {
		m, r := actionModel(t, console(7, "type"))
		r.failures = []error{&factory.HTTPError{Status: 409, Code: code}}
		press(m, "X")
		press(m, "y")
		text, ok := factory.SupervisorRefusalText(&factory.HTTPError{Code: code})
		if !ok || text == "" || seen[text] || !strings.Contains(m.supervisor.notice, text) && m.supervisor.prompt == "" {
			t.Errorf("%s: %q %q", code, text, m.supervisor.notice)
		}
		seen[text] = true
	}
	for err, want := range map[error]string{
		&factory.HTTPError{Status: 409}:                            "The request was refused",
		&factory.HTTPError{Status: 403, Code: "not_team_director"}: "Read only: you do not direct this team",
		factory.ErrSignInNeeded:                                    "Sign in needed",
		factory.ErrUnavailable:                                     "Cannot reach the controller",
	} {
		m, r := actionModel(t, console(7, "type"))
		r.failures = []error{err}
		press(m, "X")
		press(m, "y")
		if !strings.Contains(m.supervisor.notice, want) {
			t.Errorf("%v: %q", err, m.supervisor.notice)
		}
	}
}

func TestSupervisorActionKeysDoNothingWithoutSignIn(t *testing.T) {
	// No console list: the client has no session or the controller runs without sign-in.
	m, r := actionModel(t)
	r.sessions = nil
	m.receiveSupervisor(m.supervisorKey("r")().(supervisorResult), epoch)
	before := render(m.screen(epoch))
	for _, key := range []string{"L", "X", "R", "c", "y"} {
		if cmd := m.supervisorKey(key); cmd != nil {
			t.Fatalf("%s sent something", key)
		}
	}
	if after := render(m.screen(epoch)); after != before || strings.Contains(before, "launch") {
		t.Fatalf("the screen changed:\n%s\n%s", before, after)
	}
	// A user the controller refuses on this team gets no action keys either.
	m, r = actionModel(t, console(7, "type"))
	r.err = &factory.HTTPError{Status: 403, Code: "not_team_director"}
	m.receiveSupervisor(m.supervisorKey("r")().(supervisorResult), epoch)
	if m.supervisorKey("X") != nil || m.supervisor.prompt != "" || strings.Contains(render(m.screen(epoch)), "X stop") {
		t.Fatal("a refused user was offered an action")
	}
}

func TestSupervisorShowsAStoppedOrLostConsoleAndOffersLaunch(t *testing.T) {
	for _, state := range []string{"stopped", "lost"} {
		other := ended(9, "stopped")
		other.PresetID = 4
		newest := ended(5, state)
		if state == "lost" { // a v4.7 controller: it names the mode and offers a restart
			newest.PermissionMode, newest.CanRestart = "ask", true
		}
		m, _ := actionModel(t, ended(4, "stopped"), newest, other)
		view := render(m.screen(epoch))
		if !strings.Contains(view, "Your last console #5 · claude-code · "+state) || strings.Contains(view, "#4") || strings.Contains(view, "#9") || !strings.Contains(view, "L launch") || strings.Contains(view, "X stop") {
			t.Fatalf("%s:\n%s", state, view)
		}
		assertGolden(t, "supervisor_"+state, view)
	}
}

func TestLaunchSendsPermissionMode(t *testing.T) {
	m, r := actionModel(t)
	r.modes = []string{"unattended", "ask", "full_access"}
	words := func() string { return strings.Join(strings.Fields(render(m.screen(epoch))), " ") }
	says := func(wants ...string) {
		t.Helper()
		for _, want := range wants {
			if !strings.Contains(words(), want) {
				t.Fatalf("missing %q:\n%s", want, render(m.screen(epoch)))
			}
		}
	}
	press(m, "L")
	says("Mode ‹ Work without asking ›", "This is not a security barrier", "https://albiex.org/docs/guide/supervisor-guide")
	assertGolden(t, "supervisor_launch_form", render(m.screen(epoch)))
	press(m, "enter") // the mode shown first is the one sent
	press(m, "L")
	press(m, "down")
	press(m, "right") // Codex
	says("It cannot commit, stage changes or create a branch")
	press(m, "up")
	press(m, "up") // from the harness, past the repository, to the mode
	press(m, "right")
	says("Mode ‹ Ask in the terminal ›", "Chat messages wait too. Each chat answer needs a permission there.", "commands that only read, run without a prompt")
	press(m, "right")
	says("Mode ‹ Full access ›", "Nothing is refused.")
	press(m, "enter")
	press(m, "L")
	press(m, "up") // the mode
	press(m, "right")
	says("Mode ‹ Ask in the terminal ›")
	for range 3 {
		press(m, "up") // the harness
	}
	press(m, "right")
	says("Mode ‹ Work without asking ›") // a new harness starts at the first mode again
	press(m, "esc")
	r.modes = []string{"plan_first"} // a mode this client does not know
	press(m, "L")
	says("Mode ‹ plan_first ›", "https://albiex.org/docs/guide/supervisor-guide")
	press(m, "esc")
	want := []factory.SupervisorLaunch{
		{PresetID: 3, ScopeID: 5, Provider: "claude-code", PermissionMode: "unattended"},
		{PresetID: 3, ScopeID: 5, Provider: "codex-cli", PermissionMode: "full_access"},
	}
	if !slices.Equal(r.launches, want) {
		t.Fatalf("launches: %+v", r.launches)
	}
}

func TestShortLaunchFormScrollsToTheModeLimits(t *testing.T) {
	m, r := actionModel(t)
	r.modes = []string{"unattended", "ask"}
	m.width, m.height = 80, 10
	view := func() string { return render(m.screen(epoch)) }
	press(m, "end") // the screen behind the form is scrolled
	press(m, "L")
	assertGolden(t, "supervisor_launch_form_short", view()) // the form opens at its top
	top := view()
	press(m, "pgdown")
	if got := strings.Join(strings.Fields(view()), " "); !strings.Contains(got, "can start other programs. Limits: https://albiex.org/docs/guide/supervisor-guide") {
		t.Fatalf("the end of the limits is not shown:\n%s", view())
	}
	press(m, "pgup")
	if view() != top {
		t.Fatalf("PgUp did not return to the top:\n%s", view())
	}
	press(m, "pgdown")
	press(m, "esc")
	press(m, "L")
	if view() != top {
		t.Fatalf("the form did not open at its top again:\n%s", view())
	}
	m.width = 30 // a narrow terminal cuts the end of the command bar, not the page hint
	if got := view(); !strings.Contains(got, "PgUp/PgDn page") {
		t.Fatalf("the page hint is cut:\n%s", got)
	}
}

func TestRestartOfferedForLostSession(t *testing.T) {
	offered := func(state string) factory.SupervisorSession {
		s := ended(5, state)
		s.CanRestart = true
		return s
	}
	for _, c := range []struct {
		name     string
		sessions []factory.SupervisorSession
		want     []restartCall
	}{
		{"lost", []factory.SupervisorSession{offered("lost")}, []restartCall{{5, "plain"}}},
		{"failed", []factory.SupervisorSession{offered("failed")}, []restartCall{{5, "plain"}}},
		{"lost beside another user's", []factory.SupervisorSession{offered("lost"), console(8, "watch")}, []restartCall{{5, "plain"}}},
		{"a running one comes first", []factory.SupervisorSession{offered("lost"), console(7, "type")}, []restartCall{{7, "plain"}}},
		{"stopped", []factory.SupervisorSession{offered("stopped")}, nil},
		{"only the newest counts", []factory.SupervisorSession{offered("lost"), ended(6, "stopped")}, nil},
	} {
		m, r := actionModel(t, c.sessions...)
		if got := strings.Contains(render(m.screen(epoch)), "R restart"); got != (c.want != nil) {
			t.Errorf("%s: offered %v", c.name, got)
		}
		press(m, "R")
		press(m, "p")
		if !slices.Equal(r.restarts, c.want) {
			t.Errorf("%s: restarts %+v", c.name, r.restarts)
		}
	}
}

// A v4.6 controller sends no permission modes and no restart offer.
func TestOlderControllerKeepsLaunchOnly(t *testing.T) {
	m, r := actionModel(t, ended(5, "lost"))
	if view := render(m.screen(epoch)); !strings.Contains(view, "L launch") || strings.Contains(view, "R restart") {
		t.Fatalf("keys:\n%s", view)
	}
	press(m, "R")
	if m.supervisor.prompt != "" || !strings.Contains(render(m.screen(epoch)), "You have no running Supervisor") {
		t.Fatal("a restart was offered")
	}
	press(m, "L")
	if view := render(m.screen(epoch)); strings.Contains(view, "Mode ") || strings.Contains(view, "supervisor-guide") {
		t.Fatalf("form:\n%s", view)
	}
	press(m, "up") // the last field is still Effort
	if view := render(m.screen(epoch)); !strings.Contains(view, "> Effort") {
		t.Fatalf("fields:\n%s", view)
	}
	press(m, "enter")
	if want := (factory.SupervisorLaunch{PresetID: 3, ScopeID: 5, Provider: "claude-code"}); len(r.launches) != 1 || r.launches[0] != want || len(r.restarts) != 0 {
		t.Fatalf("launches %+v restarts %+v", r.launches, r.restarts)
	}
}

func TestSupervisorReconnectOpensTheSameConsoleInTheSameMode(t *testing.T) {
	m, r := actionModel(t, console(7, "type"))
	if m.supervisorKey("c") != nil {
		t.Fatal("reconnect had nothing to open")
	}
	m.supervisorKey("t")
	m.supervisor.dial(t.Context())
	if m.supervisorKey("c") == nil {
		t.Fatal("reconnect opened nothing")
	}
	m.supervisor.dial(t.Context())
	if len(r.opened) != 2 || r.opened[0] != (openedTerminal{7, true}) || r.opened[1] != r.opened[0] {
		t.Fatalf("opened: %+v", r.opened)
	}
	// At 80 columns every action key stays whole; only the end of the detach hint is cut.
	m.width = 80
	if !strings.Contains(render(m.screen(epoch)), "X stop  R restart  c reconnect  Ctrl-]") {
		t.Fatal("the action keys are cut at 80 columns")
	}
	m.width = 100
	r.sessions = []factory.SupervisorSession{} // the list answers, and the console is gone
	m.receiveSupervisor(m.supervisorKey("r")().(supervisorResult), epoch)
	if m.supervisorKey("c") != nil || !strings.Contains(render(m.screen(epoch)), "That console has ended") || strings.Contains(render(m.screen(epoch)), "c reconnect") {
		t.Fatal("reconnect went to an ended console")
	}
}

const hostWarningWords = "The host is low on memory. New work waits until this ends. You can start anyway."

// oneLine is the screen without its line breaks, so that a wrapped sentence can be found.
func oneLine(m *model) string { return strings.Join(strings.Fields(render(m.screen(epoch))), " ") }

func TestSupervisorLaunchFormShowsTheHostWarning(t *testing.T) {
	m, r := actionModel(t)
	r.team = &factory.SupervisorOptions{HostWarning: hostWarningWords}
	r.failures = []error{&factory.HTTPError{Status: 409, Code: "external_supervisor_recent"}}
	press(m, "L")
	if !strings.Contains(oneLine(m), hostWarningWords) {
		t.Fatalf("the form:\n%s", render(m.screen(epoch)))
	}
	assertGolden(t, "supervisor_launch_warning", render(m.screen(epoch)))
	press(m, "enter") // the warning does not stop the launch
	if view := oneLine(m); len(r.launches) != 1 || !strings.Contains(view, "Did you stop the other Supervisor?") || !strings.Contains(view, hostWarningWords) {
		t.Fatalf("the second question:\n%s", render(m.screen(epoch)))
	}
	press(m, "y")
	if len(r.launches) != 2 || strings.Contains(oneLine(m), "low on memory") {
		t.Fatalf("after the launch:\n%s", render(m.screen(epoch)))
	}
}

func TestSupervisorRestartShowsTheHostWarningBeforeItsAnswers(t *testing.T) {
	m, r := actionModel(t, console(7, "type"))
	r.warning = hostWarningWords
	r.failures = []error{&factory.HTTPError{Status: 409, Code: "supervisor_resume_unverified"}}
	read := m.supervisorKey("R")
	if read == nil || !strings.Contains(oneLine(m), "reading the host warning") || strings.Contains(oneLine(m), "r resume") {
		t.Fatalf("while it reads:\n%s", render(m.screen(epoch)))
	}
	if m.supervisorKey("r") != nil || m.supervisorKey("p") != nil || len(r.restarts) != 0 {
		t.Fatalf("an answer was taken before the warning: %+v", r.restarts)
	}
	m.receiveSupervisor(read().(supervisorResult), epoch)
	if view := oneLine(m); !strings.Contains(view, hostWarningWords) || !strings.Contains(view, "r resume") {
		t.Fatalf("the question:\n%s", render(m.screen(epoch)))
	}
	assertGolden(t, "supervisor_restart_warning", render(m.screen(epoch)))
	if !slices.Equal(r.warned, []string{"3 claude-code"}) || r.warnLimit <= 0 || r.warnLimit > 3*time.Second {
		t.Fatalf("reads %v, limit %v", r.warned, r.warnLimit)
	}
	press(m, "r") // the warning does not stop the restart
	if view := oneLine(m); len(r.restarts) != 1 || !strings.Contains(view, "Start a fresh conversation instead?") || !strings.Contains(view, hostWarningWords) {
		t.Fatalf("the fresh question:\n%s", render(m.screen(epoch)))
	}
	press(m, "y")
	press(m, "X")
	if view := oneLine(m); len(r.restarts) != 2 || !strings.Contains(view, "Stop your Supervisor?") || strings.Contains(view, "low on memory") {
		t.Fatalf("a stop shows no warning:\n%s", render(m.screen(epoch)))
	}
}

func TestSupervisorDropsAWarningThatComesAfterCancel(t *testing.T) {
	m, r := actionModel(t, console(7, "type"))
	r.warning = hostWarningWords
	first := m.supervisorKey("R")
	m.supervisorKey("x") // cancel works while it reads
	late := first().(supervisorResult)
	m.receiveSupervisor(late, epoch)
	if view := oneLine(m); strings.Contains(view, "low on memory") || strings.Contains(view, "Restart your Supervisor?") {
		t.Fatalf("after cancel:\n%s", render(m.screen(epoch)))
	}
	r.warning = ""
	second := m.supervisorKey("R")
	m.receiveSupervisor(late, epoch) // the answer of the cancelled question
	if view := oneLine(m); !strings.Contains(view, "reading the host warning") || strings.Contains(view, "low on memory") {
		t.Fatalf("an old answer opened the question:\n%s", render(m.screen(epoch)))
	}
	m.receiveSupervisor(second().(supervisorResult), epoch)
	if view := oneLine(m); !strings.Contains(view, "r resume") || strings.Contains(view, "low on memory") {
		t.Fatalf("a question without a warning:\n%s", render(m.screen(epoch)))
	}
}
