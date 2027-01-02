package tui

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"strings"
	"sync"
	"time"

	tea "charm.land/bubbletea/v2"
	"charm.land/lipgloss/v2"

	"synth.local/client/internal/agentterm"
	"synth.local/client/internal/factory"
	"synth.local/client/internal/githubissue"
	"synth.local/client/internal/observe"
)

type screen struct {
	Width, Height                          int
	Now                                    time.Time
	inbox                                  *inboxPanel
	supervisor                             *supervisorPanel
	Items                                  []factory.Work
	Counts                                 map[string]int
	Total                                  int
	Selected                               int64
	Detail                                 *factory.Work
	DetailAt                               time.Time // when Detail was last read; zero when unknown
	DetailScroll                           int
	Inspect, Follow, Frozen, Loading, Help bool
	Category, Sort, Status, Note           string
	Events                                 []string
	FeedHidden                             bool
	SortUnsupported                        bool
	HasNext, HasPrev                       bool
	Panes                                  paneSet
	IssuePane                              *issueReader // what the Issue pane shows, when it is open
	PRPane                                 *prPane      // what the PR pane shows, when it is open
	AgentPane                              *agentPane   // what the Agent pane shows, when it is open
	HelpScroll                             int          // how far the help is scrolled
	Pinned                                 bool         // the pane shows an item that is not on this page, read by ID
	// DetailNote replaces the pinned item's facts while nothing is known about it:
	// the by-ID read is still running (DetailFail false) or it failed. DetailErr is a
	// failed refresh, shown above the facts that the last good read gave.
	DetailNote, DetailErr string
	DetailFail            bool
	TeamLabel, BoardScope string
	Host                  string
	Versions              factory.Versions
	picker                *teamPicker
	issue                 *issueReader
	campaigns             *campaignPanel
	overview              *overviewPanel
	teams                 *teamsPanel
	campaignList          *campaignListPanel
	search                *issueSearch
	agents                *agentPicker
	signIn                *signInPanel
	QuitAsk               bool   // the quit confirmation is open
	Account               string // who is signed in, for the header
	SignInNeeded          bool
}

type reader interface {
	List(context.Context, factory.Query) (factory.Page, error)
	Show(context.Context, int64) (factory.Detail, error)
	Teams(context.Context) ([]factory.Team, error)
	TeamRoster(context.Context) ([]factory.TeamPreset, error)
	CampaignList(context.Context, factory.CampaignQuery) (factory.CampaignPage, error)
	CampaignHealth(context.Context, factory.Campaign) (factory.CampaignHealth, error)
	CampaignPace(context.Context, factory.Campaign) (*factory.CampaignPace, error)
	TeamMembers(context.Context, int64) ([]factory.TeamMember, error)
	TeamSummary(context.Context, int64, func() time.Time) (factory.TeamSummary, error)
	Campaigns(context.Context, int64) ([]factory.CampaignProgress, error)
	CampaignChains(context.Context, int64) ([]factory.Chain, error)
	SearchIssue(context.Context, factory.Query, int64) ([]factory.Work, error)
	AgentPanes(context.Context, int64) ([]factory.AgentPane, error)
	Inbox(context.Context, int64) (factory.Inbox, error)
	PreviewPane(context.Context, factory.AgentPane) (string, error)
	PreviewPaneTail(context.Context, factory.AgentPane) (string, error)
	Supervisor(context.Context, int64) (factory.SupervisorObservation, error)
}

type resource int

const (
	board resource = iota
	item
)

type result struct {
	resource resource
	campaign int64
	ticket   uint64
	page     factory.Page
	work     factory.Work
	err      error
}

type readState struct {
	ticket        uint64
	cancel        context.CancelFunc // non-nil only while reading
	lastGood, due time.Time
	err           error
	delay         time.Duration
	paused        bool // no comparison across a freeze
}

func (r *readState) stop() {
	if r.cancel != nil {
		r.cancel()
		r.cancel = nil
	}
	r.ticket++
	r.due = time.Time{}
}

func (r *readState) reset() {
	r.stop()
	*r = readState{ticket: r.ticket}
}

type sample struct {
	work factory.Work
	at   time.Time
}

type inspection struct {
	id int64 // Follow knows the ID before its first successful read.
	sample
	scroll    int
	observing bool // previous detail read was not already covered by the board
}

// returnPoint is the selection before a jump, and whether the jump left Needs you
// or find open underneath.
type returnPoint struct {
	sel     sample
	overlay bool
	details bool // the Details pane was open before the jump
	full    bool // a pane filled the screen before the jump
	focus   int  // the pane that had focus, or focusList
	// A jump from the campaign page keeps the page, and all the panes of the board.
	page  *campaignPanel
	panes paneSet
}

type bookmark struct {
	cursor    string
	selection sample
}

type wake uint64

type model struct {
	ctx                  context.Context
	client               reader
	interval             time.Duration
	query                factory.Query
	allTime              bool
	follow, frozen, help bool
	switchFactory        bool
	quitAsk, quitting    bool // the quit confirmation is open; the session is ending
	feedHidden           bool
	picker               *teamPicker
	issue                *issueReader
	campaigns            *campaignPanel
	overview             *overviewPanel
	overviewBack         *overviewPanel // the Overview that a count opened this board from; Esc returns to it
	overviewer           overviewReader // nil when the client cannot read the Overview
	hoster               hostReader     // nil when the client cannot read the host report
	teams                *teamsPanel
	campaignList         *campaignListPanel
	search               *issueSearch
	agents               *agentPicker
	signer               signer // nil when the client cannot sign in
	tokenNotice          tokenNoticer
	tokenSaid            bool // the "token is ignored" notice was shown in this run
	signIn               *signInPanel
	redeeming            sync.RWMutex // held while a local code is redeemed
	account              string
	inbox                *inboxPanel
	supervisor           *supervisorPanel
	proposalAttempts     map[string]proposalAttempt
	proposalOutput       *proposalOutput
	openTerminal         func(context.Context, factory.AgentPane, bool) (agentterm.Stream, error)
	teamName             string
	host                 string
	versions             factory.Versions
	checkVersions        tea.Cmd
	width, height        int

	reads    [2]readState
	page     factory.Page
	index    map[int64]int
	selected sample
	pages    []bookmark
	inspect  *inspection // follow mode: the one item the watch shows, read by ID
	pinned   *inspection // the Details pane's item while it is not on the current page, read by ID
	panes    paneSet
	returns  []returnPoint // where Esc goes back to after a jump
	// paneScroll is how far each pane is scrolled. Only Details uses it: the Issue
	// pane's reader keeps its own offset.
	paneScroll [paneKinds]int
	// The Issue pane: what GitHub reads go through, what they returned, and the pane's reader.
	github githubReader
	clock  func() time.Time
	cache  paneCache
	ticket uint64
	ipane  *issueReader
	ppane  *prPane
	apane  *agentPane
	// helpScroll is how far the help is scrolled. It is zero whenever the help closes.
	helpScroll int
	// overlayHidden hides Needs you or find while a jump from it shows the board.
	overlayHidden bool

	events    observe.Feed
	attention sample
	note      string
	noteUntil time.Time

	wakeAt     time.Time
	wakeTicket wake
	cancelWake context.CancelFunc
}

// New opens a board, or a detail-only watch when follow is a positive item ID.
func New(ctx context.Context, c *factory.Client, q factory.Query, follow int64, interval time.Duration, serverName, version string) tea.Model {
	m := newModel(ctx, c, q, follow, interval)
	m.versions = factory.Versions{TUI: version, Controller: "Unknown"}
	m.checkVersions = func() tea.Msg { return c.CheckVersions(ctx, version) }
	m.openTerminal = c.OpenAgentTerminal
	m.host = plain(serverName)
	if m.host == "" {
		m.host = plain(c.Hostname())
	}
	return m
}

func newModel(ctx context.Context, c reader, q factory.Query, follow int64, interval time.Duration) *model {
	if q.Category == "" {
		q.Category = "all"
	}
	m := &model{ctx: ctx, client: c, query: q, interval: interval, index: make(map[int64]int), panes: paneSet{focus: focusList}}
	m.signer, _ = c.(signer)
	m.tokenNotice, _ = c.(tokenNoticer)
	m.overviewer, _ = c.(overviewReader)
	m.hoster, _ = c.(hostReader)
	if follow > 0 {
		m.follow = true
		m.inspect = &inspection{id: follow}
	}
	return m
}

func (m *model) Init() tea.Cmd { return tea.Batch(m.begin(), tea.RequestBackgroundColor) }

// begin starts the first reads. Init adds the question about the terminal's background.
func (m *model) begin() tea.Cmd {
	return tea.Batch(m.refresh(), m.checkVersions, m.readAccount(), m.checkToken())
}

// All model mutation (including invalidation) happens on the Tea loop. Commands
// capture only immutable request parameters and send their results back to it.
func (m *model) start(k resource) tea.Cmd {
	r := &m.reads[k]
	if r.cancel != nil {
		return nil
	} // never queue a second refresh of this resource
	ctx, cancel := context.WithCancel(m.ctx)
	r.cancel, r.due = cancel, time.Time{}
	r.ticket++
	ticket, client := r.ticket, m.client
	if k == board {
		q, allTime := m.query, m.allTime
		return func() tea.Msg {
			msg := readBoard(ctx, client, q, allTime)
			msg.resource, msg.ticket = k, ticket
			return msg
		}
	}
	id := m.byID().id
	return func() tea.Msg {
		d, err := client.Show(ctx, id)
		return result{resource: k, ticket: ticket, work: d.Work, err: err}
	}
}

func (m *model) refresh() tea.Cmd {
	var a, b tea.Cmd
	if !m.follow {
		a = m.start(board)
	}
	if m.byID() != nil {
		b = m.start(item)
	}
	return tea.Batch(a, b)
}

func (m *model) notice(s string, now time.Time) {
	m.note, m.noteUntil = s, now.Add(4*time.Second)
}

func (m *model) compare(before, after factory.Work, now time.Time) {
	if entry := m.events.Compare(before, after); entry != "" {
		m.attention = sample{after, now}
		m.notice("Attention · "+entry, now)
	}
}

func (m *model) acceptPage(page factory.Page, now time.Time, compare bool) {
	// Compare bottom-to-top so the highest displayed changed row leads the feed.
	if compare {
		for i := len(page.Items) - 1; i >= 0; i-- {
			w := page.Items[i]
			if j, ok := m.index[w.ID]; ok {
				m.compare(m.page.Items[j], w, now)
			}
		}
	}
	m.page = page
	clear(m.index)
	for i, w := range page.Items {
		m.index[w.ID] = i
	}
	if i, ok := m.index[m.selected.work.ID]; ok {
		m.selected = sample{page.Items[i], now}
	} else if m.selected.work.ID == 0 && len(page.Items) > 0 {
		m.selected = sample{page.Items[0], now}
	}
	// The Details pane reads by ID only when its item is off this page.
	m.syncPin(now, false)
}

func (m *model) apply(msg result, now time.Time) {
	r := &m.reads[msg.resource]
	if msg.ticket != r.ticket || r.cancel == nil {
		return
	}
	r.cancel()
	r.cancel = nil
	if msg.err != nil {
		r.err = msg.err
		if errors.Is(msg.err, factory.ErrSortUnsupported) {
			return // Changing the order or a manual refresh can retry this request.
		}
		// Exponential backoff bounded at one minute (or the configured
		// interval, if longer). Saturate without overflowing durations.
		r.delay = max(r.delay, m.interval)
		r.delay += min(r.delay, max(m.interval, time.Minute)-r.delay)
	} else {
		baseline := r.lastGood.IsZero() || r.err != nil || r.paused
		_, onPage := m.index[msg.work.ID]
		// On a board, the list owns page observations. Don't double-report a
		// change from both endpoints. An off-page inspection still watches by ID.
		observing := msg.resource == board || m.follow || !onPage
		if observing && (r.err != nil || r.paused) {
			source := "board"
			if msg.resource == item {
				source = fmt.Sprintf("#%d", msg.work.ID)
			}
			switch {
			case r.err != nil:
				m.events.Add("Observation gap · " + source + " reconnected; new baseline")
			case !r.lastGood.IsZero():
				m.events.Add("Observation gap · " + source + " paused; new baseline")
			}
		}
		if msg.resource == board {
			if msg.campaign != m.query.Campaign {
				m.clearBoardHistory()
				m.query.Campaign = msg.campaign
				baseline = true
			}
			m.acceptPage(msg.page, now, !baseline)
		} else {
			ins := m.byID()
			if ins == nil {
				return
			}
			if !baseline && observing && ins.observing {
				m.compare(ins.work, msg.work, now)
			}
			ins.observing = observing
			ins.sample = sample{msg.work, now}
			if m.selected.work.ID == msg.work.ID && !onPage {
				m.selected = ins.sample
			}
		}
		r.lastGood, r.err, r.paused, r.delay = now, nil, m.frozen, m.interval
	}
	if !m.frozen {
		r.due = now.Add(r.delay)
	}
}

// byID is the inspection that is read by ID: the followed item, or the pinned one.
func (m *model) byID() *inspection {
	if m.follow {
		return m.inspect
	}
	return m.pinned
}

// shown is the work item the screen is about.
func (m *model) shown() factory.Work {
	if m.follow && m.inspect != nil {
		return m.inspect.work
	}
	return m.selected.work
}

// onPage says whether the item is in the current page of the list.
func (m *model) onPage(id int64) bool {
	_, ok := m.index[id]
	return ok
}

// syncPin keeps the Details pane's by-ID read in step with the selection. The
// pane reads by ID only while it is open and its item is not on the page. It starts
// that read at once when start is true, and otherwise makes it due now.
func (m *model) syncPin(now time.Time, start bool) tea.Cmd {
	if m.follow {
		return nil
	}
	id := m.selected.work.ID
	if !m.panes.open[paneDetails] || id == 0 || m.onPage(id) {
		if m.pinned != nil {
			m.pinned = nil
			m.reads[item].reset()
		}
		return nil
	}
	if m.pinned != nil && m.pinned.id == id {
		return nil
	}
	m.reads[item].reset()
	m.pinned = &inspection{id: id, sample: m.selected}
	if start {
		return m.start(item)
	}
	m.reads[item].due = now
	return nil
}

// selectWork is the one place a selection in the list changes. It drops a pin: the
// selection is on the page again.
func (m *model) selectWork(s sample) tea.Cmd {
	if s.work.ID != m.selected.work.ID {
		m.paneScroll = [paneKinds]int{} // a new item reads from its top
	}
	m.selected = s
	if m.pinned != nil {
		m.pinned = nil
		m.reads[item].reset()
	}
	return nil
}

// showWork makes the Details pane show an item for a jump. An item on the current
// page is selected. Any other is pinned: the pane shows it by ID, with "not in this list".
func (m *model) showWork(s sample, now time.Time) tea.Cmd {
	m.panes.show(paneDetails) // a jump opens Details, and leaves any full screen that would hide it
	if i, ok := m.index[s.work.ID]; ok {
		return m.selectWork(sample{m.page.Items[i], m.reads[board].lastGood})
	}
	if s.work.ID != m.selected.work.ID {
		m.paneScroll = [paneKinds]int{} // a new item reads from its top
	}
	m.selected = s
	return m.syncPin(now, true)
}

// jumpFromPanel shows an item chosen in Needs you or find. The panel stays open
// underneath, out of sight, and Esc brings it back.
func (m *model) jumpFromPanel(s sample, now time.Time) tea.Cmd {
	m.returns = append(m.returns, returnPoint{sel: m.selected, overlay: true, details: m.panes.open[paneDetails], full: m.panes.full, focus: m.panes.focus})
	m.overlayHidden = true
	return m.showWork(s, now)
}

// takeOverlay is called before n or / opens a panel. After a jump from Needs you or
// find, that panel is open but out of sight. The new panel replaces it, so the new
// one is drawn and gets the keys, and the jump no longer returns to the old one. Esc
// from the new panel lands on the board, with the jumped item still shown.
func (m *model) takeOverlay() {
	m.overlayHidden = false
	m.closeInbox()
	m.closeSearch()
	kept := m.returns[:0]
	for _, rp := range m.returns {
		if !rp.overlay {
			kept = append(kept, rp)
		}
	}
	clear(m.returns[len(kept):])
	m.returns = kept
}

func (m *model) closeDetails() {
	m.panes.hide(paneDetails)
	m.paneScroll[paneDetails] = 0
	m.pinned = nil
	m.returns = nil
	m.overlayHidden = false
	m.reads[item].reset()
}

// endJump forgets a jump: the return points and a panel left hidden by it. A new page
// or filter replaces the list the jump came from, so Esc cannot return into it.
func (m *model) endJump() {
	m.takeOverlay()
	m.returns = nil
}

// back undoes the last jump, or else closes the Details pane.
func (m *model) back(now time.Time) tea.Cmd {
	if n := len(m.returns); n > 0 {
		rp := m.returns[n-1]
		m.returns[n-1] = returnPoint{}
		m.returns = m.returns[:n-1]
		if rp.page != nil {
			return m.backToCampaigns(rp, now)
		}
		m.selected = rp.sel
		m.paneScroll = [paneKinds]int{}
		if rp.overlay {
			m.overlayHidden = false
		}
		m.pinned = nil
		m.reads[item].reset()
		if !rp.details { // Details was closed before the jump: it is closed again
			m.closeDetails()
		}
		// The focus and the full screen that the jump left come back, when their pane is still open.
		if rp.focus == focusList || m.panes.open[rp.focus] {
			m.panes.focus = rp.focus
		}
		m.panes.full = rp.full && len(m.panes.visible()) > 0
		if !rp.details {
			return nil
		}
		return m.syncPin(now, true)
	}
	// Esc closes the pane that has focus, else the first open pane in this order: Details, Issue, PR.
	closing, found := paneKind(0), false
	if f := m.panes.focus; f >= 0 && f < paneKinds && m.panes.open[f] {
		closing, found = paneKind(f), true
	}
	for _, k := range []paneKind{paneDetails, paneIssue, panePR, paneAgent} {
		if !found && m.panes.open[k] {
			closing, found = k, true
		}
	}
	if !found {
		return nil
	}
	if closing == paneDetails {
		m.closeDetails()
	} else {
		m.closePane(closing)
	}
	return nil
}

func (m *model) jump(now time.Time) tea.Cmd {
	s := m.attention
	if s.work.ID == 0 {
		m.notice("No observed transition into attention yet", now)
		return nil
	}
	if m.follow {
		if m.inspect.id == s.work.ID {
			m.notice("Already inspecting the latest attention item", now)
		}
		return nil
	}
	if m.panes.open[paneDetails] && m.selected.work.ID == s.work.ID {
		m.notice("Already inspecting the latest attention item", now)
		return nil
	}
	m.returns = append(m.returns, returnPoint{sel: m.selected, details: m.panes.open[paneDetails], full: m.panes.full, focus: m.panes.focus})
	if i, ok := m.index[s.work.ID]; ok {
		s = sample{m.page.Items[i], m.reads[board].lastGood}
	}
	return m.showWork(s, now)
}

func (m *model) move(direction int, now time.Time) tea.Cmd {
	if m.follow {
		limit := maxDetailScroll(m.screen(now))
		m.inspect.scroll = max(0, min(limit, min(m.inspect.scroll, limit)+direction))
		return nil
	}
	if len(m.page.Items) == 0 {
		return nil
	}
	i, found := m.index[m.selected.work.ID]
	if !found {
		if direction > 0 {
			i = -1
		} else {
			i = len(m.page.Items)
		}
	}
	i = max(0, min(len(m.page.Items)-1, i+direction))
	return m.selectWork(sample{m.page.Items[i], m.reads[board].lastGood})
}

var categoryCycle = slices.Concat([]string{"all"}, factory.BoardCategories(), []string{"open"})

func (m *model) changePage(cursor string, selection sample) tea.Cmd {
	m.reads[board].reset()
	m.query.Cursor, m.selected = cursor, selection
	m.pinned = nil // a new page has its own selection
	m.reads[item].reset()
	m.paneScroll = [paneKinds]int{} // and reads from its top
	m.endJump()
	m.page = factory.Page{}
	clear(m.index)
	m.note = ""
	m.noteUntil = time.Time{}
	return m.start(board)
}

func (m *model) key(key string, now time.Time) tea.Cmd {
	asked := m.quitAsk
	cmd := m.keyPress(key, now)
	if key == "q" || key == "ctrl+c" || asked || m.quitAsk {
		return cmd
	}
	if follow := m.followIssue(); follow != nil { // the selection may have moved
		return tea.Batch(cmd, follow)
	}
	return cmd
}

func (m *model) keyPress(key string, now time.Time) tea.Cmd {
	if key == "ctrl+c" {
		return m.quit()
	}
	if m.quitAsk {
		return m.quitKey(key)
	}
	if key == "q" && !m.takesText() {
		m.quitAsk = true
		return nil
	}
	if m.signIn != nil {
		return m.signInKey(key, now)
	}
	if m.supervisor != nil {
		return m.supervisorKey(key)
	}
	if m.agents != nil {
		return m.agentKey(key)
	}
	if m.issue != nil {
		m.issue.linkNotice = ""
		if key == "o" || key == "y" {
			return issueLink(key, m.issue.work, m.issue)
		}
		return m.issueKey(key)
	}
	if m.campaignList != nil {
		return m.campaignListKey(key)
	}
	if m.teams != nil {
		return m.teamsKey(key)
	}
	if m.picker != nil {
		return m.teamKey(key)
	}
	if m.overview != nil {
		return m.overviewKey(key, now)
	}
	if m.campaigns != nil {
		return m.campaignKey(key, now)
	}
	if m.inbox != nil && !m.overlayHidden {
		return m.inboxKey(key, now)
	}
	if m.search != nil && !m.overlayHidden {
		return m.searchKey(key, now)
	}
	if key == "?" {
		m.help = !m.help
		m.helpScroll = 0
		return nil
	}
	if m.help {
		return m.helpKey(key, now)
	}
	if !m.follow {
		if cmd, used := m.paneGlobal(key, now); used {
			return cmd
		}
		if f := m.panes.focus; f != focusList && m.panes.open[f] && !globalKey(key) {
			if cmd, used := m.paneKey(paneKind(f), key, now); used {
				return cmd
			}
			if listOnlyKey(key) {
				return nil
			}
		}
	}
	switch key {
	case "F":
		if !m.follow {
			m.switchFactory = true
			return m.quit()
		}
	case "I":
		return m.openSignIn(now)
	case "O":
		return m.signOut(now)
	case "S":
		if !m.follow {
			if m.query.Team == 0 {
				return m.pickTeam(true)
			}
			return m.openSupervisor(factory.Team{ID: m.query.Team, Name: m.teamName})
		}
	case "n":
		if !m.follow {
			m.takeOverlay()
			m.inbox = &inboxPanel{team: m.query.Team}
			return m.readInbox()
		}
	case "m":
		return m.pickAgent()
	case "/":
		if !m.follow {
			if m.query.Team != 0 && !m.allTime && m.page.Counts == nil &&
				(m.frozen || m.reads[board].cancel != nil || m.reads[board].err != nil) {
				m.notice("Wait for campaign scope or press w for all time", now)
				return nil
			}
			m.takeOverlay()
			m.search = &issueSearch{}
		}
	case "v":
		m.feedHidden = !m.feedHidden
	case "H":
		if !m.follow {
			return m.openOverview(now)
		}
	case "p":
		// A new page ends the way back to an old one. The way back to Needs you or find stays.
		m.returns = slices.DeleteFunc(m.returns, func(rp returnPoint) bool { return rp.page != nil })
		m.campaigns = &campaignPanel{team: m.query.Team, name: m.teamName}
		return m.readCampaigns()
	case "i", "o", "y":
		if key == "i" && !m.follow {
			return m.toggleIssue() // on the board, i shows or hides the Issue pane
		}
		work := m.shown()
		if !githubissue.ValidRef(work.GitHubOwner, work.GitHubRepo, work.IssueNumber) {
			m.notice("No GitHub issue reference for this selection", now)
			return nil
		}
		if key != "i" {
			return issueLink(key, work, nil)
		}
		return m.readIssue(work) // follow mode keeps the full-screen reader
	case "P":
		work := m.shown()
		url := pullURL(work)
		if url == "" {
			m.notice("No pull request for this selection", now)
			return nil
		}
		return openURL(url, nil)
	case "C":
		if !m.follow {
			return m.openCampaignList()
		}
	case "T":
		if !m.follow {
			return m.openTeams()
		}
	case "t":
		if !m.follow {
			return m.pickTeam(false)
		}
	case "w":
		if !m.follow && m.query.Team != 0 {
			return m.switchScope(!m.allTime)
		}
	case "up", "k":
		return m.move(-1, now)
	case "down", "j":
		return m.move(1, now)
	case "r":
		return m.refresh()
	case " ":
		m.frozen = !m.frozen
		if !m.frozen {
			return tea.Batch(m.refresh(), m.resumeIssue())
		}
		for i := range m.reads {
			m.reads[i].stop()
			m.reads[i].paused = true
		}
	case "a":
		return m.jump(now)
	case "enter", "d":
		if m.follow {
			return nil
		}
		// d and Enter show or hide the Details pane.
		if m.panes.open[paneDetails] {
			if i := m.campaignReturn(); i >= 0 {
				rp := m.returns[i]
				clear(m.returns[i:])
				m.returns = m.returns[:i]
				return m.backToCampaigns(rp, now)
			}
			m.closeDetails()
			return nil
		}
		if m.selected.work.ID != 0 {
			m.panes.show(paneDetails)
			return m.syncPin(now, true)
		}
	case "esc":
		if m.follow {
			return nil
		}
		if len(m.returns) > 0 || len(m.panes.visible()) > 0 {
			return m.back(now)
		}
		if m.overviewBack != nil {
			return m.returnToOverview()
		}
	case "s", "c", "[", "]":
		if m.follow {
			return nil
		}
		switch key {
		case "s":
			switch {
			case errors.Is(m.reads[board].err, factory.ErrSortUnsupported), m.query.Sort == "priority":
				m.query.Sort = ""
			case m.query.Sort == "status":
				m.query.Sort = "priority"
			default:
				m.query.Sort = "status"
			}
			m.pages = nil
			return m.changePage("", sample{})
		case "c":
			next := 0
			for i, c := range categoryCycle {
				if m.query.Category == c {
					next = (i + 1) % len(categoryCycle)
					break
				}
			}
			m.query.Category = categoryCycle[next]
			m.pages = nil
			return m.changePage("", sample{})
		case "]":
			if m.page.NextCursor != "" {
				m.pages = append(m.pages, bookmark{m.query.Cursor, m.selected})
				return m.changePage(m.page.NextCursor, sample{})
			}
		case "[":
			if n := len(m.pages); n > 0 {
				prev := m.pages[n-1]
				m.pages[n-1] = bookmark{}
				m.pages = m.pages[:n-1]
				return m.changePage(prev.cursor, prev.selection)
			}
		}
	}
	return nil
}

// One cancellable wakeup serves both resources' deadlines, freshness labels
// and the transient highlight. There is no frame/animation loop.
func (m *model) stopWake() {
	if m.cancelWake != nil {
		m.cancelWake()
		m.cancelWake = nil
	}
	m.wakeAt = time.Time{}
	m.wakeTicket++
}

func (m *model) schedule(now time.Time) tea.Cmd {
	at := m.noteUntil
	earliest := func(t time.Time) {
		if !t.IsZero() && (at.IsZero() || t.Before(at)) {
			at = t
		}
	}
	for i := range m.reads {
		earliest(m.reads[i].due)
	}
	earliest(m.agentExpiry(now))
	earliest(m.agentRefreshDue())
	if m.supervisor != nil {
		earliest(m.supervisor.due)
		if p := m.supervisor.proposal; p != nil {
			earliest(p.due)
		}
	} else if m.inbox != nil && !m.overlayHidden && m.agents == nil {
		earliest(m.inbox.due)
	}
	if m.overview != nil {
		earliest(m.overview.due)
		if o := m.overview.counts; o != nil {
			earliest(age(o.GeneratedAt, now).next)
		}
		// The screen changes when the host report gets old, also while nothing is read.
		if h := m.overview.host; h != nil {
			_, sampled := memorySample(h)
			if t := m.overview.hostSent.Add(hostStale - sampled); t.After(now) {
				earliest(t)
			}
		}
	} else if m.campaigns != nil {
		earliest(m.campaigns.due)
		earliest(age(m.campaigns.lastGood, now).next) // the page shows the age of its reading
	} else if !m.help && m.issue == nil {
		_, seen := m.displayRead()
		earliest(age(seen, now).next)
	}
	if at.Equal(m.wakeAt) {
		return nil
	}
	m.stopWake()
	if at.IsZero() {
		return nil
	}
	ctx, cancel := context.WithCancel(m.ctx)
	m.cancelWake, m.wakeAt = cancel, at
	ticket := m.wakeTicket
	return func() tea.Msg {
		t := time.NewTimer(time.Until(at))
		defer t.Stop()
		select {
		case <-ctx.Done():
			return nil
		case <-t.C:
			return ticket
		}
	}
}

func (m *model) Update(msg tea.Msg) (tea.Model, tea.Cmd) {
	now := time.Now()
	var cmd tea.Cmd
	switch msg := msg.(type) {
	case factory.Versions:
		m.versions = msg
	case tea.WindowSizeMsg:
		if a := m.supervisor; a != nil && a.proposal != nil && (m.width != msg.Width || m.height != msg.Height) {
			a.proposal.page, a.proposal.frame = 0, nil
		}
		m.width, m.height = msg.Width, msg.Height
		if m.issue != nil {
			m.issue.layout(m.width, m.height)
		}
	case tea.BackgroundColorMsg:
		setBackground(msg.IsDark())
	case tea.ColorProfileMsg:
		setColourProfile(lipgloss.Complete(msg.Profile))
	case tea.PasteMsg:
		switch p := m.signIn; {
		case p != nil: // a pasted code must not reach the finder under the panel
			if p.phase == "local" {
				p.typed = append(p.typed, []rune(strings.TrimSpace(msg.Content))...)
			}
		case m.search != nil && !m.overlayHidden:
			m.search.typeText(msg.Content)
		}
	case tea.KeyPressMsg:
		k := msg.String()
		if k == "space" {
			k = " " // v2 names the space bar; the board's keys and tests use the character
		}
		cmd = m.key(k, now)
		if m.quitting || m.switchFactory {
			return m, cmd
		}
	case campaignFound:
		cmd = m.receiveFound(msg, now)
	case issueLinkNotice:
		if msg.reader == nil && m.campaigns != nil {
			m.campaigns.note = msg.text // the page shows its notices in its footer
		} else if msg.reader == nil {
			m.notice(msg.text, now)
		} else if m.issue == msg.reader {
			m.issue.linkNotice = msg.text
		}
	case issueResult:
		m.receiveIssue(msg)
	case pullResult:
		m.receivePR(msg)
	case agentFound:
		cmd = m.receiveAgentFound(msg)
	case agentTail:
		m.receiveAgentTail(msg)
	case settleMsg:
		cmd = m.settled(msg)
	case commentResult:
		m.receiveComments(msg)
	case signInStarted:
		cmd = m.receiveSignInStarted(msg, now)
	case signInChoice:
		m.receiveSignInChoice(msg)
	case signInTick:
		cmd = m.receiveSignInTick(msg, now)
	case signInPolled:
		cmd = m.receiveSignInPolled(msg, now)
	case signInFinished:
		cmd = m.receiveSignInFinished(msg, now)
	case signedOut:
		cmd = m.receiveSignedOut(msg, now)
	case tokenIgnored:
		if bool(msg) && !m.tokenSaid {
			m.tokenSaid = true
			m.notice(tokenIgnoredText, now)
		}
	case account:
		if msg.ok {
			m.account = accountLabel(msg.identity)
		}
	case supervisorResult:
		m.receiveSupervisor(msg, now)
	case proposalResult:
		cmd = m.receiveProposal(msg)
	case inboxResult:
		m.receiveInbox(msg, now)
	case previewResult:
		m.receivePreview(msg)
	case agentResult:
		m.receiveAgents(msg)
	case agentDetached:
		if m.agents == msg.picker {
			m.agents.err = nil
			if errors.Is(msg.err, factory.ErrTerminalRefused) {
				m.agents.err = factory.ErrTerminalRefused // also ends a session, so no "Attach failed"
			} else if msg.err != nil {
				m.agents.err = fmt.Errorf("Attach failed: %w", msg.err)
			}
		}
	case searchResult:
		m.receiveSearch(msg, now)
	case campaignResult:
		m.receiveCampaigns(msg, now)
	case overviewResult:
		cmd = m.receiveOverview(msg, now)
	case overviewCampaignsResult:
		cmd = m.receiveOverviewCampaigns(msg, now)
	case hostResult:
		m.receiveHost(msg)
	case teamResult:
		m.receiveTeams(msg)
	case campaignRetroResult:
		m.receiveCampaignRetro(msg, now)
	case campaignListResult:
		m.receiveCampaignList(msg, now)
	case teamsResult:
		cmd = m.receiveTeamsRoster(msg, now)
	case teamDetailResult:
		m.receiveTeamDetail(msg, now)
	case result:
		m.apply(msg, now)
		cmd = m.followIssue()      // a new page can move the selection
		if msg.resource == board { // the output of the agent is read on each board read
			cmd = joinCmds(cmd, m.agentTick())
		}
	case wake:
		if msg != m.wakeTicket {
			return m, nil
		}
		m.stopWake()
		if !m.noteUntil.IsZero() && !now.Before(m.noteUntil) {
			m.note, m.noteUntil = "", time.Time{}
		}
		var a, b, campaigns tea.Cmd
		if t := m.reads[board].due; !t.IsZero() && !now.Before(t) {
			a = m.start(board)
		}
		if t := m.reads[item].due; !t.IsZero() && !now.Before(t) {
			b = m.start(item)
		}
		if p := m.campaigns; p != nil && !p.due.IsZero() && !now.Before(p.due) {
			campaigns = m.readCampaigns()
		}
		if p := m.overview; p != nil && !p.due.IsZero() && !now.Before(p.due) {
			campaigns = tea.Batch(campaigns, m.readOverview())
		}
		var inbox tea.Cmd
		if p := m.inbox; p != nil && m.supervisor == nil && !m.overlayHidden && m.agents == nil && !p.due.IsZero() && !now.Before(p.due) {
			inbox = m.readInbox()
		}
		var agents tea.Cmd
		if t := m.agentRefreshDue(); !t.IsZero() && !now.Before(t) {
			agents = m.refreshAgents()
		}
		var supervisor, proposal tea.Cmd
		if p := m.supervisor; p != nil && !p.due.IsZero() && !now.Before(p.due) {
			supervisor = m.readSupervisor()
		}
		if a := m.supervisor; a != nil && a.proposal != nil && !a.proposal.due.IsZero() && !now.Before(a.proposal.due) {
			proposal = m.proposalCall("progress")
		}
		cmd = tea.Batch(a, b, campaigns, inbox, agents, supervisor, proposal)
	}
	return m, tea.Batch(cmd, m.schedule(now))
}

type observationAge struct {
	n      int64
	suffix string
	next   time.Time
}

func (a observationAge) String() string {
	if a.next.IsZero() {
		return "no successful read"
	}
	return fmt.Sprintf("last read %d%s ago", a.n, a.suffix)
}

func age(at, now time.Time) observationAge {
	if at.IsZero() {
		return observationAge{}
	}
	d := max(time.Duration(0), now.Sub(at))
	unit := time.Second
	suffix := "s"
	if d >= time.Hour {
		unit, suffix = time.Hour, "h"
	} else if d >= time.Minute {
		unit, suffix = time.Minute, "m"
	}
	n := d / unit
	return observationAge{int64(n), suffix, at.Add((n + 1) * unit)}
}

func (m *model) displayRead() (*readState, time.Time) {
	if !m.follow {
		return &m.reads[board], m.reads[board].lastGood
	}
	return &m.reads[item], m.inspect.at
}

func (m *model) screen(now time.Time) screen {
	r, seen := m.displayRead()
	s := screen{Width: m.width, Height: m.height, Items: m.page.Items, Counts: m.page.Counts, Total: m.page.Total, Selected: m.selected.work.ID,
		Inspect: m.follow, Follow: m.follow, Panes: m.panes, Pinned: m.pinned != nil, Frozen: m.frozen, Loading: r.cancel != nil, Help: m.help, HelpScroll: m.helpScroll,
		Category: m.query.Category, Note: m.note, Events: m.events.Entries(), HasNext: m.page.NextCursor != "", HasPrev: len(m.pages) > 0}
	s.Now = now
	s.supervisor = m.supervisor
	s.Sort = m.query.Sort
	s.SortUnsupported = errors.Is(m.reads[board].err, factory.ErrSortUnsupported)
	if !m.overlayHidden {
		s.inbox = m.inbox
	}
	s.DetailScroll = m.paneScroll[paneDetails]
	if m.panes.open[paneIssue] {
		s.IssuePane = m.ipane
	}
	if m.panes.open[panePR] {
		s.PRPane = m.ppane
	}
	if m.panes.open[paneAgent] {
		s.AgentPane = m.apane
	}
	s.QuitAsk = m.quitAsk
	s.Host = m.host
	s.Versions = m.versions
	s.FeedHidden = m.feedHidden
	s.picker = m.picker
	s.agents = m.agents
	s.issue = m.issue
	s.campaigns = m.campaigns
	s.overview = m.overview
	s.teams = m.teams
	s.campaignList = m.campaignList
	s.signIn, s.Account = m.signIn, m.account
	s.SignInNeeded = m.signer != nil && m.signIn == nil && m.signer.SignInNeeded()
	if !m.overlayHidden {
		s.search = m.search
	}
	if m.query.Team > 0 && !m.follow {
		name := m.teamName
		if name == "" && len(m.page.Items) > 0 {
			name = m.page.Items[0].Team
		}
		s.TeamLabel = teamLabel(factory.Team{ID: m.query.Team, Name: name})
		s.BoardScope = m.boardScope()
	}
	if m.follow {
		s.Selected, s.DetailScroll = m.inspect.id, m.inspect.scroll
		if m.inspect.work.ID != 0 {
			s.Detail, s.DetailAt = &m.inspect.work, m.inspect.at
		}
	} else if m.selected.work.ID != 0 {
		s.Detail, s.DetailAt = &m.selected.work, m.selected.at
	}
	if p := m.pinned; p != nil && !m.follow {
		r := &m.reads[item]
		switch {
		case p.at.IsZero() && r.err != nil:
			s.DetailNote, s.DetailFail = "Details unavailable · "+plain(r.err.Error()), true
		case p.at.IsZero():
			s.DetailNote = "Reading details…"
		case r.err != nil:
			s.DetailErr = "Detail read failed · " + plain(r.err.Error()) + " · " + age(p.at, now).String()
		}
	}
	if !m.follow && s.Note == "" && s.Selected != 0 && !m.reads[board].lastGood.IsZero() {
		if _, ok := m.index[s.Selected]; !ok {
			if s.Pinned {
				s.Note = fmt.Sprintf("#%d is not on this page · inspecting by ID", s.Selected)
			} else {
				s.Note = fmt.Sprintf("#%d is not on this page · showing last observation", s.Selected)
			}
		}
	}
	fresh := age(seen, now).String()
	switch {
	case errors.Is(r.err, factory.ErrSortUnsupported):
		s.Status = "Sort unavailable"
	case errors.Is(r.err, factory.ErrSchema) && m.versions.Warning() != "":
		s.Status = "Disconnected · " + fresh
	case r.err != nil:
		s.Status = "Disconnected · " + fresh + " · " + r.err.Error()
	case m.frozen:
		s.Status = "Frozen · " + fresh
	case seen.IsZero():
		s.Status = "Connecting · " + fresh
	case r.lastGood.IsZero():
		s.Status = "Cached · " + fresh
	default:
		s.Status = "Live · " + fresh
	}
	if m.frozen && r.err != nil {
		s.Status = "Frozen · " + s.Status
	}
	return s
}

// View is the board on the alternate screen. Tests read view.
func (m *model) View() tea.View {
	v := tea.NewView(m.view())
	v.AltScreen = true
	v.WindowTitle = m.proposalTitle()
	return v
}

func (m *model) view() string {
	return render(m.screen(time.Now()))
}

// helpKey handles a key while the help is open. Esc closes it, and the scroll keys move it when it is cut off.
func (m *model) helpKey(key string, now time.Time) tea.Cmd {
	s := m.screen(now)
	text, limit := helpLayout(len(helpRows(s, false)), compose(s, false).body)
	at := &m.helpScroll
	*at = min(max(*at, 0), limit) // the help may have got shorter, or the terminal taller, since it was drawn
	switch key {
	case "esc":
		m.help, m.helpScroll = false, 0
	case "up", "k":
		*at--
	case "down", "j":
		*at++
	case "pgup":
		*at -= max(1, text-1)
	case "pgdown", " ":
		*at += max(1, text-1)
	case "home", "g":
		*at = 0
	case "end", "G":
		*at = limit
	}
	*at = min(max(*at, 0), limit)
	return nil
}
