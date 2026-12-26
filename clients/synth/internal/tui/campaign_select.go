package tui

import (
	"slices"
	"strings"

	"github.com/charmbracelet/x/ansi"
)

// The lists of the campaign page that have a selection, in Tab order.
const (
	listNeeds = iota
	listUnder
	listNext
	listChain
	listCount
)

// issueRow is a row that names an issue. Only these rows can be selected.
type issueRow struct {
	item  int // the place among all rows of the list
	issue int64
	repo  string // an issue number is unique only in one repository; "" when not named
	key   string // tells two rows of one issue apart
}

// mark remembers the selected row of one list.
type mark struct {
	issue     int64
	repo, key string
	at        int // the place among the issue rows
}

type campaignSelection struct {
	of     [2]int64 // the team and the campaign that the marks belong to
	list   int      // the list with the focus, once pinned
	pinned bool
	used   bool // a selection key was pressed
	marks  [listCount]mark
}

func (p *campaignPanel) issueRows(list int) (rows []issueRow) {
	if !p.paged() {
		return nil
	}
	add := func(item int, issue int64, repo, key string) {
		if issue > 0 {
			rows = append(rows, issueRow{item, issue, repo, key})
		}
	}
	switch list {
	case listNeeds:
		for i, r := range p.needs {
			add(i, r.IssueNumber, scopeOf(r.Key), r.Key)
		}
	case listUnder:
		if p.current().ID != 0 {
			for i, w := range p.work {
				add(i, w.IssueNumber, w.GitHubOwner+"/"+w.GitHubRepo, "")
			}
		}
	case listNext:
		for i, q := range p.current().Next {
			add(i, q.Number, q.Repository, "")
		}
	case listChain:
		// A chain that has the focus never gives it to another repository's chain.
		marked := ""
		if p.sel.pinned && p.sel.list == listChain {
			marked = p.sel.marks[listChain].repo
		}
		if chain, _ := p.shownChain(); chain != nil && longChain(*chain) && (marked == "" || marked == chain.Repository) {
			for i, c := range chain.Issues {
				add(i, c.Number, chain.Repository, "")
			}
		}
	}
	return rows
}

// scopeOf is the scope in the key of a Needs you row. It names the repository.
func scopeOf(key string) string {
	if parts := strings.SplitN(key, "/", 3); len(parts) == 3 {
		return parts[1]
	}
	return ""
}

// find is the place of the marked row: the same row, then the same issue of the
// same repository, then the row at the same place. The marked place wins among
// equal rows. Without a repository, a number that two rows have names neither.
func (m mark) find(rows []issueRow) int {
	issue := func(r issueRow) bool { return r.issue == m.issue && r.repo == m.repo }
	row := func(r issueRow) bool { return issue(r) && r.key == m.key }
	for _, same := range []func(issueRow) bool{row, issue} {
		if m.at < len(rows) && same(rows[m.at]) {
			return m.at
		}
		if i := slices.IndexFunc(rows, same); i >= 0 && (m.repo != "" || !slices.ContainsFunc(rows[i+1:], same)) {
			return i
		}
	}
	return max(0, min(m.at, len(rows)-1))
}

// markAt is the place of the marked row. The chain of another repository starts
// at its first row.
func (p *campaignPanel) markAt(list int, rows []issueRow) int {
	if list == listChain && p.sel.marks[list].repo != rows[0].repo {
		return 0
	}
	return p.sel.marks[list].find(rows)
}

// focused is the list with the focus: the pinned one while it has issue rows,
// else the first that has them. It is -1 when no list has one.
func (p *campaignPanel) focused() int {
	if p.sel.pinned && len(p.issueRows(p.sel.list)) > 0 {
		return p.sel.list
	}
	for list := range listCount {
		if len(p.issueRows(list)) > 0 {
			return list
		}
	}
	return -1
}

// selectedItem is the row of the list to mark, or -1.
func (p *campaignPanel) selectedItem(list int) int {
	if p.focused() != list {
		return -1
	}
	rows := p.issueRows(list)
	return rows[p.markAt(list, rows)].item
}

func (p *campaignPanel) setMark(list int, rows []issueRow, at int) {
	p.sel.marks[list] = mark{issue: rows[at].issue, repo: rows[at].repo, key: rows[at].key, at: at}
}

// ownSelection starts a new selection when the page shows another campaign.
func (p *campaignPanel) ownSelection() {
	if !p.paged() {
		return
	}
	row := p.current()
	if of := [2]int64{row.Team.ID, row.ID}; p.sel.of != of {
		p.sel = campaignSelection{of: of}
	}
}

// settle remembers what a new reading selects, so that the next reading keeps
// it. A list that is gone keeps its mark, and gets the focus back with its rows.
func (p *campaignPanel) settle() {
	p.ownSelection()
	if list := p.focused(); list >= 0 && !p.sel.pinned {
		p.sel.list, p.sel.pinned = list, true
	}
	for list := range listCount {
		if rows := p.issueRows(list); len(rows) > 0 {
			p.setMark(list, rows, p.markAt(list, rows))
		}
	}
}

// selectKey moves the focus between the lists, or the selection in the focused list.
func (p *campaignPanel) selectKey(key string) {
	p.ownSelection()
	list := p.focused()
	if list < 0 {
		return
	}
	// The key starts from the list that shows the focus.
	p.sel.list, p.sel.pinned = list, true
	step := 1
	if key == "shift+tab" || key == "up" || key == "k" {
		step = -1
	}
	if key == "tab" || key == "shift+tab" {
		for {
			list = (list + step + listCount) % listCount
			// The chain is that of the list that the focus leaves.
			if rows := p.issueRows(list); len(rows) > 0 {
				p.setMark(list, rows, p.markAt(list, rows))
				break
			}
		}
	} else {
		rows := p.issueRows(list)
		p.setMark(list, rows, max(0, min(len(rows)-1, p.markAt(list, rows)+step)))
	}
	p.sel.list, p.sel.pinned, p.sel.used = list, true, true
}

// markedRow is the selected row: the board's reverse style, and ">" without colour.
func markedRow(p ink, item []string, width int) []string {
	out := make([]string, len(item))
	for i, line := range item {
		line = ansi.Strip(line)
		if i == 0 {
			line = ">" + strings.TrimPrefix(line, " ")
		}
		out[i] = p.selection(line, width)
	}
	return out
}
