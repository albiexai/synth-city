package tui

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"time"

	tea "charm.land/bubbletea/v2"
	"github.com/charmbracelet/x/ansi"

	"synth.local/client/internal/factory"
	"synth.local/client/internal/githubissue"
	"synth.local/client/internal/termtext"
)

// A diffLine is one line of a patch. kind is '+', '-', '@' (a hunk header) or ' ' (anything else).
// The text keeps its sign, so a diff reads correctly without colour.
type diffLine struct {
	kind byte
	text string
}

// parsePatch splits a patch into lines, once, when it arrives.
func parsePatch(patch string) []diffLine {
	if patch == "" {
		return nil
	}
	var out []diffLine
	for line := range strings.SplitSeq(termtext.Markdown(patch), "\n") {
		kind := byte(' ')
		if line != "" && strings.IndexByte("+-@", line[0]) >= 0 {
			kind = line[0]
		}
		out = append(out, diffLine{kind, line})
	}
	return out
}

// styleDiffLine draws one diff line in the tone of its kind. It is a variable so that a test
// can count how many lines a render touches.
var styleDiffLine = func(p ink, l diffLine, w int) string {
	text := clip(l.text, w)
	switch l.kind {
	case '+':
		return p.apply(ready, text)
	case '-':
		return p.apply(danger, text)
	case '@':
		return p.apply(review, text)
	}
	return text
}

// A prPane is what the PR pane shows for one item. Like the Issue pane's reader, it is made
// for one item and thrown away when the selection moves.
type prPane struct {
	work                              factory.Work
	cancel                            context.CancelFunc
	pending, refreshing, noPR, unread bool
	files                             githubissue.PullFiles
	patches                           [][]diffLine // parsed once, when the files arrive
	err                               error
	file, listOffset, offset          int
}

type pullResult struct {
	pane  *prPane
	files githubissue.PullFiles
	err   error
}

func (v *prPane) loading() bool { return v.cancel != nil || v.pending }

// ready says the pane has files to show.
func (v *prPane) ready() bool { return v.err == nil && len(v.files.Files) > 0 && !v.noPR && !v.unread }

// samePull says two samples of an item name the same pull request.
func samePull(a, b factory.Work) bool {
	return a.ID == b.ID && a.GitHubOwner == b.GitHubOwner && a.GitHubRepo == b.GitHubRepo && a.PR == b.PR
}

// split divides the h rows of the pane body: the file list, a line that says there are more files, and the diff.
func (v *prPane) split(h int) (list, more, diff int) {
	n := len(v.files.Files)
	list = min(max(3, min(n, h/3)), max(1, h-2))
	if v.files.More && h-list > 2 {
		more = 1
	}
	return list, more, max(0, h-list-more)
}

// textRows is how many diff lines fit in diff rows: one row goes to the marker when the diff is cut off.
func (v *prPane) textRows(diff int) int {
	if n := len(v.patches[v.file]); n > diff && diff >= 2 {
		return diff - 1
	}
	return diff
}

// listRows is how many files fit in list rows, with one row for the marker when the list is cut off.
func (v *prPane) listRows(list int) int {
	if len(v.files.Files) > list && list >= 2 {
		return list - 1
	}
	return list
}

// show keeps the selected file in the list and the diff offset in range.
func (v *prPane) clamp(h int) {
	list, _, diff := v.split(h)
	rows := v.listRows(list)
	v.file = min(max(v.file, 0), len(v.files.Files)-1)
	v.listOffset = min(max(v.listOffset, v.file-rows+1), v.file)
	v.listOffset = min(max(v.listOffset, 0), max(0, len(v.files.Files)-rows))
	limit := max(0, len(v.patches[v.file])-v.textRows(diff))
	v.offset = min(max(v.offset, 0), limit)
}

// receivePR keeps a result only when its pane is still the one on screen.
func (m *model) receivePR(msg pullResult) {
	v := msg.pane
	if v != m.ppane {
		return
	}
	if v.cancel != nil {
		v.cancel()
	}
	v.cancel, v.pending, v.refreshing = nil, false, false
	v.err, v.files, v.patches, v.file, v.listOffset, v.offset = msg.err, githubissue.PullFiles{}, nil, 0, 0, 0
	if msg.err == nil {
		v.files = msg.files
		for i := range v.files.Files {
			f := &v.files.Files[i]
			f.Path = strings.TrimSpace(termtext.Line(f.Path)) // the reader cleans these; the screen does not rely on it
			if !f.HasPatch || strings.TrimSpace(termtext.Markdown(f.Patch)) == "" {
				f.HasPatch, f.Patch = false, ""
			}
			v.patches = append(v.patches, parsePatch(f.Patch))
		}
		m.rememberPR(v.work.ID, cached[githubissue.PullFiles]{at: m.timeNow(), val: msg.files})
	} else if errors.Is(msg.err, githubissue.ErrRateLimited) {
		m.rememberPR(v.work.ID, cached[githubissue.PullFiles]{at: m.timeNow(), err: msg.err})
	}
}

func (m *model) rememberPR(id int64, c cached[githubissue.PullFiles]) {
	if m.cache.pulls == nil {
		m.cache.pulls = map[int64]cached[githubissue.PullFiles]{}
	}
	m.cache.pulls[id] = c
}

// fill puts a cached answer into the pane.
func (v *prPane) fill(files githubissue.PullFiles, err error) {
	v.err, v.files, v.patches = err, files, nil
	for _, f := range files.Files {
		v.patches = append(v.patches, parsePatch(f.Patch))
	}
}

// followPR makes the PR pane show the pull request of the selected item. It returns whether
// the pane is new and waits for the settle to read.
func (m *model) followPR() (changed, settle bool) {
	if !m.panes.open[panePR] || m.follow {
		m.dropPRPane()
		return false, false
	}
	work := m.shown()
	unread := m.pinned != nil && m.pinned.at.IsZero()
	if v := m.ppane; v != nil && v.unread == unread && samePull(v.work, work) {
		return false, false
	}
	m.dropPRPane()
	v := &prPane{work: work, pending: true}
	m.ppane = v
	switch {
	case unread:
		v.pending, v.unread = false, true
	case work.PR <= 0 || !githubissue.ValidRef(work.GitHubOwner, work.GitHubRepo, work.PR):
		v.pending, v.noPR = false, true
	default:
		if c, ok := m.cache.pulls[work.ID]; ok {
			switch age := m.timeNow().Sub(c.at); {
			case age < ghTTL:
				v.pending = false
				v.fill(c.val, c.err)
				return true, false
			case c.err == nil:
				v.fill(c.val, nil)
				v.refreshing = true
			}
		}
		return true, true
	}
	return true, false
}

func (m *model) fetchPR(v *prPane) tea.Cmd {
	ctx, cancel := context.WithCancel(m.ctx)
	v.cancel = cancel
	work, gh := v.work, m.gh()
	return func() tea.Msg {
		files, err := gh.PullFiles(ctx, work.GitHubOwner, work.GitHubRepo, work.PR)
		return pullResult{v, files, err}
	}
}

// dropPRPane stops the pane's read. A late result finds no pane and is dropped.
func (m *model) dropPRPane() {
	if v := m.ppane; v != nil && v.cancel != nil {
		v.cancel()
	}
	m.ppane = nil
}

// togglePR shows or hides the PR pane. Showing it does not move focus.
func (m *model) togglePR() tea.Cmd {
	if m.panes.open[panePR] {
		m.closePane(panePR)
		return nil
	}
	m.panes.show(panePR)
	return m.followIssue()
}

// prPaneKey handles a key for the focused PR pane. It reports whether the pane used the key.
func (m *model) prPaneKey(key string, now time.Time) (tea.Cmd, bool) {
	v := m.ppane
	if v == nil || v.noPR || v.unread {
		return nil, false
	}
	if key == "o" {
		return openURL(pullURL(v.work)+"/files", nil), true
	}
	if key == "r" {
		if v.cancel != nil {
			return nil, true
		}
		delete(m.cache.pulls, v.work.ID)
		v.pending, v.refreshing, v.err = true, false, nil
		return m.fetchPR(v), true
	}
	if !v.ready() {
		return nil, false
	}
	_, h := m.paneInner(panePR, now)
	v.clamp(h)
	_, _, diff := v.split(h)
	page := max(1, diff-2)
	switch key {
	case ".":
		v.file, v.offset = v.file+1, 0
	case ",":
		v.file, v.offset = v.file-1, 0
	case "up", "k":
		v.offset--
	case "down", "j":
		v.offset++
	case "pgup":
		v.offset -= page
	case "pgdown", " ":
		v.offset += page
	case "home", "g":
		v.offset = 0
	case "end", "G":
		v.offset = len(v.patches[v.file])
	default:
		return nil, false
	}
	v.clamp(h)
	return nil, true
}

// shortenLeft shortens a path from the left, at a slash when it can: …/services/pane_hub.py.
func shortenLeft(path string, w int) string {
	if ansi.StringWidth(path) <= w {
		return path
	}
	parts := strings.Split(path, "/")
	for i := 1; i < len(parts); i++ {
		if s := "…/" + strings.Join(parts[i:], "/"); ansi.StringWidth(s) <= w {
			return s
		}
	}
	return "…" + ansi.TruncateLeft(path, ansi.StringWidth(path)-max(0, w-1), "")
}

// prPaneBody is the PR pane's text: a file list, a line for more files, and the diff of the selected file.
func prPaneBody(s screen, p ink, w, h int) []string {
	v := s.PRPane
	switch {
	case v == nil:
		return nil
	case v.noPR:
		msg := "No pull request yet"
		if v.work.PR > 0 {
			msg = "No GitHub address for this pull request"
		}
		return []string{p.apply(quiet, msg)}
	case v.unread:
		return []string{p.apply(quiet, "The item's details are not read yet")}
	case v.err != nil:
		if errors.Is(v.err, githubissue.ErrTooLarge) {
			return []string{p.apply(quiet, "Too large to show here · o open on GitHub")}
		}
		return append(field(p, "", v.err.Error(), stateStyle(meaningFailed), w), p.apply(quiet, "r retry"))
	case len(v.files.Files) == 0:
		if v.loading() {
			return []string{p.apply(quiet, "Reading pull request files from GitHub…")}
		}
		return []string{p.apply(quiet, "No files in this pull request")}
	}
	v.clamp(h)
	list, more, diff := v.split(h)
	rows := v.listRows(list)
	var out []string
	for i := v.listOffset; i < min(len(v.files.Files), v.listOffset+rows); i++ {
		f := v.files.Files[i]
		stats := fmt.Sprintf("+%d −%d", f.Additions, f.Deletions)
		name := shortenLeft(f.Path, max(1, w-2-len(stats)-1))
		line := pad(name, max(1, w-2-len(stats)-1)) + " " + stats
		mark := "  "
		if i == v.file {
			mark = "> "
		}
		out = append(out, p.apply(link, clip(mark, 2))+clip(line, max(0, w-2)))
	}
	if len(v.files.Files) > list && list >= 2 {
		out = append(out, p.apply(quiet, clip(moreMarker(v.listOffset, len(v.files.Files)-rows), w)))
	}
	if more > 0 {
		out = append(out, p.apply(quiet, clip(fmt.Sprintf("Showing %d of %d files · o open on GitHub", len(v.files.Files), v.files.Total), w)))
	}
	lines := v.patches[v.file]
	if !v.files.Files[v.file].HasPatch {
		return append(out, p.apply(quiet, clip("No diff for this file · o open on GitHub", w)))
	}
	text := v.textRows(diff)
	for _, l := range lines[v.offset:min(len(lines), v.offset+text)] {
		out = append(out, styleDiffLine(p, l, w))
	}
	if len(lines) > text && text < diff {
		out = append(out, p.apply(quiet, clip(moreMarker(v.offset, len(lines)-text), w)))
	}
	return out
}

// prTitle is the PR pane's title.
func prTitle(v *prPane) string {
	if v == nil || v.noPR || v.unread {
		return "PR"
	}
	n := workID(v.work.PR)
	switch {
	case v.loading() && !v.refreshing && len(v.files.Files) == 0:
		return "Reading PR " + n + "…"
	case v.ready():
		var adds, dels int
		for _, f := range v.files.Files {
			adds, dels = adds+f.Additions, dels+f.Deletions
		}
		title := fmt.Sprintf("PR %s · +%d −%d · %d files", n, adds, dels, v.files.Total)
		if v.refreshing {
			title += " · refreshing"
		}
		return title
	}
	return "PR " + n
}
