import { Link, useSearchParams } from "react-router-dom";
import { cn } from "@/lib/utils";
import type { CampaignAsk, CampaignSnapshot } from "@/types/factory";

// #1571 part 5: the campaign page has tabs, chosen by ?tab= in the URL. A link opens the right tab, and Back returns
// to the earlier one. Overview is the default and has no tab value in the URL. #1992: the former Details tab is split
// into Quality (checks and reviews) and Lessons (the agents' views and what changed as a result).
export type CampaignTab = "overview" | "analysis" | "quality" | "lessons";
const TABS: [CampaignTab, string][] = [["overview", "Overview"], ["analysis", "Analysis"], ["quality", "Quality"], ["lessons", "Lessons"]];

/** A value that is not a tab opens Overview. The former ``details`` opens Quality, so older links keep working. */
// eslint-disable-next-line react-refresh/only-export-components
export const tabFromValue = (value: string | null): CampaignTab =>
  value === "details" ? "quality" : value === "analysis" || value === "quality" || value === "lessons" ? value : "overview";

/**
 * Which tabs have something to look at, from the snapshot's and the asks' own fields and no new calculation. Analysis: a
 * bottleneck is ranked above the thresholds and the page shows that diagnosis (a frozen page omits it, so it never marks
 * Analysis). Quality: a check has flaky heads. Lessons: an ask waits for its reply, or an answered ask has no lesson yet.
 * A field that is unknown, or asks that were not read, mark nothing.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function needsALook(snapshot: CampaignSnapshot, showsDiagnosis = true, asks: CampaignAsk[] = []): Record<CampaignTab, boolean> {
  const window = snapshot.bottlenecks?.whole_campaign;
  return {
    overview: false,
    analysis: showsDiagnosis && window?.state === "ranked" && window.stages.length > 0,
    quality: (snapshot.ci?.check_outcomes ?? []).some((outcome) => (outcome.flaky_heads.value ?? 0) > 0),
    lessons: asks.some((ask) => ask.status === "open" || (ask.status === "answered" && !ask.lesson)),
  };
}

export function CampaignTabs({ tab, snapshot, showsDiagnosis = true, asks }: {
  tab: CampaignTab; snapshot: CampaignSnapshot; showsDiagnosis?: boolean; asks?: CampaignAsk[];
}) {
  const [params] = useSearchParams();
  const marks = needsALook(snapshot, showsDiagnosis, asks);
  const search = (value: CampaignTab) => {
    const next = new URLSearchParams(params);
    next.delete("tab");
    if (value !== "overview") next.set("tab", value);
    const text = next.toString();
    return text ? `?${text}` : "";
  };
  return (
    <nav aria-label="Campaign sections" className="flex flex-wrap gap-1 border-b">
      {TABS.map(([value, name]) => (
        <Link
          key={value}
          to={{ search: search(value) }}
          aria-current={value === tab ? "page" : undefined}
          className={cn(
            "-mb-px min-h-11 border-b-2 px-3 py-2 text-sm font-medium transition-colors focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring",
            value === tab ? "border-primary text-foreground" : "border-transparent text-muted-foreground hover:text-foreground",
          )}
        >
          {name}
          {marks[value] && (
            <>
              <span aria-hidden="true" className="ml-1.5 inline-block h-2 w-2 rounded-full bg-amber-500" />
              <span className="sr-only"> needs a look</span>
            </>
          )}
        </Link>
      ))}
    </nav>
  );
}

/**
 * How much of the campaign the recorded measures cover. A measure is recorded for the whole campaign (covered), for part of
 * it (its recorder began during the campaign) or not at all for this snapshot (no recorder, or one that began after the
 * snapshot's cutoff). The backend lists every measure, also one that was never recorded, so the three are told apart.
 * A snapshot that records no coverage is never "full".
 */
// eslint-disable-next-line react-refresh/only-export-components
export function coverageLine(snapshot: CampaignSnapshot): string {
  const recorded = snapshot.recorded_coverage;
  if (recorded.length === 0) return "Coverage: unknown — the snapshot records no coverage";
  const cutoff = new Date(snapshot.as_of);
  const gaps = recorded.filter((entry) => !entry.covered);
  const unrecorded = gaps.filter((entry) => !entry.started_at || new Date(entry.started_at) > cutoff).length;
  const partial = gaps.length - unrecorded;
  if (gaps.length === 0) return "Coverage: full";
  const total = recorded.length;
  if (unrecorded === total) {
    return `Coverage: not recorded — ${total === 1 ? "the one recorded measure has no data" : `none of the ${total} recorded measures has data`} for this snapshot`;
  }
  // The noun follows "of N"; the verb follows the count before it.
  const parts = [
    partial > 0 && `${partial} of ${total} recorded ${total === 1 ? "measure" : "measures"} ${partial === 1 ? "covers" : "cover"} only part of this campaign`,
    unrecorded > 0 && `${unrecorded} of ${total} ${unrecorded === 1 ? "is" : "are"} not recorded`,
  ].filter(Boolean).join("; ");
  return `Coverage: partial — ${parts}`;
}

/** The coverage line. The Recording notice, when there is one, is its body: a summary that opens it (#1839). */
export const CoverageLine = ({ snapshot, note }: { snapshot: CampaignSnapshot; note?: string | null }) => (
  note ? (
    <details className="text-sm">
      <summary className="min-h-6 w-fit cursor-pointer font-medium">{coverageLine(snapshot)}</summary>
      <p role="note" className="mt-2 rounded border p-3 wrap-anywhere">{note}</p>
    </details>
  ) : <p className="text-sm font-medium">{coverageLine(snapshot)}</p>
);
