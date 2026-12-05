package tui

import (
	"context"
	"strings"

	tea "github.com/charmbracelet/bubbletea"
	"github.com/charmbracelet/x/ansi"
	"synth.local/client/internal/factory"
)

type panePreview struct {
	pane          factory.AgentPane
	cancel        context.CancelFunc
	err           error
	text          string
	width, offset int
	lines         []string
}

type previewResult struct {
	preview *panePreview
	text    string
	err     error
}

func (a *agentPicker) closePreview() {
	if v := a.preview; v != nil && v.cancel != nil {
		v.cancel()
	}
	a.preview = nil
}

func (m *model) loadPreview(pane factory.AgentPane) tea.Cmd {
	m.agents.closePreview()
	ctx, cancel := context.WithCancel(m.ctx)
	v := &panePreview{pane: pane, cancel: cancel}
	m.agents.preview = v
	client := m.client
	return func() tea.Msg { text, err := client.PreviewPane(ctx, pane); return previewResult{v, text, err} }
}

func (m *model) receivePreview(msg previewResult) {
	if m.agents == nil || m.agents.preview != msg.preview {
		return
	}
	v := msg.preview
	if v == nil || v.cancel == nil {
		return
	}
	v.cancel()
	v.cancel = nil
	v.text, v.err = msg.text, msg.err
}

func (v *panePreview) layout(width int) {
	if v.width == width || v.text == "" {
		return
	}
	v.width = width
	v.lines = strings.Split(ansi.Hardwrap(v.text, max(1, width), true), "\n")
}

func (m *model) previewKey(key string) tea.Cmd {
	v := m.agents.preview
	if key == "esc" {
		m.agents.closePreview()
		return nil
	}
	if key == "r" {
		return m.loadPreview(v.pane)
	}
	v.layout(m.width)
	page := max(1, m.height-2)
	last := max(0, len(v.lines)-page)
	v.offset = min(v.offset, last)
	switch key {
	case "up", "k":
		v.offset = max(0, v.offset-1)
	case "down", "j":
		v.offset = min(last, v.offset+1)
	case "pgup":
		v.offset = max(0, v.offset-page)
	case "pgdown":
		v.offset = min(last, v.offset+page)
	case "home", "g":
		v.offset = 0
	case "end", "G":
		v.offset = last
	}
	return nil
}

func renderPreview(s screen, p ink) string {
	v, w, h := s.agents.preview, s.Width, s.Height
	target := v.pane.Target
	if target == "" {
		target = v.pane.Pane
	}
	lines := []string{panelTitle(p, "Read-only preview", v.pane.Name+" · "+target, w)}
	if h > 2 {
		switch {
		case v.cancel != nil:
			lines = append(lines, "Reading preview…")
		case v.err != nil:
			lines = append(lines, p.apply(danger, clip("Preview failed: "+plain(v.err.Error()), w)))
		case v.text == "":
			lines = append(lines, "Preview is empty.")
		default:
			v.layout(w)
			page := h - 2
			start := min(v.offset, max(0, len(v.lines)-page))
			lines = append(lines, v.lines[start:min(start+page, len(v.lines))]...)
		}
	}
	for len(lines) < h-1 {
		lines = append(lines, "")
	}
	if h > 1 {
		lines = append(lines, commandBar(p, "Esc back  r refresh  ↑/↓ scroll  PgUp/PgDn page", w))
	}
	return strings.Join(lines, "\n")
}
