package tui

import (
	"cmp"
	"context"
	"errors"
	"fmt"
	"io"
	"slices"
	"strconv"
	"strings"
	"sync/atomic"
	"time"

	tea "charm.land/bubbletea/v2"
	"charm.land/lipgloss/v2"
	"github.com/charmbracelet/x/ansi"

	"synth.local/client/internal/agentterm"
	"synth.local/client/internal/factory"
)

// A client that can read managed Supervisor consoles and open their terminals.
// The Supervisor screen offers Watch and Type only when the client does both.
type supervisorConsoles interface {
	SupervisorSessions(context.Context) ([]factory.SupervisorSession, error)
	SupervisorSession(context.Context, int64) (factory.SupervisorSession, error)
}

type supervisorTerminals interface {
	OpenSupervisorTerminal(context.Context, int64, bool) (agentterm.Stream, error)
}

// A client that can launch, stop and restart the user's own Supervisor. The
// screen offers those keys only when the client does all of it.
type supervisorActions interface {
	LaunchSupervisor(context.Context, factory.SupervisorLaunch) (int64, error)
	StopSupervisor(context.Context, int64) (string, error)
	RestartSupervisor(context.Context, int64, string) (int64, error)
	SupervisorRepositories(context.Context, int64) ([]factory.SupervisorRepository, error)
	SupervisorLaunchOptions(context.Context, int64, string) (factory.SupervisorOptions, error)
	SupervisorHostWarning(context.Context, int64, string) string
}

var harnesses = [...]string{"claude-code", "codex-cli"}

// permissionModes are the words for the controller's modes. limits follow harnesses:
// they are the limits text of the web page, per harness.
var permissionModes = map[string]struct {
	label  string
	limits [len(harnesses)]string
}{
	"unattended": {"Work without asking", [...]string{
		"It can use Mail, git, GitHub and its own checkout. Read-only commands also run. Everything else is refused, without a question. It does not load your own Claude settings, plugins or skills. This is not a security barrier: an allowed git or gh command can start other programs.",
		"It can use Mail, GitHub and its own checkout, and it can reach the network. It cannot commit, stage changes or create a branch; it hands code changes to a builder.",
	}},
	"ask": {"Ask in the terminal", [...]string{
		askLimits + "reads in its checkout, run without a prompt.", askLimits + "commands that only read, run without a prompt.",
	}},
	"full_access": {"Full access", [...]string{"Nothing is refused.", "Nothing is refused."}},
}

const (
	askLimits = "It stops at each prompt until you answer. Chat messages wait too. Each chat answer needs a permission there. What your own settings already allow, and "
	limitsURL = "https://albiex.org/docs/guide/supervisor-guide"
)

// modeLabel names a mode. A mode this client does not know keeps the controller's word.
func modeLabel(mode string) string { return plain(cmp.Or(permissionModes[mode].label, mode)) }

// warningWait bounds the read of the host warning before a restart question offers its answers.
const warningWait = 3 * time.Second

// warningRead is the host warning for one restart question. The ticket drops an answer for an earlier one.
type warningRead struct {
	ticket uint64
	words  string
}

// launchForm holds the choices of the Launch form. Model and effort 0 mean the harness default.
// Mode 0 is the first mode the controller lists, its default.
type launchForm struct {
	repos                              []factory.SupervisorRepository
	options                            map[string]factory.SupervisorOptions
	reading                            bool
	err                                error
	field                              int // 0 repository, 1 harness, 2 model, 3 effort, 4 mode
	repo, harness, model, effort, mode int
	offset                             int // rows scrolled; a new form starts at its top
}

type launchChoices struct {
	repos   []factory.SupervisorRepository
	options map[string]factory.SupervisorOptions
	err     error
}

// supervisorOutcome is how one launch, stop or restart ended. Target is the session it acted on.
type supervisorOutcome struct {
	kind   string // launch, stop or restart
	id     int64  // the session a launch or restart made
	target int64
	mode   string // resume or plain, for a restart
	state  string // the state the answer to a stop carries
	req    factory.SupervisorLaunch
	err    error
}

type supervisorPanel struct {
	team factory.Team
	readState
	observation factory.SupervisorObservation
	offset      int
	sessions    []factory.SupervisorSession // running consoles of this team: the user's own first
	sessionsErr error
	notice      string                                          // why the last key or terminal did nothing, until the next key
	dial        func(context.Context) (agentterm.Stream, error) // the terminal opened last
	dialID      int64
	dialTyping  bool

	actions bool                       // the client can launch, stop and restart
	listed  bool                       // the console list answered: sign-in is on
	last    *factory.SupervisorSession // the user's newest console that no longer runs
	busy    bool                       // a launch, stop or restart is in flight; no second one starts
	done    string                     // what the last action did, until the next key
	prompt  string                     // stop, restart, external or fresh: a question the next key answers
	target  int64                      // the console the prompt is about
	retry   factory.SupervisorLaunch   // the launch the external question would send again
	form    *launchForm

	warning    string // the host warning of the open restart or launch question
	warnTicket uint64
	warnWait   bool // the restart question waits for the warning
	offer      *factory.SetupProposal
	proposal   *proposalView
}

type supervisorResult struct {
	panel       *supervisorPanel
	ticket      uint64
	observation factory.SupervisorObservation
	err         error
	sessions    []factory.SupervisorSession
	sessionsErr error
	detached    bool // a terminal ended; err is how
	listed      bool
	last        *factory.SupervisorSession
	outcome     *supervisorOutcome
	choices     *launchChoices
	warned      *warningRead
	offer       *factory.SetupProposal
}

func (m *model) openSupervisor(team factory.Team) tea.Cmd {
	if team.ID <= 0 {
		return nil // An observation always belongs to one explicitly chosen team.
	}
	m.closeSupervisor()
	m.supervisor = &supervisorPanel{team: team}
	_, m.supervisor.actions = m.client.(supervisorActions)
	return m.readSupervisor()
}

func (m *model) readSupervisor() tea.Cmd {
	a := m.supervisor
	if a == nil || a.cancel != nil {
		return nil
	}
	ctx, cancel := context.WithCancel(m.ctx)
	a.cancel, a.due = cancel, time.Time{}
	a.ticket++
	client, team, ticket := m.client, a.team.ID, a.ticket
	consoles, _ := m.client.(supervisorConsoles)
	proposals, _ := m.client.(setupProposals)
	return func() tea.Msg {
		o, err := client.Supervisor(ctx, team)
		msg := supervisorResult{panel: a, ticket: ticket, observation: o, err: err}
		if consoles != nil {
			msg.sessions, msg.last, msg.listed, msg.sessionsErr = readConsoles(ctx, consoles, team)
		}
		if proposals != nil && err == nil && o.ActorID > 0 {
			if rows, readErr := proposals.SetupProposals(ctx); readErr == nil {
				for _, row := range rows {
					if row.ActorID == o.ActorID && row.TeamID == team {
						msg.offer = &row
						break
					}
				}
			}
		}
		return msg
	}
}

// readConsoles lists the team's running consoles, the user's own first, each
// with whether it waits for input. A failed detail read leaves that fact out.
// last is the user's newest console that no longer runs. listed is false when
// the controller has no console list for this user, as without sign-in.
func readConsoles(ctx context.Context, c supervisorConsoles, team int64) (running []factory.SupervisorSession, last *factory.SupervisorSession, listed bool, err error) {
	all, err := c.SupervisorSessions(ctx)
	if err != nil {
		return nil, nil, false, err
	}
	var own, watched []factory.SupervisorSession
	for _, s := range all {
		if s.PresetID != team {
			continue
		}
		if s.State != "running" {
			if s.Role == "type" && (last == nil || s.ID > last.ID) {
				ended := s
				last = &ended
			}
			continue
		}
		if detail, err := c.SupervisorSession(ctx, s.ID); err == nil && detail.ID == s.ID {
			s.WaitingReason, s.WaitingSince = detail.WaitingReason, detail.WaitingSince
		}
		if s.Role == "type" {
			own = append(own, s)
		} else {
			watched = append(watched, s)
		}
	}
	return slices.Concat(own, watched), last, all != nil, nil
}

func (m *model) receiveSupervisor(msg supervisorResult, now time.Time) {
	a := m.supervisor
	switch {
	case msg.warned != nil:
		if a != nil && a == msg.panel && a.prompt == "restart" && a.warnWait && a.warnTicket == msg.warned.ticket {
			a.warning, a.warnWait = msg.warned.words, false
		}
		return
	case msg.detached:
		if a != nil && a == msg.panel {
			m.supervisorDetached(msg.err, now)
		}
		return
	case msg.outcome != nil:
		if a != nil && a == msg.panel {
			m.supervisorActed(*msg.outcome, now)
		}
		return
	case msg.choices != nil:
		if a != nil && a == msg.panel && a.form != nil && a.form.reading {
			a.form.reading, a.form.repos, a.form.options, a.form.err = false, msg.choices.repos, msg.choices.options, msg.choices.err
		}
		return
	}
	if a == nil || a != msg.panel || a.ticket != msg.ticket || a.cancel == nil {
		return
	}
	a.stop()
	a.err = msg.err
	a.sessions, a.sessionsErr = msg.sessions, msg.sessionsErr // a stale role is never kept
	a.last, a.listed = msg.last, msg.listed
	a.offer = msg.offer
	if msg.err == nil {
		a.observation, a.lastGood = msg.observation, now
	}
	if !m.frozen {
		a.due = now.Add(m.interval)
	}
}

func (m *model) closeSupervisor() {
	if a := m.supervisor; a != nil {
		a.stop()
		m.supervisor = nil
	}
}

// supervisorDetached says why a terminal ended and reads the screen again,
// so a lost role or a stopped console shows at once. Only the user's own Ctrl-] says nothing.
func (m *model) supervisorDetached(err error, now time.Time) {
	a := m.supervisor
	switch {
	case err == nil: // the user's own Ctrl-]
	case errors.Is(err, io.EOF): // an end the user did not ask for never says nothing
		a.notice = factory.ErrEnded.Error()
	case refusal(err) != "":
		a.notice = refusal(err)
	case errors.Is(err, factory.ErrNotAllowed), errors.Is(err, factory.ErrPaneGone), errors.Is(err, factory.ErrDisconnected),
		errors.Is(err, factory.ErrWriterBusy), errors.Is(err, factory.ErrWriterLost):
		a.notice = err.Error()
	default:
		a.notice = "Terminal ended · " + plain(err.Error())
	}
	if a.cancel == nil && !m.frozen {
		a.due = now
	}
}

// terminalEnd is the error that the screen explains. After typing was taken over the terminal
// stayed open as a watcher, so the user's own Ctrl-] still gets the reason.
func terminalEnd(err error, typingTaken bool) error {
	if err == nil && typingTaken {
		return factory.ErrWriterLost
	}
	return err
}

// attachSupervisor opens the first console's terminal.
func (m *model) attachSupervisor(typing bool) tea.Cmd {
	if a := m.supervisor; len(a.sessions) > 0 {
		return m.openConsole(a.sessions[0], typing)
	}
	return nil // the screen already says "No managed console"
}

// openConsole opens one console's terminal. A watcher never asks for a typing
// ticket: the screen says why and nothing is sent.
func (m *model) openConsole(c factory.SupervisorSession, typing bool) tea.Cmd {
	a := m.supervisor
	open, ok := m.client.(supervisorTerminals)
	switch {
	case !ok:
		return nil
	case typing && c.Role != "type":
		a.notice = "Watch only · only the Supervisor's owner can type · press w to watch"
		return nil
	}
	id := c.ID
	var lost atomic.Pointer[func() bool] // whether another connection took over typing
	a.dial, a.dialID, a.dialTyping = func(ctx context.Context) (agentterm.Stream, error) {
		s, err := open.OpenSupervisorTerminal(ctx, id, typing)
		if t, ok := s.(interface{ TypingLost() bool }); ok {
			f := t.TypingLost
			lost.Store(&f)
		}
		return s, err
	}, id, typing
	terminal := agentterm.New(m.ctx, a.dial, typing)
	return tea.Exec(terminal, func(err error) tea.Msg {
		takenOver := false
		if f := lost.Load(); f != nil {
			takenOver = (*f)()
		}
		return supervisorResult{panel: a, detached: true, err: terminalEnd(err, takenOver)}
	})
}

func (m *model) supervisorKey(key string) tea.Cmd {
	a := m.supervisor
	a.notice, a.done = "", ""
	switch {
	case a.form != nil:
		return m.launchFormKey(key)
	case a.prompt != "":
		return m.supervisorPromptKey(key)
	case a.proposal != nil:
		return m.proposalKey(key)
	}
	switch key {
	case "P":
		return m.openProposal()
	case "w", "t":
		return m.attachSupervisor(key == "t")
	case "L", "X", "R", "c":
		return m.supervisorActionKey(key)
	case "esc", "S":
		m.closeSupervisor()
	case "r":
		return m.readSupervisor()
	case "home", "g":
		a.offset = 0
	case "up", "k", "down", "j", "pgup", "pgdown", "end", "G":
		a.offset = m.supervisorScrolled(a.offset, key)
	}
	return nil
}

// supervisorScrolled is the offset after a scroll key, within the rows shown now.
func (m *model) supervisorScrolled(offset int, key string) int {
	page := max(1, m.height-2)
	last := max(0, len(m.supervisor.rows(false, max(1, m.width), time.Now(), m.frozen))-page)
	offset = min(offset, last)
	switch key {
	case "up", "k":
		return max(0, offset-1)
	case "down", "j":
		return min(last, offset+1)
	case "pgup":
		return max(0, offset-page)
	case "pgdown":
		return min(last, offset+page)
	}
	return last
}

// supervisorDo returns the client when the screen may act: the console list
// answered, so sign-in is on, and the user is not refused on this team. Without
// that, the action keys do nothing and send nothing.
func (m *model) supervisorDo() (supervisorActions, bool) {
	a := m.supervisor
	do, ok := m.client.(supervisorActions)
	return do, ok && a.listed && a.sessionsErr == nil && refusal(a.err) == ""
}

// ownConsole is the user's running console. Otherwise the screen says why not.
func (m *model) ownConsole(verb string) *factory.SupervisorSession {
	a := m.supervisor
	switch {
	case len(a.sessions) == 0:
		a.notice = "You have no running Supervisor · press L to launch"
	case a.sessions[0].Role != "type":
		a.notice = "Watch only · only the Supervisor's owner can " + verb
	default:
		return &a.sessions[0]
	}
	return nil
}

// restartable is the user's newest ended console, when it failed or was lost and
// the controller offers a restart. A running console of the user comes first.
func (a *supervisorPanel) restartable() *factory.SupervisorSession {
	s := a.last
	if s == nil || !s.CanRestart || s.State != "failed" && s.State != "lost" || len(a.sessions) > 0 && a.sessions[0].Role == "type" {
		return nil
	}
	return s
}

func (m *model) supervisorActionKey(key string) tea.Cmd {
	a := m.supervisor
	if _, ok := m.supervisorDo(); !ok || a.busy {
		return nil
	}
	switch key {
	case "L":
		switch {
		case len(a.sessions) > 0 && a.sessions[0].Role == "type":
			a.notice = "Your Supervisor is already running · X stop · R restart"
		case len(a.sessions) > 0:
			a.notice = "Watch only · this team's Supervisor belongs to someone else"
		default:
			return m.openLaunchForm()
		}
		return nil
	case "X", "R":
		if old := a.restartable(); key == "R" && old != nil {
			return m.askRestart(*old)
		}
		own := m.ownConsole(map[string]string{"X": "stop it", "R": "restart it"}[key])
		if own == nil {
			return nil
		}
		if key == "R" {
			return m.askRestart(*own)
		}
		a.prompt, a.target = "stop", own.ID
	case "c":
		if a.dial == nil {
			return nil
		}
		for _, c := range a.sessions {
			if c.ID == a.dialID {
				return m.openConsole(c, a.dialTyping)
			}
		}
		a.notice = "That console has ended · press L to launch again"
	}
	return nil
}

// askRestart opens the restart question. It first reads the host warning, so that a person sees it
// before an answer. A slow, refused or failed read asks without one.
func (m *model) askRestart(s factory.SupervisorSession) tea.Cmd {
	a := m.supervisor
	do, ok := m.supervisorDo()
	if !ok {
		return nil
	}
	a.prompt, a.target, a.warning, a.warnWait = "restart", s.ID, "", true
	a.warnTicket++
	ticket := a.warnTicket
	ctx, cancel := context.WithTimeout(m.ctx, warningWait)
	return func() tea.Msg {
		defer cancel()
		return supervisorResult{panel: a, warned: &warningRead{ticket, do.SupervisorHostWarning(ctx, s.PresetID, s.Provider)}}
	}
}

func (m *model) supervisorPromptKey(key string) tea.Cmd {
	a := m.supervisor
	kind, target := a.prompt, a.target
	if kind == "restart" && a.warnWait && (key == "r" || key == "p") {
		return nil
	}
	a.prompt, a.warnWait = "", false
	if _, ok := m.supervisorDo(); !ok {
		return nil
	}
	switch {
	case kind == "stop" && key == "y":
		return m.supervisorAct(supervisorOutcome{kind: "stop", target: target})
	case kind == "restart" && (key == "r" || key == "p"):
		return m.supervisorAct(supervisorOutcome{kind: "restart", target: target, mode: map[string]string{"r": "resume", "p": "plain"}[key]})
	case kind == "fresh" && key == "y":
		return m.supervisorAct(supervisorOutcome{kind: "restart", target: target, mode: "plain"})
	case kind == "external" && key == "y":
		a.retry.ConfirmExternalStopped = true
		return m.supervisorAct(supervisorOutcome{kind: "launch", req: a.retry})
	}
	return nil
}

// supervisorAct sends one launch, stop or restart. While it runs, no second one starts.
func (m *model) supervisorAct(o supervisorOutcome) tea.Cmd {
	a := m.supervisor
	do, ok := m.supervisorDo()
	if !ok || a.busy {
		return nil
	}
	a.busy = true
	ctx := m.ctx
	return func() tea.Msg {
		switch o.kind {
		case "launch":
			o.id, o.err = do.LaunchSupervisor(ctx, o.req)
		case "stop":
			o.state, o.err = do.StopSupervisor(ctx, o.target)
		default:
			o.id, o.err = do.RestartSupervisor(ctx, o.target, o.mode)
		}
		return supervisorResult{panel: a, outcome: &o}
	}
}

// supervisorActed says what an action did and reads the screen again. A refusal
// is worded from its code only. Two refusals ask one more question.
func (m *model) supervisorActed(o supervisorOutcome, now time.Time) {
	a := m.supervisor
	a.busy = false
	var he *factory.HTTPError
	code := ""
	if errors.As(o.err, &he) {
		code = he.Code
	}
	switch {
	case o.kind == "stop" && o.err == nil && o.state == "stopping":
		a.notice = "The Supervisor is still stopping · Press r to read again"
	case o.kind == "stop" && o.err == nil && o.state != "stopped":
		a.notice = "The factory did not confirm the stop · Press r to read again"
	case o.err == nil:
		a.done = map[string]string{"launch": "Supervisor launched", "stop": "Supervisor stopped", "restart": "Supervisor restarted"}[o.kind]
		if o.id > 0 {
			a.done += " · console #" + strconv.FormatInt(o.id, 10)
		}
	case o.kind == "launch" && code == "external_supervisor_recent" && !o.req.ConfirmExternalStopped:
		a.prompt, a.retry = "external", o.req
	case o.kind == "restart" && code == "supervisor_resume_unverified" && o.mode == "resume":
		a.prompt, a.target = "fresh", o.target
		a.notice = supervisorFailure(o.err)
	default:
		a.notice = supervisorFailure(o.err)
	}
	a.stop() // a read that started before the action shows the old state
	if !m.frozen {
		a.due = now
	}
}

// supervisorFailure words a failed action. The controller's own text is never shown.
func supervisorFailure(err error) string {
	if text, ok := factory.SupervisorRefusalText(err); ok {
		return text
	}
	switch {
	case refusal(err) != "":
		return refusal(err)
	case errors.Is(err, factory.ErrUnavailable):
		return "Cannot reach the controller · Press r to read again before you try again."
	}
	return "The request was refused · Press r to read again, then try again."
}

func (m *model) openLaunchForm() tea.Cmd {
	a := m.supervisor
	do, _ := m.supervisorDo()
	a.form = &launchForm{reading: true}
	ctx, team := m.ctx, a.team.ID
	return func() tea.Msg {
		repos, err := do.SupervisorRepositories(ctx, team)
		options := map[string]factory.SupervisorOptions{}
		for _, h := range harnesses {
			if err != nil {
				break
			}
			if o, e := do.SupervisorLaunchOptions(ctx, team, h); e == nil { // a failed read leaves the harness default
				options[h] = o
			}
		}
		return supervisorResult{panel: a, choices: &launchChoices{repos: repos, options: options, err: err}}
	}
}

// modelDefault says what the first Model choice resolves to, when the controller says.
func modelDefault(o factory.SupervisorOptions) string {
	switch {
	case o.DefaultModel != "" && o.DefaultEffort != "":
		return "Team default: " + plain(o.DefaultModel) + " (" + plain(o.DefaultEffort) + ")"
	case o.DefaultModel != "":
		return "Team default: " + plain(o.DefaultModel)
	case o.DefaultEffort != "":
		return "Harness default (team effort: " + plain(o.DefaultEffort) + ")"
	}
	return "Harness default"
}

// effortDefault says what the first Effort choice resolves to. A launch with no effort uses the team's.
func effortDefault(o factory.SupervisorOptions) string {
	if o.DefaultEffort != "" {
		return "Team default: " + plain(o.DefaultEffort)
	}
	return "Harness default"
}

func (f *launchForm) choices() factory.SupervisorOptions { return f.options[harnesses[f.harness]] }

// fields is how many rows the form has. A controller that lists no mode gets no Mode row.
func (f *launchForm) fields() int {
	if len(f.choices().Modes) == 0 {
		return 4
	}
	return 5
}

// count is how many values a field has. Model and effort also have the default.
func (f *launchForm) count(field int) int {
	switch field {
	case 0:
		return len(f.repos)
	case 1:
		return len(harnesses)
	case 2:
		return 1 + len(f.choices().Models)
	case 3:
		return 1 + len(f.choices().Efforts)
	}
	return len(f.choices().Modes)
}

func (f *launchForm) step(delta int) {
	n := f.count(f.field)
	if n == 0 {
		return
	}
	at := map[int]*int{0: &f.repo, 1: &f.harness, 2: &f.model, 3: &f.effort, 4: &f.mode}[f.field]
	*at = (*at + delta + n) % n
	if f.field == 1 {
		f.model, f.effort, f.mode = 0, 0, 0 // the new harness has its own choices
	}
}

func (m *model) launchFormKey(key string) tea.Cmd {
	a := m.supervisor
	f := a.form
	switch key {
	case "esc":
		a.form = nil
	case "pgup", "pgdown": // the arrows choose a field and its value
		f.offset = m.supervisorScrolled(f.offset, key)
	case "up", "k", "shift+tab":
		f.field = (f.field + f.fields() - 1) % f.fields()
	case "down", "j", "tab":
		f.field = (f.field + 1) % f.fields()
	case "left", "h":
		f.step(-1)
	case "right", "l":
		f.step(1)
	case "enter":
		if f.reading || f.err != nil || len(f.repos) == 0 || a.busy {
			return nil
		}
		req := factory.SupervisorLaunch{PresetID: a.team.ID, ScopeID: f.repos[f.repo].ID, Provider: harnesses[f.harness]}
		if f.model > 0 {
			req.Model = f.choices().Models[f.model-1].Value
		}
		if f.effort > 0 {
			req.Effort = f.choices().Efforts[f.effort-1].Value
		}
		if modes := f.choices().Modes; len(modes) > 0 {
			req.PermissionMode = modes[f.mode]
		}
		a.form, a.warning = nil, f.choices().HostWarning // a second question of this launch shows it again
		return m.supervisorAct(supervisorOutcome{kind: "launch", req: req})
	}
	return nil
}

// Keep the clock comparison descriptive: only the controller can assign status
// or raise an overdue finding. A cached observation may outlive its deadline.
func supervisorTime(at, now time.Time) string {
	if at.IsZero() {
		return "not reported"
	}
	return supervisorRelative(at.Sub(now)) + " · " + at.Local().Format("2006-01-02 15:04:05 -0700")
}

func supervisorRelative(d time.Duration) string {
	relative := "now"
	if d != 0 {
		elapsed := d.Abs()
		var span string
		switch {
		case elapsed >= time.Hour:
			span = fmt.Sprintf("%d h", elapsed/time.Hour)
		case elapsed >= time.Minute:
			span = fmt.Sprintf("%d min", elapsed/time.Minute)
		case elapsed >= time.Second:
			span = fmt.Sprintf("%d s", elapsed/time.Second)
		default:
			span = "<1 s"
		}
		if d > 0 {
			relative = "in " + span
		} else {
			relative = span + " ago"
		}
	}
	return relative
}

func (a *supervisorPanel) rows(p ink, width int, now time.Time, frozen bool) []string {
	var rows []string
	add := func(style lipgloss.Style, text string) {
		for line := range strings.SplitSeq(ansi.Wrap(text, width, ""), "\n") {
			rows = append(rows, p.apply(style, clip(line, width)))
		}
	}
	// Labels of this screen are at most 15 characters, so its fields share one 16-column label column.
	addField := func(label, value string, tone lipgloss.Style) {
		rows = append(rows, fieldIn(p, wideLabelWidth, label, value, tone, width)...)
	}
	if a.form != nil {
		a.form.rows(a, add)
		return rows
	}
	switch {
	case refusal(a.err) != "":
		add(danger, refusal(a.err))
	case errors.Is(a.err, factory.ErrSupervisorAuth):
		add(danger, "Authentication required · set a valid SYNTH_CITY_OPERATOR_TOKEN")
	case errors.Is(a.err, factory.ErrUnavailable):
		add(danger, "Disconnected · cannot reach the controller")
	case errors.Is(a.err, factory.ErrSchema):
		add(danger, "Incompatible Supervisor observation · check the controller version")
	case a.err != nil:
		add(danger, "Read failed · "+plain(a.err.Error()))
	case a.cancel != nil:
		add(quiet, "Reading Supervisor observation…")
	}
	if a.notice != "" {
		add(alert, a.notice)
	}
	if a.done != "" {
		add(ready, a.done)
	}
	if a.busy {
		add(quiet, "Working…")
	} else if a.offer != nil && a.prompt == "" {
		rows = append(rows, p.apply(alert, clip("P review proposal · "+plain(a.offer.Repository), width)))
	}
	if a.prompt != "" {
		if a.warning != "" && a.prompt != "stop" {
			add(alert, plain(a.warning))
		}
		add(alert, promptText[a.prompt]+" ("+a.promptTarget()+")")
	}
	if frozen {
		add(quiet, "Polling frozen · r to refresh once")
	}
	if a.lastGood.IsZero() {
		return rows
	}
	o := a.observation
	switch o.Status {
	case "healthy":
		addField("Check-in", "Healthy", stateStyle(meaningHealthy))
	case "late":
		addField("Check-in", "Late", stateStyle(meaningAction))
	case "absent":
		switch {
		case o.CheckedAt.IsZero():
			add(alert, "No check-in recorded")
		case o.NextCheckAt.IsZero():
			add(alert, "No next check-in reported")
		default:
			headline := "Missed check-in"
			// Status comes from the controller. Only describe the elapsed grace
			// period when the local clock also places its end in the past.
			sinceDue := now.Sub(o.NextCheckAt)
			if int64(sinceDue/time.Second) >= o.GraceSeconds {
				elapsed := sinceDue - time.Duration(o.GraceSeconds)*time.Second
				if elapsed >= time.Minute {
					elapsed = elapsed.Round(time.Minute)
				}
				headline += " · grace expired " + supervisorRelative(-elapsed)
			}
			add(alert, headline)
		}
	case "none":
		add(quiet, "No binding · this team has no bound Supervisor")
	}
	if o.Overdue {
		add(stateStyle(meaningAction), "Supervisor check-in overdue")
	}
	if a.err != nil {
		add(alert, "Stale · last successful read: "+supervisorTime(a.lastGood, now))
	} else {
		add(quiet, "Last successful read: "+supervisorTime(a.lastGood, now))
	}
	actor, actorTone := plain(o.ActorName), noTone
	if o.ActorID > 0 {
		actor = strings.TrimSpace(actor + " #" + strconv.FormatInt(o.ActorID, 10))
	} else if o.Status == "none" {
		actor, actorTone = "not bound", stateStyle(meaningAction) // nobody observes this team
	}
	version := "not reported"
	if o.BindingVersion != nil {
		version = strconv.FormatInt(*o.BindingVersion, 10)
	}
	addField("Actor", metadataValue(actor), actorTone)
	addField("Binding version", version, noTone)
	if o.Status != "none" {
		addField("Last check-in", supervisorTime(o.CheckedAt, now), noTone)
		addField("Next check due", supervisorTime(o.NextCheckAt, now), noTone)
	}
	addField("Grace period", fmt.Sprintf("%d s", o.GraceSeconds), noTone)
	switch {
	case refusal(a.sessionsErr) != "":
		add(danger, refusal(a.sessionsErr))
	case a.sessionsErr != nil:
		add(quiet, "Managed console unavailable")
	case len(a.sessions) == 0:
		add(quiet, "No managed console")
	}
	mode := func(c factory.SupervisorSession) string {
		if c.PermissionMode == "" {
			return ""
		}
		return " · " + modeLabel(c.PermissionMode)
	}
	if a.last != nil && (len(a.sessions) == 0 || a.sessions[0].Role != "type") {
		add(itemStyle, "Your last console #"+strconv.FormatInt(a.last.ID, 10)+" · "+plain(a.last.Provider)+" · "+plain(a.last.State)+mode(*a.last))
	}
	for _, c := range a.sessions {
		access := "watch only"
		if c.Role == "type" {
			access = "yours · you may type"
		}
		console := "Console #" + strconv.FormatInt(c.ID, 10) + " · " + plain(c.Provider)
		if c.Model != "" {
			console += " (" + plain(c.Model) + ")"
		}
		add(itemStyle, console+mode(c)+" · "+access)
		if c.WaitingReason != "" {
			add(alert, "Waiting for input · "+metadataValue(plain(c.WaitingReason))+" · since "+supervisorRelative(c.WaitingSince.Sub(now)))
		}
	}
	if o.Status != "none" {
		add(sectionStyle, "Last report")
		add(noTone, metadataValue(plain(o.Note)))
	}
	return rows
}

var promptText = map[string]string{
	"stop":     "Stop your Supervisor?",
	"restart":  "Restart your Supervisor?",
	"external": "Did you stop the other Supervisor?",
	"fresh":    "Start a fresh conversation instead?",
}

// promptTarget is how the open question is answered.
func (a *supervisorPanel) promptTarget() string {
	if a.prompt == "restart" && a.warnWait {
		return "reading the host warning… · other key cancels"
	}
	if a.prompt == "restart" {
		return "r resume the last conversation · p start fresh · other key cancels"
	}
	return "y/N"
}

func (f *launchForm) rows(a *supervisorPanel, add func(lipgloss.Style, string)) {
	add(accent, "Launch your Supervisor · "+plain(teamLabel(a.team)))
	if !f.reading && len(f.repos) > 0 {
		if warning := f.choices().HostWarning; warning != "" {
			add(alert, plain(warning)) // at the top, so that a short screen shows it before Enter
		}
	}
	switch {
	case f.reading:
		add(quiet, "Reading the repositories…")
		return
	case f.err != nil:
		add(danger, "Cannot read the repositories · press Esc, then r")
		return
	case len(f.repos) == 0:
		add(alert, "This team has no repository")
		return
	}
	value := func(c factory.SupervisorChoice) string { return plain(cmp.Or(c.Label, c.Value)) }
	pick := func(choices []factory.SupervisorChoice, at int, harnessDefault string) string {
		if at == 0 {
			return harnessDefault
		}
		return value(choices[at-1])
	}
	fields := [][2]string{
		{"Repository", plain(f.repos[f.repo].Name)},
		{"Harness", harnesses[f.harness]},
		{"Model", pick(f.choices().Models, f.model, modelDefault(f.choices()))},
		{"Effort", pick(f.choices().Efforts, f.effort, effortDefault(f.choices()))},
	}
	modes := f.choices().Modes
	if len(modes) > 0 {
		fields = append(fields, [2]string{"Mode", modeLabel(modes[f.mode])})
	}
	for i, v := range fields {
		mark, style := "  ", heading
		if i == f.field {
			mark, style = "> ", accent
		}
		add(style, fmt.Sprintf("%s%-11s ‹ %s ›", mark, v[0], v[1]))
	}
	if len(modes) > 0 {
		if limits := permissionModes[modes[f.mode]].limits[f.harness]; limits != "" {
			add(quiet, limits)
		}
		add(quiet, "Limits: "+limitsURL)
	}
}

func renderSupervisor(s screen, p ink) string {
	a, w, h := s.supervisor, s.Width, s.Height
	if a.proposal != nil && a.form == nil && a.prompt == "" {
		return renderSetupProposal(s, p)
	}
	if w < 1 || h < 1 {
		return ""
	}
	scope := plain(teamLabel(a.team))
	if a.err != nil && !a.lastGood.IsZero() {
		scope = "Stale · " + scope // Still visible when scrolled down into the report.
	}
	lines := []string{panelTitle(p, "Supervisor", scope, w)}
	if h == 1 {
		return lines[0]
	}
	rows := a.rows(p, w, s.Now, s.Frozen)
	page := h - 2
	offset := a.offset
	if a.form != nil {
		offset = a.form.offset
	}
	start := min(offset, max(0, len(rows)-page))
	lines = append(lines, rows[start:min(start+page, len(rows))]...)
	for len(lines) < h-1 {
		lines = append(lines, "")
	}
	hints := "Esc back  r refresh"
	switch {
	case a.form != nil:
		hints = "Esc cancel  ↑/↓ field  ←/→ change  Enter launch"
		if len(rows) > page { // second, so that a narrow terminal still shows it
			hints = "Esc cancel  PgUp/PgDn page  ↑/↓ field  ←/→ change  Enter launch"
		}
	case a.prompt == "restart" && !a.warnWait:
		hints = "r resume  p fresh  Esc cancel"
	case a.prompt == "restart":
		hints = "Esc cancel"
	case a.prompt != "":
		hints = "y yes  Esc cancel"
	}
	if a.form == nil && a.prompt == "" {
		if len(a.sessions) > 0 {
			hints += "  w watch"
			if a.sessions[0].Role == "type" {
				hints += "  t type"
			}
		}
		if a.actions && a.listed && a.sessionsErr == nil && refusal(a.err) == "" {
			switch {
			case len(a.sessions) == 0:
				hints += "  L launch"
			case a.sessions[0].Role == "type":
				hints += "  X stop  R restart"
			}
			if a.restartable() != nil {
				hints += "  R restart"
			}
		}
		if a.actions && a.listed && slices.ContainsFunc(a.sessions, func(c factory.SupervisorSession) bool { return c.ID == a.dialID }) {
			hints += "  c reconnect" // only while the console it opened still runs
		}
		if len(a.sessions) > 0 {
			hints += "  " + agentterm.DetachHint // last of the console keys, so a narrow terminal cuts this one
		}
	}
	if len(rows) > page && a.form == nil {
		hints += "  ↑/↓ scroll  PgUp/PgDn page"
	}
	lines = append(lines, commandBar(p, hints, w))
	return strings.Join(lines, "\n")
}
