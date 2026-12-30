package tui

import (
	"context"
	"slices"
	"strconv"
	"strings"
	"time"

	tea "charm.land/bubbletea/v2"

	"synth.local/client/internal/factory"
	"synth.local/client/internal/githubissue"
)

// The keys that open a row of the campaign page are the board's own: Enter, i,
// D, L and o. What a row does not say is read when a key asks for it.

const (
	noWorkItem   = "No work item for this issue"
	noRepository = "The repository of this issue is not known"
)

// campaignOpen is the read that a key asked for. The next key drops it.
type campaignOpen struct{ cancel context.CancelFunc }

type campaignFound struct {
	open *campaignOpen
	key  string
	work factory.Work
	note string // why there is nothing to open
}

type repositoryReader interface {
	SupervisorRepositories(context.Context, int64) ([]factory.SupervisorRepository, error)
}

// dropOpen ends the read of an earlier key, and takes its notice away.
func (p *campaignPanel) dropOpen() {
	if p.open != nil {
		p.open.cancel()
	}
	p.open, p.note = nil, ""
}

// openRow acts on the selected row.
func (m *model) openRow(key string, now time.Time) tea.Cmd {
	p := m.campaigns
	list := p.focused()
	if list < 0 {
		return nil
	}
	panes := key != "i" && key != "o" // the key shows the item in the panes of the board
	if panes && m.follow {
		p.note = "Not available in follow mode"
		return nil
	}
	rows := p.issueRows(list)
	row := rows[p.markAt(list, rows)]
	at := row.item
	client, team := m.client, p.current().Team.ID
	switch list {
	case listUnder:
		return m.openWork(key, p.work[at], p.workRead, now)
	case listNext, listChain:
		q := factory.QueuedIssue{Repository: row.repo, Number: row.issue}
		owner, repo, _ := strings.Cut(q.Repository, "/")
		switch {
		case !githubissue.ValidRef(owner, repo, q.Number):
			p.note = noRepository
		case !panes:
			return m.openWork(key, factory.Work{GitHubOwner: owner, GitHubRepo: repo, IssueNumber: q.Number}, time.Time{}, now)
		default:
			return m.findRow(key, func(ctx context.Context) (factory.Work, string) { return queuedWork(ctx, client, team, q) })
		}
		return nil
	}
	r := p.needs[at]
	switch {
	case r.WorkID > 0:
		return m.findRow(key, func(ctx context.Context) (factory.Work, string) { return neededWork(ctx, client, team, r) })
	case panes:
		p.note = noWorkItem
		return nil
	}
	return m.findRow(key, func(ctx context.Context) (factory.Work, string) { return neededIssue(ctx, client, team, r) })
}

// queuedWork finds the work item of a Next or chain row, which names none. Only
// one item of this team and repository can be it.
func queuedWork(ctx context.Context, client reader, team int64, q factory.QueuedIssue) (factory.Work, string) {
	matches, err := client.SearchIssue(ctx, factory.Query{Team: team}, q.Number)
	if err != nil {
		return factory.Work{}, "Read failed: " + plain(err.Error())
	}
	matches = slices.DeleteFunc(matches, func(w factory.Work) bool {
		return w.TeamID != team || w.IssueNumber != q.Number || !strings.EqualFold(w.GitHubOwner+"/"+w.GitHubRepo, q.Repository)
	})
	switch len(matches) {
	case 0:
		return factory.Work{}, noWorkItem
	case 1:
		return matches[0], ""
	}
	return factory.Work{}, "Several work items match · use / on the board"
}

// neededWork reads the work item that a Needs you row names.
func neededWork(ctx context.Context, client reader, team int64, r factory.InboxRow) (factory.Work, string) {
	d, err := client.Show(ctx, r.WorkID)
	switch {
	case err != nil:
		return factory.Work{}, "Read failed: " + plain(err.Error())
	case d.Work.TeamID != team || d.Work.IssueNumber != r.IssueNumber:
		return factory.Work{}, "The work item does not match this row"
	}
	return d.Work, ""
}

// neededIssue names the issue of a Needs you row that has no work item. The
// scope of the row says which repository of the team it is.
func neededIssue(ctx context.Context, client reader, team int64, r factory.InboxRow) (factory.Work, string) {
	do, ok := client.(repositoryReader)
	if !ok {
		return factory.Work{}, noRepository
	}
	repos, err := do.SupervisorRepositories(ctx, team)
	if err != nil {
		return factory.Work{}, "Read failed: " + plain(err.Error())
	}
	scope, _ := strconv.ParseInt(scopeOf(r.Key), 10, 64)
	for _, repository := range repos {
		if owner, name, _ := strings.Cut(repository.Name, "/"); repository.ID == scope {
			return factory.Work{GitHubOwner: owner, GitHubRepo: name, IssueNumber: r.IssueNumber}, ""
		}
	}
	return factory.Work{}, noRepository
}

func (m *model) findRow(key string, read func(context.Context) (factory.Work, string)) tea.Cmd {
	ctx, cancel := context.WithCancel(m.ctx)
	open := &campaignOpen{cancel}
	m.campaigns.open, m.campaigns.note = open, "Opening…"
	return func() tea.Msg {
		work, note := read(ctx)
		return campaignFound{open, key, work, note}
	}
}

func (m *model) receiveFound(msg campaignFound, now time.Time) tea.Cmd {
	p := m.campaigns
	if p == nil || p.open != msg.open {
		return nil
	}
	p.dropOpen()
	if msg.note != "" {
		p.note = msg.note
		return nil
	}
	return m.openWork(msg.key, msg.work, now, now)
}

// openWork opens the target of the key, or says that the item has none.
func (m *model) openWork(key string, work factory.Work, at, now time.Time) tea.Cmd {
	p := m.campaigns
	issue := key == "i" || key == "o"
	switch {
	case issue && !githubissue.ValidRef(work.GitHubOwner, work.GitHubRepo, work.IssueNumber):
		p.note = noRepository
	case key == "o":
		return issueLink(key, work, nil)
	case key == "i":
		return m.readIssue(work) // the full-screen reader: Esc is back on the page
	case key == "D" && work.PR <= 0:
		p.note = "No pull request for this item"
	case key == "L" && (work.TeamID <= 0 || work.OwnerSlotID <= 0):
		p.note = "No agent for this item"
	default:
		pane := map[string]paneKind{"enter": paneDetails, "D": panePR, "L": paneAgent}[key]
		return m.jumpFromCampaigns(sample{work, at}, pane, now)
	}
	return nil
}

// jumpFromCampaigns shows the item on the board. The return point keeps the page
// and the panes of the board, and Esc brings both back.
func (m *model) jumpFromCampaigns(s sample, pane paneKind, now time.Time) tea.Cmd {
	p := m.campaigns
	p.stop()
	m.returns = append(m.returns, returnPoint{sel: m.selected, overlay: true, panes: m.panes, page: p})
	m.campaigns = nil
	m.panes.full = false // else the first Esc only leaves the full screen
	cmd := m.showWork(s, now)
	m.panes.show(pane)
	m.panes.focus = int(pane)
	return joinCmds(cmd, m.followIssue())
}

// campaignReturn is the return point that keeps the campaign page, or -1.
func (m *model) campaignReturn() int {
	return slices.IndexFunc(m.returns, func(rp returnPoint) bool { return rp.page != nil })
}

// backToCampaigns puts the board back as it was, and shows the page again.
func (m *model) backToCampaigns(rp returnPoint, now time.Time) tea.Cmd {
	m.panes, m.selected, m.paneScroll, m.pinned = rp.panes, rp.sel, [paneKinds]int{}, nil
	m.reads[item].reset()
	m.campaigns = rp.page
	rp.page.due = time.Time{}
	if !m.frozen {
		rp.page.due = now // the reading is as old as the visit to the board
	}
	return m.syncPin(now, true)
}
