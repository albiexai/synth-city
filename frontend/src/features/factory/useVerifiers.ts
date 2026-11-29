import { useEffect, useRef, useState } from "react";
import { fetchAgentMailTeam } from "@/features/agent-mail/api";
import type { MailMemberResponse } from "@/types/agentMail";
import type { AgentTeamPreset, TeamGithubScopeListResponse } from "@/types/agentTeams";
import { useObservation } from "./reads";

export type Verifier = { memberId: number; label: string };

// #1536: the verifiers that can be asked. No route lists them, so they come from three registered reads: the Mail roster
// (the Director key goes with it, as on the other pages), the preset's slots and the scopes' verifier roles. The server
// decides from the member's team slot: the slot is not disabled and its role is "verifier" or a role that a scope names.
// The member's own role is only a copy and can differ, so it is not used. A read that fails or an answer that is malformed
// gives an empty list: the page then shows no verifier Ask, as for an empty roster. ``refresh`` reads all three again.
export function useVerifiers(teamId: number | null, enabled: boolean, refresh: number): Verifier[] {
  const on = enabled && teamId !== null;
  const scopes = useObservation<TeamGithubScopeListResponse>(on ? `agent-teams/presets/${teamId}/github-scopes` : null);
  const preset = useObservation<AgentTeamPreset>(on ? `agent-teams/presets/${teamId}` : null);
  const [roster, setRoster] = useState<MailMemberResponse[] | null>(null);
  const { refresh: refreshScopes } = scopes;
  const { refresh: refreshPreset } = preset;
  const seen = useRef(refresh);
  useEffect(() => {
    if (seen.current === refresh) return;
    seen.current = refresh;
    if (!on) return;
    void refreshScopes();
    void refreshPreset();
  }, [on, refresh, refreshScopes, refreshPreset]);
  useEffect(() => {
    if (!on) return;
    let current = true;
    fetchAgentMailTeam(false)
      .then((answer) => { if (current) setRoster(Array.isArray(answer?.members) ? answer.members : null); })
      .catch(() => { if (current) setRoster(null); });
    return () => { current = false; };
  }, [on, refresh]);

  if (!on || roster === null || scopes.error !== null || preset.error !== null
    || !Array.isArray(scopes.data?.scopes) || !Array.isArray(preset.data?.slots)) return [];
  const roles = new Set(["verifier", ...scopes.data.scopes.flatMap((scope) => scope.verifier_roles ?? []).map((role) => role.trim().toLowerCase())]);
  const slots = new Map(preset.data.slots.map((slot) => [slot.id, slot]));
  return roster
    .filter((member) => {
      const slot = member.team_slot_id == null ? undefined : slots.get(member.team_slot_id);
      return member.team_preset_id === teamId && slot !== undefined && slot.enabled !== false && roles.has((slot.role ?? "").trim().toLowerCase());
    })
    .map((member) => ({ memberId: member.id, label: member.display_name }))
    .sort((a, b) => a.label.localeCompare(b.label));
}
