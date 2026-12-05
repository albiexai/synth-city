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
	return safePreview(*result.Content), nil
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
