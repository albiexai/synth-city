package tui

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"time"

	tea "charm.land/bubbletea/v2"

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
	CanRecall                              bool
	TeamLabel, BoardScope                  string
	Host                                   string
	Versions                               factory.Versions
	picker                                 *teamPicker
	issue                                  *issueReader
	campaigns                              *campaignPanel
	overview                               *overviewPanel
	teams                                  *teamsPanel
	campaignList                           *campaignListPanel
	search                                 *issueSearch
	agents                                 *agentPicker
	signIn                                 *signInPanel
	Account                                string // who is signed in, for the header
	SignInNeeded                           bool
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
	SearchIssue(context.Context, factory.Query, int64) ([]factory.Work, error)
	AgentPanes(context.Context, int64) ([]factory.AgentPane, error)
	Inbox(context.Context, int64) (factory.Inbox, error)
	PreviewPane(context.Context, factory.AgentPane) (string, error)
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
	feedHidden           bool
	picker               *teamPicker
	issue                *issueReader
	campaigns            *campaignPanel
	overview             *overviewPanel
	overviewBack         *overviewPanel // the Overview that a count opened this board from; Esc returns to it
	overviewer           overviewReader // nil when the client cannot read the Overview
	teams                *teamsPanel
	campaignList         *campaignListPanel
	search               *issueSearch
	agents               *agentPicker
	signer               signer // nil when the client cannot sign in
	tokenNotice          tokenNoticer
	tokenSaid            bool // the "token is ignored" notice was shown in this run
	signIn               *signInPanel
	account              string
	inbox                *inboxPanel
	supervisor           *supervisorPanel
	openTerminal         func(context.Context, factory.AgentPane, bool) (agentterm.Stream, error)
	teamName             string
	host                 string
	versions             factory.Versions
	checkVersions        tea.Cmd
	width, height        int

	reads     [2]readState
	page      factory.Page
	index     map[int64]int
	selected  sample
	pages     []bookmark
	inspect   *inspection
	lastPanel *inspection
	returns   []inspection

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
	m := &model{ctx: ctx, client: c, query: q, interval: interval, index: make(map[int64]int)}
	m.signer, _ = c.(signer)
	m.tokenNotice, _ = c.(tokenNoticer)
	m.overviewer, _ = c.(overviewReader)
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
	id := m.inspect.id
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
	if m.inspect != nil {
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
	// The list already contains usable detail. Don't replace a detail-endpoint
	// observation with a concurrent list read, which could be older.
	if m.inspect != nil {
		if i, ok := m.index[m.inspect.id]; ok {
			m.inspect.observing = false
			if m.reads[item].lastGood.IsZero() {
				m.inspect.sample = sample{page.Items[i], now}
			}
		}
	}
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
			if !baseline && observing && m.inspect.observing {
				m.compare(m.inspect.work, msg.work, now)
			}
			m.inspect.observing = observing
			m.inspect.sample = sample{msg.work, now}
			if m.selected.work.ID == msg.work.ID && !onPage {
				m.selected = m.inspect.sample
			}
		}
		r.lastGood, r.err, r.paused, r.delay = now, nil, m.frozen, m.interval
	}
	if !m.frozen {
		r.due = now.Add(r.delay)
	}
}

func (m *model) open(v inspection) tea.Cmd {
	m.reads[item].reset()
	m.inspect = &v
	return m.start(item)
}

func (m *model) hideDetails() {
	m.lastPanel, m.inspect = m.inspect, nil
	m.returns = nil
	m.reads[item].reset()
}

func (m *model) back() tea.Cmd {
	if n := len(m.returns); n > 0 {
		v := m.returns[n-1]
		m.returns[n-1] = inspection{}
		m.returns = m.returns[:n-1]
		return m.open(v)
	}
	if !m.follow {
		m.hideDetails()
	}
	return nil
}

func (m *model) jump(now time.Time) tea.Cmd {
	s := m.attention
	if s.work.ID == 0 {
		m.notice("No observed transition into attention yet", now)
		return nil
	}
	if m.inspect != nil {
		if m.inspect.id == s.work.ID {
			m.notice("Already inspecting the latest attention item", now)
			return nil
		}
		m.returns = append(m.returns, *m.inspect)
	}
	if i, ok := m.index[s.work.ID]; ok {
		s = sample{m.page.Items[i], m.reads[board].lastGood}
	}
	return m.open(inspection{id: s.work.ID, sample: s})
}

func (m *model) move(direction int, now time.Time) {
	if m.inspect != nil {
		limit := maxDetailScroll(m.screen(now))
		m.inspect.scroll = max(0, min(limit, min(m.inspect.scroll, limit)+direction))
		return
	}
	if len(m.page.Items) == 0 {
		return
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
	m.selected = sample{m.page.Items[i], m.reads[board].lastGood}
}

var categoryCycle = slices.Concat([]string{"all"}, factory.BoardCategories(), []string{"open"})

func (m *model) changePage(cursor string, selection sample) tea.Cmd {
	m.reads[board].reset()
	m.query.Cursor, m.selected = cursor, selection
	m.lastPanel = nil
	m.page = factory.Page{}
	clear(m.index)
	m.note = ""
	m.noteUntil = time.Time{}
	return m.start(board)
}

func (m *model) key(key string, now time.Time) tea.Cmd {
	if key == "q" || key == "ctrl+c" {
		m.closePicker()
		m.closeTeams()
		m.closeCampaignList()
		m.closeIssue()
		m.closeCampaigns()
		m.closeOverview()
		m.closeSearch()
		m.closeAgents()
		m.closeInbox()
		m.closeSupervisor()
		m.closeSignIn()
		for i := range m.reads {
			m.reads[i].stop()
		}
		m.stopWake()
		return tea.Quit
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
		return m.campaignKey(key)
	}
	if m.inbox != nil && m.inspect == nil {
		return m.inboxKey(key)
	}
	if m.search != nil && m.inspect == nil {
		return m.searchKey(key)
	}
	if key == "?" {
		m.help = !m.help
		return nil
	}
	if m.help {
		if key == "esc" {
			m.help = false
		}
		return nil
	}
	switch key {
	case "F":
		if !m.follow && m.inspect == nil {
			m.switchFactory = true
			return m.key("q", now)
		}
	case "I":
		return m.openSignIn(now)
	case "O":
		return m.signOut(now)
	case "S":
		if m.inspect == nil {
			if m.query.Team == 0 {
				return m.pickTeam(true)
			}
			return m.openSupervisor(factory.Team{ID: m.query.Team, Name: m.teamName})
		}
	case "n":
		if m.inspect == nil {
			m.inbox = &inboxPanel{team: m.query.Team}
			return m.readInbox()
		}
	case "m":
		return m.pickAgent()
	case "/":
		if m.inspect == nil {
			if m.query.Team != 0 && !m.allTime && m.page.Counts == nil &&
				(m.frozen || m.reads[board].cancel != nil || m.reads[board].err != nil) {
				m.notice("Wait for campaign scope or press w for all time", now)
				return nil
			}
			m.search = &issueSearch{}
		}
	case "v":
		m.feedHidden = !m.feedHidden
	case "H":
		if m.inspect == nil {
			return m.openOverview(now)
		}
	case "p":
		m.campaigns = &campaignPanel{team: m.query.Team}
		return m.readCampaigns()
	case "i", "o", "y":
		work := m.selected.work
		if m.inspect != nil {
			work = m.inspect.work
		}
		if !githubissue.ValidRef(work.GitHubOwner, work.GitHubRepo, work.IssueNumber) {
			m.notice("No GitHub issue reference for this selection", now)
			return nil
		}
		if key != "i" {
			return issueLink(key, work, nil)
		}
		return m.readIssue(work)
	case "P":
		work := m.selected.work
		if m.inspect != nil {
			work = m.inspect.work
		}
		url := pullURL(work)
		if url == "" {
			m.notice("No pull request for this selection", now)
			return nil
		}
		return openURL(url, nil)
	case "C":
		if m.inspect == nil {
			return m.openCampaignList()
		}
	case "T":
		if m.inspect == nil {
			return m.openTeams()
		}
	case "t":
		if m.inspect == nil {
			return m.pickTeam(false)
		}
	case "w":
		if m.inspect == nil && m.query.Team != 0 {
			return m.switchScope(!m.allTime)
		}
	case "up", "k":
		m.move(-1, now)
	case "down", "j":
		m.move(1, now)
	case "r":
		return m.refresh()
	case " ":
		m.frozen = !m.frozen
		if !m.frozen {
			return m.refresh()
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
		if m.inspect != nil {
			if key == "d" {
				m.hideDetails()
			}
			return nil
		}
		v := inspection{id: m.selected.work.ID, sample: m.selected}
		if last := m.lastPanel; last != nil && (key == "d" || last.id == v.id) {
			v = *last
			if i, ok := m.index[v.id]; ok && m.reads[board].lastGood.After(v.at) {
				v.sample = sample{m.page.Items[i], m.reads[board].lastGood}
			}
		}
		if v.id != 0 {
			return m.open(v)
		}
	case "esc":
		if m.inspect != nil {
			return m.back()
		}
		if m.overviewBack != nil {
			return m.returnToOverview()
		}
	case "s", "c", "[", "]":
		if m.inspect != nil {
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
	} else if m.inbox != nil && m.inspect == nil && m.agents == nil {
		earliest(m.inbox.due)
	}
	if m.overview != nil {
		earliest(m.overview.due)
		if o := m.overview.counts; o != nil {
			earliest(age(o.GeneratedAt, now).next)
		}
	} else if m.campaigns != nil {
		earliest(m.campaigns.due)
	} else if !m.help && m.issue == nil {
		_, seen := m.displayRead()
		earliest(age(seen, now).next)
		if m.inspect != nil && !m.follow && m.reads[board].err != nil {
			earliest(age(m.reads[board].lastGood, now).next)
		}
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
		m.width, m.height = msg.Width, msg.Height
		if m.issue != nil {
			m.issue.layout(m.width, m.height)
		}
	case tea.BackgroundColorMsg:
		setBackground(msg.IsDark())
	case tea.PasteMsg:
		if m.search != nil && m.inspect == nil {
			m.search.typeText(msg.Content)
		}
	case tea.KeyPressMsg:
		k := msg.String()
		if k == "space" {
			k = " " // v2 names the space bar; the board's keys and tests use the character
		}
		cmd = m.key(k, now)
		if k == "q" || k == "ctrl+c" || m.switchFactory {
			return m, cmd
		}
	case issueLinkNotice:
		if msg.reader == nil {
			m.notice(msg.text, now)
		} else if m.issue == msg.reader {
			m.issue.linkNotice = msg.text
		}
	case issueResult:
		m.receiveIssue(msg)
	case commentResult:
		m.receiveComments(msg)
	case signInStarted:
		cmd = m.receiveSignInStarted(msg, now)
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
	case inboxResult:
		m.receiveInbox(msg, now)
	case previewResult:
		m.receivePreview(msg)
	case agentResult:
		m.receiveAgents(msg)
	case agentDetached:
		if m.agents == msg.picker {
			m.agents.err = nil
			if msg.err != nil {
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
		m.receiveOverviewCampaigns(msg, now)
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
		if p := m.inbox; p != nil && m.supervisor == nil && m.inspect == nil && m.agents == nil && !p.due.IsZero() && !now.Before(p.due) {
			inbox = m.readInbox()
		}
		var agents tea.Cmd
		if t := m.agentRefreshDue(); !t.IsZero() && !now.Before(t) {
			agents = m.refreshAgents()
		}
		var supervisor tea.Cmd
		if p := m.supervisor; p != nil && !p.due.IsZero() && !now.Before(p.due) {
			supervisor = m.readSupervisor()
		}
		cmd = tea.Batch(a, b, campaigns, inbox, agents, supervisor)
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
	if m.inspect == nil {
		return &m.reads[board], m.reads[board].lastGood
	}
	return &m.reads[item], m.inspect.at
}

func (m *model) screen(now time.Time) screen {
	r, seen := m.displayRead()
	s := screen{Width: m.width, Height: m.height, Items: m.page.Items, Counts: m.page.Counts, Total: m.page.Total, Selected: m.selected.work.ID,
		Inspect: m.inspect != nil, Follow: m.follow, Frozen: m.frozen, Loading: r.cancel != nil, Help: m.help,
		Category: m.query.Category, Note: m.note, Events: m.events.Entries(), HasNext: m.page.NextCursor != "", HasPrev: len(m.pages) > 0}
	s.Now = now
	s.supervisor = m.supervisor
	s.Sort = m.query.Sort
	s.SortUnsupported = errors.Is(m.reads[board].err, factory.ErrSortUnsupported)
	if m.inspect == nil {
		s.inbox = m.inbox
	}
	s.Host = m.host
	s.Versions = m.versions
	s.FeedHidden = m.feedHidden
	s.CanRecall = m.lastPanel != nil
	s.picker = m.picker
	s.agents = m.agents
	s.issue = m.issue
	s.campaigns = m.campaigns
	s.overview = m.overview
	s.teams = m.teams
	s.campaignList = m.campaignList
	s.signIn, s.Account = m.signIn, m.account
	s.SignInNeeded = m.signer != nil && m.signIn == nil && m.signer.SignInNeeded()
	if m.inspect == nil {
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
	if m.inspect != nil {
		s.Selected, s.DetailScroll = m.inspect.id, m.inspect.scroll
		if m.inspect.work.ID != 0 {
			s.Detail, s.DetailAt = &m.inspect.work, m.inspect.at
		}
	} else if m.selected.work.ID != 0 {
		s.Detail, s.DetailAt = &m.selected.work, m.selected.at
	}
	if !m.follow && s.Note == "" && s.Selected != 0 && !m.reads[board].lastGood.IsZero() {
		if _, ok := m.index[s.Selected]; !ok {
			if s.Inspect {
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
	if s.Inspect && !m.follow && m.reads[board].err != nil {
		boardAge := age(m.reads[board].lastGood, now).String()
		s.Status = "Board disconnected · " + boardAge + " | Detail: " + s.Status
	}
	return s
}

// View is the board on the alternate screen. Tests read view.
func (m *model) View() tea.View {
	v := tea.NewView(m.view())
	v.AltScreen = true
	return v
}

func (m *model) view() string { return render(m.screen(time.Now())) }
