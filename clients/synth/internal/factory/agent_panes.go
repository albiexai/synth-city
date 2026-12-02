package factory

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"

	"synth.local/client/internal/agentterm"
)

// AgentPane identifies a live Agent Bridge pane. Target, when supplied, is
// the exact native session:window.pane target, never a rewritten display label.
type AgentPane struct {
	Pane, Name, Team, Provider, Target string
	TeamID, SlotID                     int64
}

// AgentPanes discovers current tmux panes, not persisted mail sessions or work bindings.
func (c *Client) AgentPanes(ctx context.Context, team int64) ([]AgentPane, error) {
	raw, err := c.get(ctx, "/api/v1/agent-bridge/sessions", nil)
	if err != nil {
		return nil, err
	}
	var response struct {
		Sessions []struct {
			Pane         string `json:"pane_id"`
			Status       string
			SlotID       int64  `json:"team_slot_id"`
			Slot         string `json:"team_slot_name"`
			Role         string `json:"team_slot_role"`
			TeamID       int64  `json:"team_preset_id"`
			Team         string `json:"team_preset_name"`
			Session      string `json:"session_name"`
			Provider     string
			ProviderName string `json:"provider_display_name"`
			Target       string `json:"tmux_target"`
		}
	}
	if json.Unmarshal(raw, &response) != nil || response.Sessions == nil {
		return nil, fmt.Errorf("%w: invalid agent session list", ErrSchema)
	}
	var panes []AgentPane
	seen := make(map[string]bool)
	for _, s := range response.Sessions {
		if (team > 0 && team != s.TeamID) || (s.Status != "active" && s.Status != "idle") || !agentterm.ValidPane(s.Pane) || !validBridgeTarget(s.Target, s.Pane) || seen[s.Pane] {
			continue
		}
		seen[s.Pane] = true
		p := AgentPane{Pane: s.Pane, TeamID: s.TeamID, SlotID: s.SlotID,
			Name: paneLabel(s.Slot, s.Role, s.Session, s.Pane), Team: paneLabel(s.Team),
			Provider: paneLabel(s.ProviderName, s.Provider), Target: s.Target}
		if p.Team == "" && s.TeamID > 0 {
			p.Team = fmt.Sprintf("Team %d", s.TeamID)
		}
		panes = append(panes, p)
	}
	return panes, nil
}

func paneLabel(candidates ...string) string {
	for _, s := range candidates {
		if label := strings.TrimSpace(Plain(s)); label != "" {
			return label
		}
	}
	return ""
}
