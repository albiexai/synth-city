package factory

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"unicode/utf8"

	"synth.local/client/internal/agentterm"
	"synth.local/client/internal/termtext"
)

const previewBytes = 64 << 10
const previewLines = 512

// PreviewPane reads a snapshot without requesting a grant or opening a terminal.
func (c *Client) PreviewPane(ctx context.Context, pane AgentPane) (string, error) {
	content, err := c.previewContent(ctx, pane)
	if err != nil {
		return "", err
	}
	return safePreview(content), nil
}

// PreviewPaneTail is PreviewPane for a pane that shows the newest output: the same target
// checks and the same read, and then the last lines of the text.
func (c *Client) PreviewPaneTail(ctx context.Context, pane AgentPane) (string, error) {
	content, err := c.previewContent(ctx, pane)
	if err != nil {
		return "", err
	}
	return safePreviewTail(content), nil
}

func (c *Client) previewContent(ctx context.Context, pane AgentPane) (string, error) {
	if !agentterm.ValidPane(pane.Pane) || !validBridgeTarget(pane.Target, pane.Pane) {
		return "", errors.New("invalid Agent Bridge preview target")
	}
	target := pane.Target
	if target == "" {
		target = pane.Pane
	}
	raw, err := c.get(ctx, "/api/v1/agent-bridge/sessions/"+target+"/preview", nil)
	if err != nil {
		return "", err
	}
	var result struct {
		Target  string
		Content *string
	}
	if json.Unmarshal(raw, &result) != nil || result.Target != target || result.Content == nil {
		return "", fmt.Errorf("%w: invalid Agent Bridge preview", ErrSchema)
	}
	return *result.Content, nil
}

// safePreviewTail keeps the newest lines of a snapshot. It cleans the whole text before it
// cuts, because a cut inside an escape sequence could leave half of it. The text then has at most
// previewLines lines and previewBytes bytes, cut at a line boundary, and starts with a note when it was cut.
func safePreviewTail(s string) string {
	const marker = "[earlier output omitted]\n"
	s = strings.TrimRight(termtext.Markdown(s), " \n") // the end of a terminal snapshot is blank
	cut := false
	if strings.Count(s, "\n") >= previewLines {
		for n := strings.Count(s, "\n") - previewLines + 1; n > 0; n-- {
			s = s[strings.IndexByte(s, '\n')+1:]
		}
		cut = true
	}
	for len(s) > previewBytes-len(marker) {
		cut = true
		if i := strings.IndexByte(s, '\n'); i >= 0 {
			s = s[i+1:]
			continue
		}
		start := len(s) - (previewBytes - len(marker)) // one line is too long: keep its end, from a whole character
		for start < len(s) && !utf8.RuneStart(s[start]) {
			start++
		}
		s = s[start:]
	}
	if cut {
		return marker + s
	}
	return s
}

// Keep a prefix, never a suffix: a suffix could start inside an OSC payload.
func safePreview(s string) string {
	const marker = "\n[preview truncated]"
	truncated := len(s) > previewBytes
	if truncated {
		s = s[:previewBytes]
	}
	s = termtext.Markdown(s)
	if len(s) > previewBytes {
		truncated = true
	}
	// Allow room for the omission marker within both limits.
	lines := 0
	for i, r := range s {
		if r == '\n' {
			lines++
			if lines == previewLines {
				s = s[:i]
				truncated = true
				break
			}
		}
	}
	if !truncated {
		return s
	}
	if lines >= previewLines-1 {
		if i := strings.LastIndexByte(s, '\n'); i >= 0 {
			s = s[:i]
		}
	}
	if len(s) > previewBytes-len(marker) {
		end := previewBytes - len(marker)
		for end > 0 && !utf8.RuneStart(s[end]) {
			end--
		}
		s = s[:end]
	}
	return s + marker
}
