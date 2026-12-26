import { useLayoutEffect, useRef } from "react";
import type { WorkListResponse, WorkNotStartedIssue, WorkProjection } from "@/types/factory";
import { useCursorList, useObservation } from "../reads";
import { DependencyReason } from "./DependencyReason";
import { GithubLink } from "./GithubLink";
import { campaignCount } from "./overview/campaign";
import { Pagination } from "./Pagination";
import { ReadStatus } from "./ReadStatus";
import { WorkTable } from "./WorkTable";

const notStartedReasons = {
  scope_filtered: "Filtered out by the scope’s rules",
  design_label: "Design label",
  dispatch_label_missing: "Not ready (missing dispatch label)",
  ready: "Ready for intake",
};

function notStartedReason(issue: WorkNotStartedIssue) {
  // A held issue is not ready, whatever its labels say.
  const ready = issue.reason === "ready" || issue.reason === "waiting_for_builder";
  if (ready && issue.dependencies?.state === "held") return null;
  if (issue.reason === "waiting_for_builder") {
    return `Ready, waiting for a free builder (${issue.lanes.join(", ")})`;
  }
  return notStartedReasons[issue.reason];
}

export function WorkResults({
  query = "", withIssues = false, campaignQuery, showOwnerQueue = false, showCampaignTotal = false,
}: {
  query?: string;
  /** Issues without a work item belong to this list, so it says when some can be missing. */
  withIssues?: boolean;
  /** The API lists issues without a work item only for a campaign. This read adds them to a list of all time.
   *  Null: they belong to the list, but the campaign is not known. */
  campaignQuery?: string | null;
  showOwnerQueue?: boolean;
  showCampaignTotal?: boolean;
}) {
  const state = useCursorList<WorkProjection>(
    `factory/work-items${query ? `?${query}` : ""}`,
    "items",
    (row) => row.item.id,
  );
  const root = useRef<HTMLDivElement>(null);
  const { getPosition, rememberPosition } = state;
  const campaign = state.data?.campaign;
  const issues = useObservation<WorkListResponse>(campaignQuery ? `factory/work-items?${campaignQuery}` : null);
  const source = campaign ?? issues.data?.campaign;
  const notStarted = source?.not_started ?? [];
  // An answer without the campaign's total comes from a campaign with an unread repository.
  const unread = campaignQuery === null || (withIssues && Boolean(campaignQuery ?? campaign) && source?.in_scope == null);
  const missing = unread ? " · not-started issues may be missing" : "";
  const tracked = state.data?.total ?? 0;
  const total = (showCampaignTotal ? campaign?.in_scope : undefined) ?? tracked;
  const exact = showCampaignTotal && campaign ? campaignCount(campaign) : null;
  // #2683: beside the shared words, which are the only campaign total, these numbers say only what the list holds.
  const listed = `${tracked} matching work ${tracked === 1 ? "item" : "items"}${notStarted.length > 0 ? ` · ${notStarted.length} not started` : ""}`;
  const count = exact ? listed : campaign && notStarted.length > 0
    ? `${tracked + notStarted.length} in ${campaign.selector} · ${tracked} work ${tracked === 1 ? "item" : "items"} · ${notStarted.length} not started${missing}`
    : `${total} ${total === 1 ? "item" : "items"}${campaign ? ` in ${campaign.selector}` : `, all time${notStarted.length > 0 ? ` · ${notStarted.length} not started` : ""}`}${missing}`;
  useLayoutEffect(() => {
    const element = root.current;
    if (!element) return;
    const main = element.closest("main") ?? document.documentElement;
    const table = element.querySelector<HTMLElement>("[data-work-table]");
    const position = getPosition();
    if (position) {
      const link = [
        ...element.querySelectorAll<HTMLAnchorElement>("a[href]"),
      ].find(
        (candidate) =>
          candidate.getAttribute("href") === position.focusHref &&
          candidate.textContent === position.focusText,
      );
      link?.focus({ preventScroll: true });
      main.scrollTop = position.top;
      if (table) table.scrollLeft = position.left;
    }
    return () => {
      const active = document.activeElement;
      rememberPosition({
        top: main.scrollTop,
        left:
          element.querySelector<HTMLElement>("[data-work-table]")?.scrollLeft ??
          0,
        focusHref:
          active instanceof HTMLAnchorElement && element.contains(active)
            ? active.getAttribute("href")
            : null,
        focusText:
          active instanceof HTMLAnchorElement && element.contains(active)
            ? active.textContent
            : null,
      });
    };
  }, [getPosition, rememberPosition]);
  return (
    <div ref={root} className="space-y-4">
      <ReadStatus state={state} />
      {campaignQuery && <ReadStatus state={issues} />}
      {state.data && (
        <>
          {showOwnerQueue && (
            <p className="text-sm text-muted-foreground">
              Expected order, recomputed on each poll. Relabelling, priority changes and a free builder can change it.
            </p>
          )}
          {state.data.rows.length ? (
            <WorkTable rows={state.data.rows} showOwnerQueue={showOwnerQueue} />
          ) : notStarted.length === 0 && !unread && (
            <p>
              No work matches these filters. Clear filters to inspect the whole
              factory.
            </p>
          )}
          {notStarted.length > 0 && (
            <section aria-labelledby="not-started-work" className="space-y-2">
              <h3 id="not-started-work" className="font-semibold">Not started</h3>
              <ul className="divide-y rounded-lg border">
                {notStarted.map((issue) => (
                  <li
                    key={`${issue.repository.owner}/${issue.repository.name}#${issue.issue_number}`}
                    className="grid gap-1 px-3 py-2 text-sm sm:grid-cols-[minmax(0,2fr)_minmax(0,1fr)]"
                  >
                    <div className="min-w-0 wrap-anywhere">
                      <GithubLink identity={issue.repository} kind="issues" id={issue.issue_number}>
                        #{issue.issue_number} {issue.title}
                      </GithubLink>
                      {issue.labels.length > 0 && (
                        <div className="mt-1 flex flex-wrap gap-1">
                          {issue.labels.map((label) => (
                            <span key={label} className="rounded border px-1.5 text-xs text-muted-foreground">
                              {label}
                            </span>
                          ))}
                        </div>
                      )}
                    </div>
                    <div className="min-w-0 space-y-1 wrap-anywhere text-muted-foreground">
                      {notStartedReason(issue)}
                      {issue.dependencies && <DependencyReason info={issue.dependencies} />}
                    </div>
                  </li>
                ))}
              </ul>
            </section>
          )}
          <Pagination state={state} countLabel={count} />
          {exact && <p className="text-sm font-semibold wrap-anywhere">{exact}</p>}
          {!exact && showCampaignTotal && campaign && notStarted.length === 0 && (campaign.in_scope === null || state.data.total !== total) && (
            <p className="text-sm text-muted-foreground">
              {campaign.in_scope === null ? "Campaign total unavailable." : `${state.data.total} tracked Work items match.`}
            </p>
          )}
        </>
      )}
    </div>
  );
}
