import type { CampaignLessons as Lessons } from "@/types/factory";
import { panel } from "../styles";
import { CampaignChangeComparisons } from "./CampaignFlow";

const ROLES = { leader: "Leader", supervisor: "Supervisor", verifier: "Verifier" } as const;

export function CampaignLessons({ lessons }: { lessons?: Lessons | null }) {
  return (
    <section aria-labelledby="campaign-lessons" className={`${panel} min-w-0`}>
      <h4 id="campaign-lessons" className="font-semibold">Lessons</h4>
      {lessons == null ? <p className="text-sm text-muted-foreground">Unknown · lessons were not stored in this snapshot.</p> : (
        <>
          <div className="space-y-2">
            <h5 className="text-sm font-semibold">Applied changes</h5>
            <p className="text-xs text-muted-foreground wrap-anywhere">
              Change coverage {lessons.change_coverage} · Timing coverage {lessons.timing_coverage}
              {lessons.timing_unknown_reasons.length > 0 && ` · ${lessons.timing_unknown_reasons.join(", ").replaceAll("_", " ")}`}
            </p>
            {lessons.changes === null ? <p className="text-sm text-muted-foreground">Unknown · changes unavailable.</p> : (
              <>
                {lessons.changes.length === 0 && <p className="text-sm text-muted-foreground">No applied changes recorded.</p>}
                {lessons.changes.length > 0 && <ul aria-label="Applied changes" className="space-y-2"><CampaignChangeComparisons markers={lessons.changes} /></ul>}
              </>
            )}
          </div>
          <div className="space-y-2">
            <h5 className="text-sm font-semibold">Unacted suggestions</h5>
            {lessons.unacted_suggestions.length === 0 ? <p className="text-sm text-muted-foreground">No suggestions recorded.</p> : (
              <ul className="list-disc space-y-1 pl-5 text-sm">
                {lessons.unacted_suggestions.map(({ id, text }) => (
                  <li key={id} className="whitespace-pre-wrap wrap-anywhere">{text}</li>
                ))}
              </ul>
            )}
          </div>
          <div className="space-y-2">
            <h5 className="text-sm font-semibold">Agents’ views</h5>
            {lessons.views.length === 0 && <p className="text-sm text-muted-foreground">No views recorded.</p>}
            {lessons.views.map((view) => (
              <article key={view.request_id} className="space-y-1 rounded border p-3 text-sm wrap-anywhere">
                <h6 className="font-medium">{ROLES[view.role]} · {view.agent_label}</h6>
                <p className="whitespace-pre-wrap">
                  {view.status === "not_received" ? "Not received" : view.body || "View text unavailable."}
                </p>
              </article>
            ))}
          </div>
        </>
      )}
    </section>
  );
}
