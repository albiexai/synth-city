import type { ReactNode } from "react";
import type { CampaignCost, HealthBottleneckStage, HealthBottleneckWindow, HealthItemTime, HealthItemTimeBand } from "@/types/factory";
import { type ActorLabels } from "../../actorNames";
import { formatDuration } from "../../auditSummary";
import { bottleneckStageLabel, formatUsd } from "./campaignFormat";
import { reasonText, reasonsText } from "./campaignReasons";

// #1663 part B: the parts that the Overview health card and the campaign headline tiles share. A line shows only when
// its data is there. Unknown is never shown as zero.

const NOTE = "block max-w-[60ch] text-xs text-muted-foreground wrap-anywhere";
export const Note = ({ children }: { children: ReactNode }) => <span className={NOTE}>{children}</span>;

/** The Overview health card ("card") and the headline tiles of the campaign page ("tile") keep their own type. */
export type Surface = "card" | "tile";

/**
 * The recorded coverage, in its own word. The word always shows, so colour carries nothing (#1803). Full is plain text.
 * Partial is a chip with a solid outline. Unavailable is a chip with a dashed outline, like "unknown": nothing is known.
 * Never "partial" for an unavailable figure.
 */
export const Coverage = ({ coverage, surface = "tile" }: { coverage: string; surface?: Surface }) =>
  coverage === "full" ? <>{coverage}</> : (
    <span
      className={`rounded border px-1.5 text-xs ${coverage === "partial" ? "border-solid" : "border-dashed"} ${surface === "card" ? "font-medium" : "text-muted-foreground"}`}
    >{coverage}</span>
  );

/** The occupied bands of an item-time figure, in the order that the snapshot gives them. */
const occupiedBands = (item: HealthItemTime) => item.bands.filter((row) => row.timed > 0 || row.items > 0);

/** One line: the median of each occupied band, or "unknown" for a band with no timed item. Never zero. */
// eslint-disable-next-line react-refresh/only-export-components
export const bandSummary = (item: HealthItemTime) =>
  occupiedBands(item)
    .map((row) => `${row.band} lines ${row.median_seconds === null || row.timed === 0 ? "unknown" : formatDuration(row.median_seconds)}`)
    .join(" · ");

/**
 * The bands of an item-time figure: the median of each occupied band with its p85, its sample and its coverage; a band
 * with no timed item says why. `headline` is the size of the median. `fallbackReasons` are the item-level reasons that
 * a band without its own reason shows. `collapse` (#1571 part 3) shows one line of medians and puts the band details
 * behind a disclosure; the item's coverage and reasons stay visible.
 */
export function ItemTimeBands({ item, headline, surface, fallbackReasons = [], coverageBadge = false, collapse = false }: {
  item: HealthItemTime;
  headline: "text-base" | "text-lg";
  surface: Surface;
  fallbackReasons?: string[];
  coverageBadge?: boolean;
  collapse?: boolean;
}) {
  const card = surface === "card";
  const bands = occupiedBands(item);
  const unknownRow = (row: HealthItemTimeBand) => {
    const text = (
      <>
        {row.band} lines: <em>unknown</em> · {reasonsText(row.unknown_reasons.length ? row.unknown_reasons : fallbackReasons)} · {row.timed} of {row.items} timed
      </>
    );
    return card ? <span className="text-muted-foreground">{text}</span> : <Note>{text}</Note>;
  };
  const list = (
    <ul className="space-y-1">
      {bands.map((row) => (
        <li key={row.band} className={card ? "wrap-anywhere" : undefined}>
          {row.median_seconds === null || row.timed === 0 ? (
            // The card's unknown row keeps the card's text size; the tile's is a note.
            unknownRow(row)
          ) : (
            <>
              <strong className={headline}>{formatDuration(row.median_seconds)}</strong>{" "}
              <span className="text-xs text-muted-foreground">median</span>
              <Note>
                {row.band} lines · p85 {row.p85_seconds === null ? "unknown" : formatDuration(row.p85_seconds)} · n = {row.timed}
                {row.small_sample && " · small sample"}
                {row.coverage !== "full" && ` · ${row.coverage}`}
              </Note>
            </>
          )}
        </li>
      ))}
    </ul>
  );
  return (
    <>
      {collapse ? (
        <details className="space-y-1">
          <summary className="cursor-pointer text-sm font-medium wrap-anywhere">{bandSummary(item)}</summary>
          {list}
        </details>
      ) : list}
      {item.coverage !== "full" && (
        <Note>
          {coverageBadge ? <Coverage coverage={item.coverage} /> : item.coverage}
          {item.unknown_reasons.length > 0 && (coverageBadge ? " " : " · ")}
          {item.unknown_reasons.length > 0 && reasonsText(item.unknown_reasons)}
        </Note>
      )}
    </>
  );
}

/**
 * What a cost covers, with the amount or without it: coverage is recorded even when the total is unknown. `headline`
 * is the size of the amount. `teamWide` says that the cost is not split by repository.
 */
export function CostDetails({ cost, headline, surface, teamWide = false, unknown }: {
  cost: CampaignCost;
  headline: "text-base" | "text-2xl";
  surface: Surface;
  teamWide?: boolean;
  unknown: ReactNode;
}) {
  // #1565: a snapshot that lists its members but not how many are priced: count the priced ones.
  const known = cost.members_known ?? (cost.members?.length ? cost.members.filter((member) => member.value_usd !== null).length : null);
  const total = cost.members_total ?? (cost.members?.length || null);
  const covers = total !== null && known !== null ? `covers ${known} of ${total} members` : null;
  // The price date only when a price was applied (the backend sets it only then).
  const line = [covers, cost.prices_as_of && `prices as of ${cost.prices_as_of}`].filter(Boolean).join(" · ");
  const unattributed = cost.unattributed;
  const members = cost.unknown_members.map((member, index) => (
    <Note key={`${member.member}-${index}`}>{member.member} unknown: {reasonText(member.reason)}</Note>
  ));
  // #1509: the unattributed usage stays in view, with its amount or its unknown reason, also on the tile.
  const unattributedNote = unattributed && (
    <Note>
      Unattributed: {unattributed.value_usd === null ? "unknown cost" : `≈ ${formatUsd(unattributed.value_usd)}`}
      {unattributed.events !== null && ` · ${unattributed.events} usage records`}
      {unattributed.reasons.length > 0 && ` · ${reasonsText(unattributed.reasons)}`}
    </Note>
  );
  return (
    <>
      {cost.value_usd === null ? unknown : (
        <>
          <strong className={headline}>≈ {formatUsd(cost.value_usd)}</strong>{" "}
          {cost.coverage !== "full" && <Coverage coverage={cost.coverage} surface={surface} />}
        </>
      )}
      {line && <Note>{line}</Note>}
      {cost.value_usd !== null && cost.reasons.length > 0 && <Note>{reasonsText(cost.reasons)}</Note>}
      {cost.current_session_only && <Note>current session only: each member's earlier sessions are not read</Note>}
      {teamWide && <Note>team-wide, not split by repository</Note>}
      {unattributedNote}
      {/* #1839: a tile is narrow, so the unknown members sit behind a summary there. The Overview card keeps them in view. */}
      {surface === "tile" && cost.unknown_members.length > 0 ? (
        <details className="text-xs">
          <summary className="min-h-6 w-fit cursor-pointer text-muted-foreground">Per-member details</summary>
          {members}
        </details>
      ) : members}
    </>
  );
}

/**
 * A window with no ranked stage. An unknown ranking is not a negative result: it never says that no stage qualified
 * (V1 review 489). The largest stage that was observed follows, with `children` for what a surface adds to its line.
 */
export function UnrankedBottleneck({ state, largest, labels, spaced = false, children }: {
  state: HealthBottleneckWindow["state"];
  largest: HealthBottleneckStage | null;
  labels?: ActorLabels;
  /** The campaign page puts a gap between its headline and its line. The Overview card does not. */
  spaced?: boolean;
  children?: ReactNode;
}) {
  return (
    <span className={spaced ? "block space-y-1 wrap-anywhere" : "wrap-anywhere"}>
      <strong className={spaced ? "block text-base" : "text-base"}>{state === "unknown" ? "Ranking unknown" : "None above the thresholds"}</strong>
      {largest && (
        <span className="block text-xs text-muted-foreground">
          {state === "unknown" ? "Largest observed so far" : "Largest so far"}: {bottleneckStageLabel(largest, labels)}{children}
        </span>
      )}
    </span>
  );
}
