import { useLayoutEffect, useRef } from "react";
import type { WorkProjection } from "@/types/factory";
import { useCursorList } from "../reads";
import { Pagination } from "./Pagination";
import { ReadStatus } from "./ReadStatus";
import { WorkTable } from "./WorkTable";

export function WorkResults({
  query = "", showOwnerQueue = false, showCampaignTotal = false,
}: {
  query?: string;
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
  const total = (showCampaignTotal ? campaign?.in_scope : undefined) ?? state.data?.total ?? 0;
  const count = `${total} ${total === 1 ? "item" : "items"}${campaign ? ` in ${campaign.selector}` : ", all time"}`;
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
      {state.data && (
        <>
          {showOwnerQueue && (
            <p className="text-sm text-muted-foreground">
              Expected order, recomputed on each poll. Relabelling, priority changes and a free builder can change it.
            </p>
          )}
          {state.data.rows.length ? (
            <WorkTable rows={state.data.rows} showOwnerQueue={showOwnerQueue} />
          ) : (
            <p>
              No work matches these filters. Clear filters to inspect the whole
              factory.
            </p>
          )}
          <Pagination state={state} countLabel={count} />
          {showCampaignTotal && campaign && (campaign.in_scope === null || state.data.total !== total) && (
            <p className="text-sm text-muted-foreground">
              {campaign.in_scope === null ? "Campaign total unavailable." : `${state.data.total} tracked Work items match.`}
            </p>
          )}
        </>
      )}
    </div>
  );
}
