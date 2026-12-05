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
	Pane, Name, Team, Provider, Target                    string
	TeamID, SlotID                                        int64
	Model, Effort, Platform, Subscription, MetadataSource string
	Activity                                              PaneActivity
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
			ProviderName string       `json:"provider_display_name"`
			Target       string       `json:"tmux_target"`
			Launch       *paneLaunch  `json:"launch_metadata"`
			Activity     PaneActivity `json:"agent_status"`
		}
	}
	if json.Unmarshal(raw, &response) != nil || response.Sessions == nil {
		return nil, fmt.Errorf("%w: invalid agent session list", ErrSchema)
	}
	var panes []AgentPane
	seen := make(map[string]bool)
	var pending []slotLookup
	for _, s := range response.Sessions {
		if (team > 0 && team != s.TeamID) || (s.Status != "active" && s.Status != "idle") || !agentterm.ValidPane(s.Pane) || !validBridgeTarget(s.Target, s.Pane) || seen[s.Pane] {
			continue
		}
		seen[s.Pane] = true
		provider := paneLabel(s.ProviderName, s.Provider)
		if s.ProviderName == "" && s.Provider == "omp-cli" {
			provider = "oh-my-pi"
		}
		p := AgentPane{Pane: s.Pane, TeamID: s.TeamID, SlotID: s.SlotID,
			Name: paneLabel(s.Slot, s.Role, s.Session, s.Pane), Team: paneLabel(s.Team),
			Provider: provider, Target: s.Target, Activity: s.Activity}
		if p.Team == "" && s.TeamID > 0 {
			p.Team = fmt.Sprintf("Team %d", s.TeamID)
		}
		if s.Launch != nil {
			p.setMetadata(s.Launch.Model, s.Launch.Effort, panePlatform(s.Provider, s.Launch.Platform), "At launch")
		} else if s.TeamID > 0 && s.SlotID > 0 && s.Provider != "" {
			pending = append(pending, slotLookup{index: len(panes), provider: s.Provider})
		}
		panes = append(panes, p)
	}
	if len(pending) > 0 {
		c.readSlotMetadata(ctx, panes, pending)
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	return panes, nil
}

// Only these public fields describe this particular launch. A malformed
// optional record cannot invalidate discovery or be patched from a newer slot.
type paneLaunch struct {
	Model    string `json:"model"`
	Effort   string `json:"reasoning_effort"`
	Platform string `json:"platform"`
}

func (l *paneLaunch) UnmarshalJSON(b []byte) error {
	type fields paneLaunch
	var decoded fields
	if json.Unmarshal(b, &decoded) == nil {
		*l = paneLaunch(decoded)
	}
	return nil
}

type slotLookup struct {
	index    int
	provider string // exact provider ID, never a sanitized display name
}

type configuredSlot struct {
	ID       int64
	PresetID int64 `json:"preset_id"`
	Provider string
	Options  struct {
		Model        string
		BedrockModel string `json:"bedrock_model"`
		Platform     string
		Effort       string `json:"reasoning_effort"`
	} `json:"launch_options"`
}

// The bulk roster contains the slots. Reading it is best effort; a controller
// can permit pane discovery even when the roster is inaccessible.
func (c *Client) readSlotMetadata(ctx context.Context, panes []AgentPane, pending []slotLookup) {
	raw, err := c.get(ctx, "/api/v1/agent-teams/presets", nil)
	if err != nil {
		return
	}
	var roster struct {
		Presets []struct {
			ID    int64
			Slots []configuredSlot
		}
	}
	if json.Unmarshal(raw, &roster) != nil {
		return
	}
	teams := make(map[int64]map[int64]*configuredSlot)
	for _, preset := range roster.Presets {
		if _, duplicate := teams[preset.ID]; duplicate {
			teams[preset.ID] = nil
			continue
		}
		slots := make(map[int64]*configuredSlot, len(preset.Slots))
		for i := range preset.Slots {
			s := &preset.Slots[i]
			if _, duplicate := slots[s.ID]; duplicate || s.PresetID != preset.ID {
				slots[s.ID] = nil
			} else {
				slots[s.ID] = s
			}
		}
		teams[preset.ID] = slots
	}
	for _, lookup := range pending {
		p := &panes[lookup.index]
		s := teams[p.TeamID][p.SlotID]
		if s == nil || s.Provider != lookup.provider {
			continue
		}
		opts := s.Options
		platform := panePlatform(s.Provider, opts.Platform)
		model := opts.Model
		if platform == "bedrock" && strings.TrimSpace(opts.BedrockModel) != "" {
			model = opts.BedrockModel
		}
		p.setMetadata(model, opts.Effort, platform, "Slot config")
	}
}

// "anthropic" also serves as a generic no-override default in the
// controller; it does not identify a Codex/OpenCode billing platform.
func panePlatform(provider, platform string) string {
	switch platform = paneLabel(platform); platform {
	case "anthropic":
		if provider == "claude-code" {
			return platform
		}
	case "bedrock":
		if provider == "claude-code" || provider == "codex-cli" || provider == "opencode-cli" {
			return platform
		}
	case "openrouter":
		if provider == "pi-cli" {
			return platform
		}
	}
	return ""
}

func (p *AgentPane) setMetadata(model, effort, platform, source string) {
	p.Model = paneLabel(model)
	// Bedrock inference-profile ARNs can embed an AWS account identifier.
	if strings.Contains(strings.ToLower(p.Model), "arn:") {
		p.Model = ""
	}
	p.Effort, p.Platform = paneLabel(effort), platform
	if p.Model != "" || p.Effort != "" || p.Platform != "" {
		p.MetadataSource = source
	}
}

func paneLabel(candidates ...string) string {
	for _, s := range candidates {
		if label := strings.TrimSpace(Plain(s)); label != "" {
			return label
		}
	}
	return ""
}
