import type { ReactNode } from "react";
import type { CampaignCost, HealthBottleneckStage, HealthBottleneckWindow, HealthItemTime } from "@/types/factory";
import { type ActorLabels } from "../../actorNames";
import { formatDuration } from "../../auditSummary";
import { bottleneckStageLabel, formatUsd } from "./campaignFormat";
import { reasonText, reasonsText } from "./campaignReasons";

// #1663 part B: the parts that the Overview health card and the campaign headline tiles share. A line shows only when
// its data is there. Unknown is never shown as zero.

const NOTE = "block text-xs text-muted-foreground wrap-anywhere";
export const Note = ({ children }: { children: ReactNode }) => <span className={NOTE}>{children}</span>;

/** The recorded coverage, in its own word: partial or unavailable. Never "partial" for an unavailable figure. */
export const Coverage = ({ coverage }: { coverage: string }) => (
  <span className="rounded border px-1.5 text-xs text-muted-foreground">{coverage}</span>
);

/**
 * The bands of an item-time figure: the median of each occupied band with its p85, its sample and its coverage; a band
 * with no timed item says why. `headline` is the size of the median. `fallbackReasons` are the item-level reasons that
 * a band without its own reason shows.
 */
export function ItemTimeBands({ item, headline, fallbackReasons = [], coverageBadge = false }: {
  item: HealthItemTime;
  headline: "text-base" | "text-lg";
  fallbackReasons?: string[];
  coverageBadge?: boolean;
}) {
  const bands = item.bands.filter((row) => row.timed > 0 || row.items > 0);
  return (
    <>
      <ul className="space-y-1">
        {bands.map((row) => (
          <li key={row.band} className="wrap-anywhere">
            {row.median_seconds === null || row.timed === 0 ? (
              <Note>
                {row.band} lines: <em>unknown</em> · {reasonsText(row.unknown_reasons.length ? row.unknown_reasons : fallbackReasons)} · {row.timed} of {row.items} timed
              </Note>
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
export function CostDetails({ cost, headline, teamWide = false, unknown }: {
  cost: CampaignCost;
  headline: "text-base" | "text-2xl";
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
  return (
    <>
      {cost.value_usd === null ? unknown : (
        <>
          <strong className={headline}>≈ {formatUsd(cost.value_usd)}</strong>{" "}
          {cost.coverage !== "full" && <Coverage coverage={cost.coverage} />}
        </>
      )}
      {line && <Note>{line}</Note>}
      {cost.value_usd !== null && cost.reasons.length > 0 && <Note>{reasonsText(cost.reasons)}</Note>}
      {cost.current_session_only && <Note>current session only: each member's earlier sessions are not read</Note>}
      {teamWide && <Note>team-wide, not split by repository</Note>}
      {cost.unknown_members.map((member, index) => (
        <Note key={`${member.member}-${index}`}>{member.member} unknown: {reasonText(member.reason)}</Note>
      ))}
      {unattributed && (
        <Note>
          Unattributed: {unattributed.value_usd === null ? "unknown cost" : `≈ ${formatUsd(unattributed.value_usd)}`}
          {unattributed.events !== null && ` · ${unattributed.events} usage records`}
          {unattributed.reasons.length > 0 && ` · ${reasonsText(unattributed.reasons)}`}
        </Note>
      )}
    </>
  );
}

/**
 * A window with no ranked stage. An unknown ranking is not a negative result: it never says that no stage qualified
 * (V1 review 489). The largest stage that was observed follows, with `children` for what a surface adds to its line.
 */
export function UnrankedBottleneck({ state, largest, labels, children }: {
  state: HealthBottleneckWindow["state"];
  largest: HealthBottleneckStage | null;
  labels?: ActorLabels;
  children?: ReactNode;
}) {
  return (
    <span className="block space-y-1 wrap-anywhere">
      <strong className="block text-base">{state === "unknown" ? "Ranking unknown" : "None above the thresholds"}</strong>
      {largest && (
        <span className="block text-xs text-muted-foreground">
          {state === "unknown" ? "Largest observed so far" : "Largest so far"}: {bottleneckStageLabel(largest, labels)}{children}
        </span>
      )}
    </span>
  );
}
