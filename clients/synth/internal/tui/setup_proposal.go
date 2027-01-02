package tui

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"strings"
	"sync/atomic"
	"time"

	tea "charm.land/bubbletea/v2"
	"github.com/charmbracelet/x/ansi"
	"github.com/charmbracelet/x/term"
	"synth.local/client/internal/factory"
)

type setupProposals interface {
	SetupProposals(context.Context) ([]factory.SetupProposal, error)
	PreviewSetupProposal(context.Context, factory.SetupProposal) (factory.SetupProposalPreview, error)
	ApproveSetupProposal(context.Context, string, string) (string, error)
	DeclineSetupProposal(context.Context, string) error
	AcceptedSetup(context.Context, string) (string, error)
	SetupProgress(context.Context, string) (factory.SetupProgress, error)
}

type proposalDecision uint8

const (
	proposalNotAttempted proposalDecision = iota
	proposalAttempted
	proposalDeclined
)

type proposalAttempt struct {
	decision proposalDecision
	hash     string
}

type proposalView struct {
	row                    factory.SetupProposal
	preview                factory.SetupProposalPreview
	busy, message, setupID string
	progress               factory.SetupProgress
	due                    time.Time
	declined               bool
	page                   int
	frame                  *proposalFrame
}

type proposalResult struct {
	panel    *supervisorPanel
	view     *proposalView
	kind     string
	preview  factory.SetupProposalPreview
	id       string
	progress factory.SetupProgress
	err      error
}

func (m *model) openProposal() tea.Cmd {
	a := m.supervisor
	if _, ok := m.client.(setupProposals); !ok || a.offer == nil || a.busy {
		return nil
	}
	a.proposal = &proposalView{row: *a.offer}
	attempt := m.proposalAttempts[a.offer.ID]
	switch attempt.decision {
	case proposalDeclined:
		a.proposal.declined = true
		return nil
	case proposalAttempted:
		a.proposal.preview.Hash = attempt.hash
		return m.proposalCall("recover")
	}
	return m.proposalCall("preview")
}

func (m *model) proposalCall(kind string) tea.Cmd {
	a, p := m.supervisor, m.supervisor.proposal
	client, ok := m.client.(setupProposals)
	if !ok || p.busy != "" {
		return nil
	}
	p.busy, p.frame, p.due = kind, nil, time.Time{}
	if kind == "approve" || kind == "decline" {
		if m.proposalAttempts == nil {
			m.proposalAttempts = map[string]proposalAttempt{}
		}
		attempt := proposalAttempt{decision: proposalAttempted}
		if kind == "approve" {
			attempt.hash = p.preview.Hash
		}
		m.proposalAttempts[p.row.ID] = attempt
	}
	row, hash, setupID, ctx := p.row, p.preview.Hash, p.setupID, m.ctx
	return func() tea.Msg {
		msg := proposalResult{panel: a, view: p, kind: kind}
		switch kind {
		case "preview":
			msg.preview, msg.err = client.PreviewSetupProposal(ctx, row)
		case "approve":
			msg.id, msg.err = client.ApproveSetupProposal(ctx, row.ID, hash)
		case "recover":
			msg.id, msg.err = client.AcceptedSetup(ctx, row.ID)
		case "progress":
			msg.progress, msg.err = client.SetupProgress(ctx, setupID)
		case "decline":
			msg.err = client.DeclineSetupProposal(ctx, row.ID)
		}
		return msg
	}
}

func proposalFailure(err error) string {
	var he *factory.HTTPError
	if errors.As(err, &he) {
		if he.Status == 404 {
			return "Proposal expired or was replaced."
		}
		return "Proposal request refused · " + plain(he.Error())
	}
	if errors.Is(err, factory.ErrSignInNeeded) {
		return "Proposal request refused · Sign in again."
	}
	return "Proposal request could not be confirmed."
}

func definiteProposalRefusal(err error) bool {
	var he *factory.HTTPError
	return errors.Is(err, factory.ErrSignInNeeded) || errors.As(err, &he) && he.Status >= 400 && he.Status < 500 && he.Status != 408 && he.Status != 429 && he.Code != "setup_proposal_decided"
}

func (m *model) receiveProposal(msg proposalResult) tea.Cmd {
	a := m.supervisor
	if a == nil || a != msg.panel || msg.view == nil || a.proposal != msg.view || msg.view.busy != msg.kind {
		return nil
	}
	p := a.proposal
	p.busy, p.frame = "", nil
	if msg.kind != "progress" {
		p.page = 0
	}
	switch msg.kind {
	case "preview":
		p.preview = msg.preview
		if msg.err != nil {
			p.message = proposalFailure(msg.err)
		}
	case "approve", "decline", "recover":
		p.preview.Ready = false
		if msg.kind == "decline" && msg.err == nil {
			m.proposalAttempts[p.row.ID] = proposalAttempt{decision: proposalDeclined}
			p.declined = true
			return nil
		}
		if msg.err == nil && msg.id != "" {
			p.setupID = msg.id
			return m.proposalCall("progress")
		}
		if msg.kind != "recover" {
			if definiteProposalRefusal(msg.err) {
				delete(m.proposalAttempts, p.row.ID)
				p.message = proposalFailure(msg.err)
				return nil
			}
			return m.proposalCall("recover")
		}
		p.message = "Decision outcome unclear · r reads the accepted ID. Do not decide again."
	case "progress":
		expectedHash := p.preview.Hash
		if expectedHash == "" {
			expectedHash = p.progress.Hash // A recovered acceptance may have no open preview.
		}
		if msg.err != nil || msg.progress.Hash == "" || expectedHash != "" && expectedHash != msg.progress.Hash ||
			msg.progress.Steps < p.progress.Steps || p.progress.Status != "" && p.progress.Status != "running" && p.progress.Status != msg.progress.Status {
			p.message, p.page = "Cannot read setup progress · r to read again.", 0
			return nil
		}
		if p.progress.Status != msg.progress.Status || p.progress.Steps != msg.progress.Steps {
			p.page = 0
		}
		p.message, p.progress = "Setup accepted", msg.progress
		if attempt := m.proposalAttempts[p.row.ID]; attempt.decision == proposalAttempted && attempt.hash == "" {
			attempt.hash = p.progress.Hash
			m.proposalAttempts[p.row.ID] = attempt
		}
		if p.progress.Status == "running" {
			p.due = time.Now().Add(2 * time.Second)
		}
	}
	return nil
}

func proposalLines(text string, width int) []string {
	var lines []string
	for line := range strings.SplitSeq(text, "\n") {
		lines = append(lines, strings.Split(ansi.Hardwrap(factory.Plain(line), max(1, width), true), "\n")...)
	}
	return lines
}

func (p *proposalView) lines(width, size int) []string {
	text := "Proposal ID: " + p.row.ID
	switch {
	case p.setupID != "":
		text += "\nSetup ID: " + p.setupID + "\n" + p.message
		if p.progress.Text != "" {
			if p.message != "Setup accepted" {
				text += "\nLast confirmed progress:"
			}
			text += "\n" + p.progress.Text
		} else if p.busy == "progress" {
			text += "\nReading setup progress…"
		}
	case p.busy == "preview":
		text += "\nReading proposal plan…"
	case p.busy != "":
		text += "\nWorking · " + p.busy + "…"
	case p.declined:
		text += "\nProposal declined."
	case p.message != "":
		text += "\n" + p.message
	default:
		if p.preview.Hash != "" {
			text += "\nPlan hash: " + p.preview.Hash
		}
		lines := proposalLines(text+"\n"+p.preview.Summary, width)
		// Begin the complete plan on its own page, even when the summary is short.
		for len(lines)%size != 0 {
			lines = append(lines, "")
		}
		return append(lines, proposalLines("Full setup plan and checks:\n"+p.preview.Text, width)...)
	}
	return proposalLines(text, width)
}

func (p *proposalView) geometry(width, height int) ([]string, int, bool) {
	size := max(1, height-2)
	lines := p.lines(width, size)
	pages := max(1, (len(lines)+size-1)/size)
	safe := width >= 20 && height >= 4
	for _, line := range lines {
		safe = safe && ansi.StringWidth(line) <= width
	}
	return lines, pages, safe
}

// The renderer writes the unique title marker and page in the same output buffer.
// Acknowledge only a complete successful write at the current terminal size.
type proposalFrame struct {
	title         string
	width, height int
	shown         atomic.Bool
}

type proposalOutput struct {
	io.Writer
	next    uint64
	pending atomic.Pointer[proposalFrame]
}

func (o *proposalOutput) sameSize(w, h int) bool {
	if file, ok := o.Writer.(term.File); ok {
		width, height, err := term.GetSize(file.Fd())
		return err == nil && width == w && height == h
	}
	return true
}

func (o *proposalOutput) Write(b []byte) (int, error) {
	f := o.pending.Load()
	n, err := o.Writer.Write(b)
	if f != nil && err == nil && n == len(b) && bytes.Contains(b, []byte(ansi.SetWindowTitle(f.title))) && o.sameSize(f.width, f.height) {
		f.shown.Store(true)
	}
	return n, err
}

// Keep the terminal file interface for Bubble Tea's resize and tty handling.
type proposalTerminal struct {
	term.File
	output *proposalOutput
}

func (t proposalTerminal) Write(b []byte) (int, error) { return t.output.Write(b) }

func (m *model) proposalTitle() string {
	a, out := m.supervisor, m.proposalOutput
	if a == nil || a.proposal == nil || out == nil {
		return ""
	}
	p := a.proposal
	if a.form != nil || a.prompt != "" || m.quitAsk || m.signIn != nil || p.busy != "" {
		p.frame = nil
		return ""
	}
	if p.frame == nil {
		out.next++
		p.frame = &proposalFrame{title: fmt.Sprintf("Synth · setup proposal · %d", out.next), width: m.width, height: m.height}
		out.pending.Store(p.frame)
	}
	return p.frame.title
}

func (p *proposalView) canApprove(pages int) bool {
	return p.preview.Ready && len(p.preview.Hash) == 64 && p.preview.Summary != "" && p.preview.Text != "" && p.busy == "" && p.message == "" && p.setupID == "" && p.page == pages-1
}

func (m *model) proposalKey(key string) tea.Cmd {
	p := m.supervisor.proposal
	if key == "esc" && p.busy != "approve" && p.busy != "decline" && p.busy != "recover" {
		m.supervisor.proposal = nil
		return nil
	}
	if p.busy != "" {
		return nil
	}
	_, pages, safe := p.geometry(m.width, m.height)
	f := p.frame
	shown := safe && f != nil && f.shown.Load() && f.width == m.width && f.height == m.height && m.proposalOutput.sameSize(m.width, m.height)
	switch key {
	case "pgdown", "pgup":
		if shown && key == "pgdown" && p.page < pages-1 {
			p.page, p.frame = p.page+1, nil
		} else if shown && key == "pgup" && p.page > 0 {
			p.page, p.frame = p.page-1, nil
		}
	case "A":
		if shown && m.supervisor.cancel == nil && !m.supervisor.busy && m.proposalAttempts[p.row.ID].decision == proposalNotAttempted && p.canApprove(pages) {
			return m.proposalCall("approve")
		}
	case "D":
		if p.setupID == "" && p.message == "" && m.proposalAttempts[p.row.ID].decision == proposalNotAttempted {
			return m.proposalCall("decline")
		}
	case "r":
		if p.setupID != "" {
			return m.proposalCall("progress")
		}
		if m.proposalAttempts[p.row.ID].decision == proposalAttempted {
			return m.proposalCall("recover")
		}
	}
	return nil
}

func renderSetupProposal(s screen, p ink) string {
	v, w, h := s.supervisor.proposal, s.Width, s.Height
	rows, pages, safe := v.geometry(w, h)
	page := min(v.page, pages-1)
	lines := []string{panelTitle(p, "Setup proposal", fmt.Sprintf("Page %d/%d", page+1, pages), w)}
	if h <= 1 {
		return lines[0]
	}
	size := h - 2
	if safe {
		start := page * size
		lines = append(lines, rows[start:min(start+size, len(rows))]...)
	} else if size > 0 {
		lines = append(lines, clip("Terminal too small for a safe review.", w))
	}
	for len(lines) < h-1 {
		lines = append(lines, "")
	}
	hints := "PgDn next  PgUp back  D decline  Esc close"
	if v.busy == "approve" || v.busy == "decline" || v.busy == "recover" {
		hints = "Wait for the result"
	} else if v.busy != "" || v.declined {
		hints = "Esc back"
	} else if v.setupID != "" || v.message != "" {
		hints = "r read again  Esc back"
		if pages > 1 {
			hints = "PgDn next  PgUp back  " + hints
		}
	} else if safe && s.supervisor.cancel == nil && !s.supervisor.busy && v.canApprove(pages) {
		hints = "A approve  D decline  PgUp back  Esc close"
	}
	return strings.Join(append(lines, commandBar(p, hints, w)), "\n")
}
