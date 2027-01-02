package tui

import (
	"context"
	"errors"
	"fmt"
	"strings"

	tea "charm.land/bubbletea/v2"
	"github.com/charmbracelet/x/ansi"
	"synth.local/client/internal/factory"
)

type setupProposals interface {
	SetupProposals(context.Context) ([]factory.SetupProposal, error)
	PreviewSetupProposal(context.Context, factory.SetupProposal) (factory.SetupProposalPreview, error)
	ApproveSetupProposal(context.Context, string, string) (string, error)
	DeclineSetupProposal(context.Context, string) error
	AcceptedSetup(context.Context, string) (string, error)
	SetupProgress(context.Context, string) (string, error)
}

type proposalView struct {
	row                              factory.SetupProposal
	preview                          factory.SetupProposalPreview
	busy, message, setupID, progress string
	page, seen, width, height        int
}

type proposalResult struct {
	panel        *supervisorPanel
	view         *proposalView
	kind         string
	preview      factory.SetupProposalPreview
	id, progress string
	err          error
}

func (m *model) openProposal() tea.Cmd {
	a := m.supervisor
	if a.offer == nil || a.busy {
		return nil
	}
	if _, ok := m.client.(setupProposals); !ok {
		return nil
	}
	a.proposal = &proposalView{row: *a.offer}
	if m.proposalAttempts[a.offer.ID] {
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
	p.busy = kind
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
	p.busy = ""
	switch msg.kind {
	case "preview":
		p.preview, p.page, p.seen = msg.preview, 0, 0
		if msg.err != nil {
			p.message = proposalFailure(msg.err)
		}
	case "approve", "recover":
		p.preview.Ready = false
		if msg.err == nil && msg.id != "" {
			p.setupID = msg.id
			return m.proposalCall("progress")
		}
		if msg.kind == "approve" {
			if definiteProposalRefusal(msg.err) {
				delete(m.proposalAttempts, p.row.ID)
				p.message = proposalFailure(msg.err)
				return nil
			}
			return m.proposalCall("recover")
		}
		p.message = "Approval outcome unclear · r reads the accepted ID. Do not approve again."
	case "progress":
		p.message = "Setup accepted · start members separately after it completes."
		if msg.err != nil {
			p.progress = "Cannot read setup progress · r to read again."
		} else {
			p.progress = msg.progress
		}
		p.page = 0
	case "decline":
		p.preview.Ready = false
		p.message = "Proposal declined."
		if msg.err != nil {
			p.message = proposalFailure(msg.err)
		}
	}
	return nil
}

// A page is counted only by View, with the same geometry used to draw it.
func (p *proposalView) lines(width int) []string {
	text := "Proposal ID: " + p.row.ID
	switch {
	case p.setupID != "":
		text += "\nSetup ID: " + p.setupID + "\n" + p.message + "\n" + p.progress
	case p.busy == "preview":
		text += "\nReading proposal plan…"
	case p.busy != "":
		text += "\nWorking · " + p.busy + "…"
	case p.message != "":
		text += "\n" + p.message
	default:
		text += "\nPlan hash: " + p.preview.Hash + "\n" + p.preview.Text
	}
	var lines []string
	for line := range strings.SplitSeq(text, "\n") {
		lines = append(lines, strings.Split(ansi.Hardwrap(factory.Plain(line), max(1, width), true), "\n")...)
	}
	return lines
}

func (p *proposalView) geometry(width, height int) ([]string, int, bool) {
	lines := p.lines(width)
	size := max(1, height-2)
	pages := max(1, (len(lines)+size-1)/size)
	safe := width >= 20 && height >= 4
	for _, line := range lines {
		safe = safe && ansi.StringWidth(line) <= width
	}
	return lines, pages, safe
}

func (p *proposalView) displayed(width, height int) {
	if p.width != width || p.height != height {
		p.page, p.seen = 0, 0
		p.width, p.height = width, height
	}
	_, pages, safe := p.geometry(width, height)
	p.page = min(p.page, pages-1)
	if safe && p.preview.Ready && p.busy == "" && p.message == "" && p.setupID == "" && p.page == p.seen {
		p.seen++
	}
}

func (p *proposalView) canApprove(width, height int) bool {
	_, pages, safe := p.geometry(width, height)
	return safe && p.width == width && p.height == height && p.preview.Ready && len(p.preview.Hash) == 64 && p.preview.Text != "" && p.busy == "" && p.message == "" && p.setupID == "" && p.page == pages-1 && p.seen == pages
}

func (m *model) proposalKey(key string) tea.Cmd {
	p := m.supervisor.proposal
	if key == "esc" && p.busy != "approve" && p.busy != "recover" {
		m.supervisor.proposal = nil
		return nil
	}
	if p.busy != "" {
		return nil
	}
	_, pages, safe := p.geometry(m.width, m.height)
	switch key {
	case "pgdown":
		if safe && (!p.preview.Ready || p.page < p.seen) {
			p.page = min(p.page+1, pages-1)
		}
	case "pgup":
		p.page = max(0, p.page-1)
	case "A":
		if m.supervisor.cancel == nil && !m.supervisor.busy && !m.proposalAttempts[p.row.ID] && p.canApprove(m.width, m.height) {
			if m.proposalAttempts == nil {
				m.proposalAttempts = map[string]bool{}
			}
			m.proposalAttempts[p.row.ID] = true
			return m.proposalCall("approve")
		}
	case "D":
		if p.setupID == "" && p.message == "" && !m.proposalAttempts[p.row.ID] {
			return m.proposalCall("decline")
		}
	case "r":
		if p.setupID != "" {
			return m.proposalCall("progress")
		}
		if m.proposalAttempts[p.row.ID] {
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
	hints := "PgUp/PgDn pages  Esc back"
	if v.busy == "approve" || v.busy == "recover" {
		hints = "Wait for the result"
	} else if v.busy != "" {
		hints = "Esc back"
	} else if v.setupID != "" || v.message != "" {
		hints = "r read again  Esc back"
	} else if s.supervisor.cancel == nil && !s.supervisor.busy && v.canApprove(w, h) {
		hints = "A approve  D decline  PgUp back  Esc close"
	} else if v.preview.Text != "" {
		hints = "PgDn next  PgUp back  D decline  Esc close"
	}
	return strings.Join(append(lines, commandBar(p, hints, w)), "\n")
}
