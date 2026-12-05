import type { CampaignLessons as Lessons } from "@/types/factory";
import { Section } from "./SectionShell";
import { ASK_ROLE } from "./campaignFormat";
import { CampaignChangeComparisons } from "./CampaignFlow";
import { CampaignText } from "./CampaignText";
import { anchor } from "../styles";

// #1992: where the page also shows the live agents' views (``listed``), the frozen views are part of that one list, and
// this section only counts them and links there. A pinned snapshot has no live list, so it keeps the frozen views here.
export function CampaignLessons({ lessons, listed = false }: { lessons?: Lessons | null; listed?: boolean }) {
  return (
    <Section id="campaign-lessons" title="Lessons" surface="detail">
      {lessons == null ? <p className="text-sm text-muted-foreground">Unknown · lessons were not stored in this snapshot.</p> : (
        <>
          <div className="space-y-2">
            <h4 className="text-sm font-semibold">Applied changes</h4>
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
            <h4 className="text-sm font-semibold">Unacted suggestions</h4>
            {lessons.unacted_suggestions.length === 0 ? <p className="text-sm text-muted-foreground">No suggestions recorded.</p> : (
              <ul className="list-disc space-y-1 pl-5 text-sm">
                {lessons.unacted_suggestions.map(({ id, text }) => (
                  <li key={id} className="wrap-anywhere"><CampaignText text={text} /></li>
                ))}
              </ul>
            )}
          </div>
          {listed ? (
            <p className="text-sm">
              <a className={anchor} href="#agents-views">
                {lessons.views.filter((view) => view.status === "received").length} of {lessons.views.length} finish views received before the freeze
              </a>
            </p>
          ) : (
            <div className="space-y-2">
              <h4 className="text-sm font-semibold">Agents’ views</h4>
              {lessons.views.length === 0 && <p className="text-sm text-muted-foreground">No views recorded.</p>}
              {lessons.views.map((view) => (
                <article key={view.request_id} className="space-y-1 border-t pt-3 text-sm wrap-anywhere">
                  <h5 className="font-medium">{ASK_ROLE[view.role]} · {view.agent_label}</h5>
                  {view.status === "not_received" ? <p>Not received</p>
                    : view.body ? <CampaignText text={view.body} /> : <p>View text unavailable.</p>}
                </article>
              ))}
            </div>
          )}
        </>
      )}
    </Section>
  );
}
