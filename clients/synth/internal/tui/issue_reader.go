package tui

import (
	"context"
	"fmt"
	"strings"

	tea "charm.land/bubbletea/v2"
	"github.com/charmbracelet/x/ansi"

	"synth.local/client/internal/factory"
	"synth.local/client/internal/githubissue"
)

// A reader stays pinned to its original issue while the workboard keeps polling.
type issueReader struct {
	work         factory.Work
	cancel       context.CancelFunc
	doc          githubissue.Issue
	err          error
	description  readerPane
	comments     *commentRead
	showComments bool
	linkNotice   string
	// For the Issue pane. pending: the read has not arrived. refreshing: the text on
	// screen came from the cache and a new read is on its way. noRef: no GitHub issue.
	// unread: the item is pinned and its facts have not been read, so nothing is known about its issue.
	pending, refreshing, noRef, unread bool
}

func (v *issueReader) loading() bool { return v.cancel != nil || v.pending }

// rows is how many lines of text fit in h rows. In comments mode one row is the heading.
func (v *issueReader) rows(h int) int {
	if v.showComments {
		return max(1, h-1)
	}
	return h
}

// window lays the text out for a pane body of w by h cells and says how many text rows
// it has. When the text does not fit, the last row is left for the marker.
func (v *issueReader) window(w, h int) int {
	rows, p := v.rows(h), v.pane()
	offset := p.offset
	v.layout(w, rows+2) // the layout reserves two rows that the pane does not have
	if len(p.lines) > rows && rows >= 2 {
		rows--
		p.offset = offset // the first layout clamped it for one row more than there is
		v.layout(w, rows+2)
	}
	return rows
}

type readerPane struct {
	width, offset int
	lines         []issueLine
}

type issueResult struct {
	reader *issueReader
	doc    githubissue.Issue
	err    error
}

// Each request owns a pane. Its identity distinguishes a late page response
// from a newer request, even if both requested the same page number.
type commentRead struct {
	page   int
	cancel context.CancelFunc
	data   githubissue.CommentPage
	err    error
	pane   readerPane
}

type commentResult struct {
	read *commentRead
	data githubissue.CommentPage
	err  error
}

func (m *model) readIssue(work factory.Work) tea.Cmd {
	m.closeIssue()
	ctx, cancel := context.WithCancel(m.ctx)
	v := &issueReader{work: work, cancel: cancel}
	m.issue = v
	v.layout(m.width, m.height)
	gh := m.gh()
	return func() tea.Msg {
		doc, err := gh.Issue(ctx, work.GitHubOwner, work.GitHubRepo, work.IssueNumber)
		return issueResult{v, doc, err}
	}
}

func (m *model) closeIssue() {
	if v := m.issue; v != nil {
		if v.cancel != nil {
			v.cancel()
		}
		if v.comments != nil && v.comments.cancel != nil {
			v.comments.cancel()
		}
	}
	m.issue = nil
}

func (m *model) receiveIssue(msg issueResult) {
	if msg.reader == m.ipane && m.ipane != nil {
		m.receivePaneIssue(msg)
		return
	}
	if msg.reader != m.issue {
		return
	}
	v := m.issue
	v.cancel()
	v.cancel, v.doc, v.err, v.description.width = nil, msg.doc, msg.err, 0
	if !v.showComments {
		v.layout(m.width, m.height)
	}
}

func (m *model) readComments(v *issueReader, page, width, height int) tea.Cmd {
	if v.comments != nil && v.comments.cancel != nil {
		v.comments.cancel()
	}
	ctx, cancel := context.WithCancel(m.ctx)
	r := &commentRead{page: page, cancel: cancel}
	v.comments = r
	v.layout(width, height)
	work, gh := v.work, m.gh()
	return func() tea.Msg {
		data, err := gh.Comments(ctx, work.GitHubOwner, work.GitHubRepo, work.IssueNumber, page)
		return commentResult{r, data, err}
	}
}

func (m *model) receiveComments(msg commentResult) {
	for _, v := range []*issueReader{m.issue, m.ipane} {
		if v == nil || v.comments != msg.read {
			continue
		}
		r := msg.read
		r.cancel()
		r.cancel, r.data, r.err, r.pane.width = nil, msg.data, msg.err, 0
		if v == m.issue && v.showComments {
			v.layout(m.width, m.height) // the Issue pane lays itself out each time it is drawn
		}
		return
	}
}

func (v *issueReader) pane() *readerPane {
	if v.showComments {
		return &v.comments.pane
	}
	return &v.description
}

func (m *model) issueKey(key string) tea.Cmd {
	if key == "esc" || key == "i" {
		m.closeIssue()
		return nil
	}
	return m.readerKey(m.issue, key, m.width, m.height, max(1, m.height-2))
}

// readerKey handles the reading keys for the full-screen reader and the Issue pane.
// The text fits in height-2 rows. page is how far PgUp and PgDn go.
func (m *model) readerKey(v *issueReader, key string, width, height, page int) tea.Cmd {
	pane := v.pane()
	pane.clamp(height) // the text may have got shorter since it was last drawn
	switch key {
	case "c":
		v.showComments = !v.showComments
		if v.showComments && v.comments == nil {
			return m.readComments(v, 1, width, height)
		}
		v.layout(width, height)
		return nil
	case "[":
		if v.showComments && v.comments.page > 1 {
			return m.readComments(v, v.comments.page-1, width, height)
		}
	case "]":
		if v.showComments && v.comments.data.HasNext {
			return m.readComments(v, v.comments.page+1, width, height)
		}
	case "r":
		if v.showComments {
			if v.comments.cancel == nil {
				return m.readComments(v, v.comments.page, width, height)
			}
			return nil
		}
		if v == m.ipane { // a reload skips the cache and the settle
			delete(m.cache.issues, v.work.ID)
			if v.cancel == nil {
				v.pending, v.refreshing, v.description.width = true, false, 0
				return m.fetchIssue(v)
			}
			return nil
		}
		if v.cancel == nil {
			return m.readIssue(v.work)
		}
		return nil
	case "up", "k":
		pane.offset--
	case "down", "j":
		pane.offset++
	case "pgdown", " ":
		pane.offset += page
	case "pgup":
		pane.offset -= page
	case "home", "g":
		pane.offset = 0
	case "end", "G":
		pane.offset = len(pane.lines)
	}
	pane.clamp(height)
	return nil
}

func (p *readerPane) clamp(height int) {
	p.offset = min(max(0, p.offset), max(0, len(p.lines)-max(1, height-2)))
}

type issueTone uint8

const (
	prose issueTone = iota
	titleTone
	headingTone
	mutedTone
	errorTone
)

type issueLine struct {
	text string
	tone issueTone
}

func issueMargin(width int) int {
	if width >= 44 {
		return 2
	}
	return 0
}

// Wrap only on load or width change. Freshness ticks and scrolling paint the
// visible rows without walking the entire issue again.
func (v *issueReader) layout(width, height int) {
	w := min(88, max(1, width-2*issueMargin(width)))
	p := v.pane()
	if w != p.width {
		p.width, p.lines = w, p.lines[:0]
		if v.showComments {
			v.comments.layout()
		} else {
			title := v.doc.Title
			if title == "" {
				title = v.work.Title
			}
			p.add(title, titleTone)
			if v.doc.State != "" {
				p.add(v.doc.State, headingTone)
			}
			p.add("", prose)
			switch {
			case v.loading() && !v.refreshing:
				p.add("Reading issue from GitHub…", mutedTone)
			case v.err != nil:
				p.add(plain(v.err.Error()), errorTone)
			case strings.TrimSpace(v.doc.Body) == "":
				p.add("No issue description.", mutedTone)
			default:
				p.markdown(v.doc.Body)
			}
		}
	}
	p.clamp(height)
}

func (r *commentRead) layout() {
	p := &r.pane
	switch {
	case r.cancel != nil:
		p.add("Reading comments from GitHub…", mutedTone)
	case r.err != nil:
		p.add(plain(r.err.Error()), errorTone)
		p.add("Press r to retry this page.", mutedTone)
	case len(r.data.Comments) == 0:
		p.add("No comments on this page.", mutedTone)
	default:
		for i, c := range r.data.Comments {
			if i != 0 {
				p.add("", prose)
			}
			p.add(c.Author+" · "+c.CreatedAt.UTC().Format("2006-01-02 15:04 UTC"), headingTone)
			if strings.TrimSpace(c.Body) == "" {
				p.add("No comment text.", mutedTone)
			} else {
				p.markdown(c.Body)
			}
		}
	}
}

func (p *readerPane) add(text string, tone issueTone) {
	for line := range strings.SplitSeq(ansi.Wrap(text, p.width, ""), "\n") {
		p.lines = append(p.lines, issueLine{line, tone})
	}
}

func (p *readerPane) markdown(text string) {
	body, err := renderMarkdown(text, p.width, !noColor(), darkBackground)
	if err != nil {
		p.add("Could not format Markdown.", errorTone)
		p.add(text, prose) // Source text is sanitized by githubissue.
		return
	}
	for line := range strings.SplitSeq(body, "\n") {
		// Preserve long code lines and URLs instead of clipping the tail.
		if ansi.StringWidth(line) > p.width {
			line = ansi.Hardwrap(line, p.width, true)
		}
		for part := range strings.SplitSeq(line, "\n") {
			p.lines = append(p.lines, issueLine{part, prose})
		}
	}
}

// toneRow clips a line to w cells and gives it the style of its tone.
func toneRow(p ink, l issueLine, w int) string {
	text := clip(l.text, w)
	switch l.tone {
	case titleTone:
		return p.apply(itemStyle, text) // the issue's title, an item name
	case headingTone:
		return p.apply(accent, text)
	case mutedTone:
		return p.apply(quiet, text)
	case errorTone:
		return p.apply(stateStyle(meaningFailed), text) // a failed read is red, as everywhere else
	}
	return text
}

func renderIssue(s screen, p ink) string {
	v, w, h := s.issue, s.Width, s.Height
	pane := v.pane()
	count := ""
	if v.cancel == nil && v.err == nil {
		count = fmt.Sprintf(" (%d)", v.doc.CommentCount)
	}
	label, hint := "Description", "c comments"+count
	if v.showComments {
		r := v.comments
		label, hint = fmt.Sprintf("Comments%s · page %d", count, r.page), "c description"
		if r.page > 1 {
			hint += "  [ prev"
		}
		if r.data.HasNext {
			hint += "  ] next"
		}
	}
	ref := label + " · " + v.work.GitHubRef()
	if ansi.StringWidth(ref) > w {
		ref = workID(v.work.IssueNumber) + " · " + label
	}
	rows := make([]string, 0, h)
	rows = append(rows, panelHeading(p, link.Bold(true), ref, w))
	if h == 1 {
		return rows[0]
	}
	margin := strings.Repeat(" ", issueMargin(w))
	for _, l := range pane.lines[pane.offset:min(len(pane.lines), pane.offset+h-2)] {
		rows = append(rows, margin+toneRow(p, l, w-len(margin)))
	}
	for len(rows) < h-1 {
		rows = append(rows, "")
	}
	hint += "  y copy URL  o browser  Esc back  r reload  ↑/↓ scroll  PgUp/PgDn"
	if h > 2 && len(pane.lines) > h-2 {
		hint += fmt.Sprintf("  %d–%d/%d", pane.offset+1, min(pane.offset+h-2, len(pane.lines)), len(pane.lines))
	}
	if v.linkNotice != "" {
		rows = append(rows, p.apply(heading, clip(v.linkNotice, w)))
		return strings.Join(rows, "\n")
	}
	rows = append(rows, commandBar(p, hint, w))
	return strings.Join(rows, "\n")
}
