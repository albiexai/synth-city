import { useEffect, useState } from "react";
import { fetchAgentMailTeam } from "@/features/agent-mail/api";
import type { MailMemberResponse } from "@/types/agentMail";
import type { TeamGithubScopeListResponse } from "@/types/agentTeams";
import { useObservation } from "./reads";

export type Verifier = { memberId: number; label: string };

// #1536: the verifiers that can be asked. No route lists them, so they come from two registered reads: the Mail roster
// (the Director key goes with it, as on the other pages) and the scopes' verifier roles. The backend accepts the role
// "verifier" and every role that a scope names. A read that fails or an answer that is malformed gives an empty list: the
// page then shows no verifier Ask, as for an empty roster. The server stays the authority for a disabled slot.
export function useVerifiers(teamId: number | null, enabled: boolean, refresh: number): Verifier[] {
  const on = enabled && teamId !== null;
  const scopes = useObservation<TeamGithubScopeListResponse>(on ? `agent-teams/presets/${teamId}/github-scopes` : null);
  const [roster, setRoster] = useState<MailMemberResponse[] | null>(null);
  useEffect(() => {
    if (!on) return;
    let current = true;
    fetchAgentMailTeam(false)
      .then((answer) => { if (current) setRoster(Array.isArray(answer?.members) ? answer.members : null); })
      .catch(() => { if (current) setRoster(null); });
    return () => { current = false; };
  }, [on, refresh]);

  if (!on || roster === null || scopes.error !== null || !Array.isArray(scopes.data?.scopes)) return [];
  const roles = new Set(["verifier", ...scopes.data.scopes.flatMap((scope) => scope.verifier_roles ?? []).map((role) => role.trim().toLowerCase())]);
  return roster
    .filter((member) => member.team_preset_id === teamId && roles.has((member.role ?? "").trim().toLowerCase()))
    .map((member) => ({ memberId: member.id, label: member.display_name }))
    .sort((a, b) => a.label.localeCompare(b.label));
}
