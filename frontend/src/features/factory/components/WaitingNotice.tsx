import type { MilestoneStatesResponse } from "@/types/factory";
import { useObservation } from "../reads";

export function WaitingNotice({ teamId, scopeId }: { teamId?: number; scopeId?: number }) {
  const query = new URLSearchParams();
  if (teamId) query.set("team_id", String(teamId));
  if (scopeId) query.set("scope_id", String(scopeId));
  const suffix = query.size ? `?${query}` : "";
  const state = useObservation<MilestoneStatesResponse>(`factory/milestone-states${suffix}`);
  const waiting = Array.isArray(state.data?.waiting) ? state.data.waiting : [];
  if (!waiting.length) return null;

  const count = state.data?.waiting_truncated ? `More than ${waiting.length}` : String(waiting.length);
  return (
    <p className="text-sm" data-testid="waiting-notice">
      {count} ready {waiting.length === 1 && !state.data?.waiting_truncated ? "issue has" : "issues have"} no team for their milestone.
    </p>
  );
}
