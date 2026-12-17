package tui

import (
	"context"
	"errors"
	"time"

	tea "charm.land/bubbletea/v2"

	"synth.local/client/internal/factory"
	"synth.local/client/internal/githubissue"
)

// A pane that shows GitHub content waits for the selection to stop moving, and keeps
// what it read for a while. Holding ↓ then reads only the item where you stop, and an
// item you come back to shows at once.
const (
	settleDelay = 250 * time.Millisecond
	ghTTL       = 5 * time.Minute
)

// githubReader is what the panes read GitHub through. Tests replace it.
type githubReader interface {
	Issue(ctx context.Context, owner, repo string, n int64) (githubissue.Issue, error)
	Comments(ctx context.Context, owner, repo string, n int64, page int) (githubissue.CommentPage, error)
	PullFiles(ctx context.Context, owner, repo string, pr int64) (githubissue.PullFiles, error)
}

type liveGitHub struct{}

func (liveGitHub) Issue(ctx context.Context, owner, repo string, n int64) (githubissue.Issue, error) {
	return githubissue.Read(ctx, owner, repo, n)
}

func (liveGitHub) Comments(ctx context.Context, owner, repo string, n int64, page int) (githubissue.CommentPage, error) {
	return githubissue.ReadComments(ctx, owner, repo, n, page)
}

func (liveGitHub) PullFiles(ctx context.Context, owner, repo string, pr int64) (githubissue.PullFiles, error) {
	return githubissue.ReadPullFiles(ctx, owner, repo, pr)
}

type cached[T any] struct {
	at  time.Time
	val T
	err error
}

// paneCache holds what the panes read, by work ID.
type paneCache struct {
	issues map[int64]cached[githubissue.Issue]
	pulls  map[pullKey]cached[githubissue.PullFiles]
}

// pullKey names one pull request. The work ID is not enough: an item can get a new pull request.
type pullKey struct {
	owner, repo string
	pr          int64
}

func pullKeyOf(w factory.Work) pullKey { return pullKey{w.GitHubOwner, w.GitHubRepo, w.PR} }

// settleMsg says the selection has stayed on one item for settleDelay. A message
// with an old ticket is for an item the selection has already left.
type settleMsg struct{ ticket uint64 }

func (m *model) gh() githubReader {
	if m.github == nil {
		return liveGitHub{}
	}
	return m.github
}

func (m *model) timeNow() time.Time {
	if m.clock == nil {
		return time.Now()
	}
	return m.clock()
}

// followIssue makes the GitHub panes (Issue and PR) show the item that the selection is on.
// It reads nothing at once: a fresh cache entry is shown in place, and a read waits for the
// settle. A pane that already shows this item is left alone. One ticket covers both panes.
func (m *model) followIssue() tea.Cmd {
	issueNew, issueWait := m.followIssuePane()
	prNew, prWait := m.followPR()
	agentNew, agentWait := m.followAgent()
	if issueNew || prNew || agentNew {
		m.ticket++
	}
	if issueWait || prWait || agentWait {
		return m.settle()
	}
	return nil
}

// followIssuePane is followIssue for the Issue pane. It says whether the pane is new, and whether it waits for a read.
func (m *model) followIssuePane() (changed, settle bool) {
	if !m.panes.open[paneIssue] || m.follow {
		m.dropIssuePane()
		return false, false
	}
	work := m.shown()
	unread := m.pinned != nil && m.pinned.at.IsZero() // a jump from Needs you knows only the ID, until its read arrives
	if v := m.ipane; v != nil && v.unread == unread && sameIssue(v.work, work) {
		return false, false
	}
	m.dropIssuePane()
	v := &issueReader{work: work, pending: true}
	m.ipane = v
	if unread {
		v.pending, v.unread = false, true // when the read arrives, the reference changes and the pane follows it
		return true, false
	}
	if !githubissue.ValidRef(work.GitHubOwner, work.GitHubRepo, work.IssueNumber) {
		v.pending, v.noRef = false, true
		return true, false
	}
	if c, ok := m.cache.issues[work.ID]; ok {
		age := m.timeNow().Sub(c.at)
		switch {
		case age < ghTTL:
			v.doc, v.err, v.pending = c.val, c.err, false
			return true, false
		case c.err == nil:
			v.doc, v.refreshing = c.val, true // the old text stays until the new read arrives
		}
	}
	return true, true
}

// sameIssue says two samples of an item name the same GitHub issue.
func sameIssue(a, b factory.Work) bool {
	return a.ID == b.ID && a.GitHubOwner == b.GitHubOwner && a.GitHubRepo == b.GitHubRepo && a.IssueNumber == b.IssueNumber
}

// joinCmds runs two commands. It returns one of them as it is when the other is nil.
func joinCmds(a, b tea.Cmd) tea.Cmd {
	switch {
	case a == nil:
		return b
	case b == nil:
		return a
	}
	return tea.Batch(a, b)
}

func (m *model) settle() tea.Cmd {
	ticket := m.ticket
	return tea.Tick(settleDelay, func(time.Time) tea.Msg { return settleMsg{ticket} })
}

// settled starts the read for the item the selection stopped on. While the board is
// frozen it starts nothing. Space starts it again.
func (m *model) settled(msg settleMsg) tea.Cmd {
	if msg.ticket != m.ticket || m.frozen {
		return nil
	}
	var cmds []tea.Cmd
	if v := m.ipane; v != nil && v.cancel == nil && v.pending {
		cmds = append(cmds, m.fetchIssue(v))
	}
	if v := m.ppane; v != nil && v.cancel == nil && v.pending {
		cmds = append(cmds, m.fetchPR(v))
	}
	if v := m.apane; v != nil && v.cancelFind == nil && v.pending {
		cmds = append(cmds, m.findAgents(v))
	}
	switch len(cmds) {
	case 0:
		return nil
	case 1:
		return cmds[0]
	}
	return tea.Batch(cmds...)
}

func (m *model) fetchIssue(v *issueReader) tea.Cmd {
	ctx, cancel := context.WithCancel(m.ctx)
	v.cancel = cancel
	work, gh := v.work, m.gh()
	return func() tea.Msg {
		doc, err := gh.Issue(ctx, work.GitHubOwner, work.GitHubRepo, work.IssueNumber)
		return issueResult{v, doc, err}
	}
}

// receivePaneIssue keeps a result only when its pane is still the one on screen.
func (m *model) receivePaneIssue(msg issueResult) {
	v := msg.reader
	if v.cancel != nil {
		v.cancel()
	}
	v.cancel, v.pending, v.refreshing = nil, false, false
	v.doc, v.err, v.description.width = msg.doc, msg.err, 0
	switch {
	case msg.err == nil:
		m.remember(v.work.ID, cached[githubissue.Issue]{at: m.timeNow(), val: msg.doc})
	case errors.Is(msg.err, githubissue.ErrRateLimited):
		// Asking again would only spend more of the limit, so the message stays until the lifetime ends.
		m.remember(v.work.ID, cached[githubissue.Issue]{at: m.timeNow(), err: msg.err})
	}
}

func (m *model) remember(id int64, c cached[githubissue.Issue]) {
	if m.cache.issues == nil {
		m.cache.issues = map[int64]cached[githubissue.Issue]{}
	}
	m.cache.issues[id] = c
}

// dropIssuePane stops the pane's reads. Their late results find no pane and are dropped.
func (m *model) dropIssuePane() {
	if v := m.ipane; v != nil {
		if v.cancel != nil {
			v.cancel()
		}
		if v.comments != nil && v.comments.cancel != nil {
			v.comments.cancel()
		}
	}
	m.ipane = nil
}

// toggleIssue shows or hides the Issue pane. Showing it does not move focus.
func (m *model) toggleIssue() tea.Cmd {
	if m.panes.open[paneIssue] {
		m.closePane(paneIssue)
		return nil
	}
	m.panes.show(paneIssue)
	return m.followIssue()
}

// closePane hides a pane. When it had focus, the list gets focus.
func (m *model) closePane(k paneKind) {
	m.panes.hide(k)
	switch k {
	case paneIssue:
		m.dropIssuePane()
	case panePR:
		m.dropPRPane()
	case paneAgent:
		m.dropAgentPane()
	}
}

// resumeIssue starts the read that a freeze held back.
func (m *model) resumeIssue() tea.Cmd {
	waiting := func(pending bool, cancel context.CancelFunc) bool { return pending && cancel == nil }
	if v, p, a := m.ipane, m.ppane, m.apane; (v != nil && waiting(v.pending, v.cancel)) || (p != nil && waiting(p.pending, p.cancel)) || (a != nil && waiting(a.pending, a.cancelFind)) {
		return m.settle()
	}
	return nil
}

// paneInner is the size of a pane's body: the pane without its border.
func (m *model) paneInner(k paneKind, now time.Time) (w, h int) {
	s := m.screen(now)
	f := compose(s, false)
	for _, r := range layoutPanes(s.Width, f.body, s.Panes, m.forcedFull()).panes {
		if r.kind == k {
			return max(1, r.w-2), max(1, r.h-2)
		}
	}
	return 1, 1
}

// issuePaneKey handles a key for the focused Issue pane. It reports whether the pane used the key.
func (m *model) issuePaneKey(key string, now time.Time) (tea.Cmd, bool) {
	v := m.ipane
	if v == nil || v.noRef || v.unread {
		return nil, false
	}
	switch key {
	case "c", "[", "]", "r", "up", "k", "down", "j", "pgdown", " ", "pgup", "home", "g", "end", "G":
	default:
		return nil, false
	}
	w, h := m.paneInner(paneIssue, now)
	rows := v.window(w, h)
	return m.readerKey(v, key, w, rows+2, max(1, rows-1)), true
}
