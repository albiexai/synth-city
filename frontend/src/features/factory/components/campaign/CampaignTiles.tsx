import type { CampaignCost, CampaignSnapshot, SnapshotMetric } from "@/types/factory";
import { formatDuration } from "../../auditSummary";
import { reasonsText, Unknown } from "./campaignReasons";
import { Coverage, CostDetails, ItemTimeBands, Note } from "./CampaignMeasures";
import { Section } from "./SectionShell";

// #1491 (#1253 piece 2): the five headline tiles of the live campaign page (design section 8). The page only shows
// what the snapshot records. A number that is not recorded reads "unknown" with its reason, never zero.

function Tile({ name, children }: { name: string; children: React.ReactNode }) {
  return (
    <div className="min-w-0 space-y-1 rounded-lg border bg-card p-3">
      <p className="text-xs font-medium text-muted-foreground">{name}</p>
      {children}
    </div>
  );
}

/** What a figure's own sample says about it: a partial one gives how many outcomes are unknown. */
const caveat = (metric: SnapshotMetric) =>
  metric.coverage === "full" ? "" : ` (${metric.coverage}${metric.unknown_count > 0 ? `, ${metric.unknown_count} unknown` : ""})`;

const named = (snapshot: CampaignSnapshot, name: string) => snapshot.metrics.find((metric) => metric.name === name) ?? null;

/** A recorded count with its unknown outcomes: a partial count says how many are unknown. */
const Count = ({ metric }: { metric: SnapshotMetric | null }) =>
  metric === null || metric.value === null ? (
    <Unknown reasons={metric?.unknown_reasons ?? []} />
  ) : (
    <>
      <strong className="text-2xl">{metric.value}</strong>
      {metric.coverage !== "full" && <> <Coverage coverage={metric.coverage} /></>}
    </>
  );

function Merged({ snapshot }: { snapshot: CampaignSnapshot }) {
  const merged = named(snapshot, "merged");
  const scope = named(snapshot, "issues_in_scope");
  const deferred = named(snapshot, "deferred");
  const closed = named(snapshot, "closed_without_delivery");
  const known = merged?.value != null && scope?.value != null;
  const percent = known && merged.coverage === "full" && scope.coverage === "full" && scope.value! > 0
    ? `${Math.round((merged.value! * 100) / scope.value!)}%` : null;
  const unknown = merged?.unknown_count ?? 0;
  const parts = [
    percent,
    deferred?.value != null ? `${deferred.value} deferred${caveat(deferred)}` : "deferred: unknown",
    closed?.value != null ? `${closed.value} closed without delivery${caveat(closed)}` : "closed without delivery: unknown",
  ].filter(Boolean);
  return (
    <Tile name="Merged against scope">
      <Count metric={merged} />
      {merged?.value != null && (
        <span className="text-sm text-muted-foreground"> {scope?.value != null ? `of ${scope.value}` : "of an unknown scope"}</span>
      )}
      {merged?.value != null && unknown > 0 && <Note>{unknown} unknown · {reasonsText(merged.unknown_reasons)}</Note>}
      {merged?.value != null && scope?.value == null && <Note>scope: unknown · {reasonsText(scope?.unknown_reasons ?? [])}</Note>}
      <Note>{parts.join(" · ")}</Note>
    </Tile>
  );
}

function ItemTime({ snapshot }: { snapshot: CampaignSnapshot }) {
  const item = snapshot.item_time;
  const occupied = item?.bands.filter((row) => row.items > 0 || row.timed > 0) ?? [];
  return (
    <Tile name="Item time, dispatch to merge">
      {!item || occupied.length === 0 ? (
        <Unknown reasons={item ? (item.unknown_reasons.length ? item.unknown_reasons : ["no_timed_items"]) : ["snapshot_without_item_time"]} />
      ) : (
        <ItemTimeBands item={item} headline="text-lg" surface="tile" fallbackReasons={item.unknown_reasons} coverageBadge />
      )}
    </Tile>
  );
}

/** The cost headline (#1488) adds a ``cost`` section. Without it the tile reads unknown, with the reason. */
function Cost({ cost, teamWide }: { cost: CampaignCost; teamWide: boolean }) {
  return (
    <Tile name="Cost so far (API-equivalent)">
      <CostDetails cost={cost} headline="text-2xl" surface="tile" teamWide={teamWide} unknown={<Unknown reasons={cost.reasons} />} />
    </Tile>
  );
}

function Friction({ snapshot }: { snapshot: CampaignSnapshot }) {
  const friction = snapshot.friction;
  const none = <Unknown reasons={["snapshot_without_friction"]} />;
  const hand = friction?.hand_merges ?? null;
  const waits = friction?.decision_waits ?? null;
  const seconds = friction?.decision_wait_seconds ?? null;
  const middle = friction?.decision_wait_median_seconds ?? null;
  const longest = friction?.decision_wait_longest_seconds ?? null;
  const spread = (sample: SnapshotMetric | null) => (sample?.value == null ? "unknown" : formatDuration(sample.value));
  return (
    <>
      <Tile name="Hand merges">
        {friction === null ? none : (
          <>
            <Count metric={hand} />
            {hand?.value != null && (
              <span className="text-sm text-muted-foreground"> of {hand.sample_count} pull requests classified</span>
            )}
            {hand?.value != null && hand.unknown_count > 0 && <Note>{hand.unknown_count} unknown · {reasonsText(hand.unknown_reasons)}</Note>}
            <Note>merged outside Synth City, by a person or a bot</Note>
          </>
        )}
      </Tile>
      <Tile name="Waits on a decision">
        {friction === null ? none : (
          <>
            <Count metric={waits} />
            {waits?.value != null && seconds?.value != null && (
              <span className="text-sm text-muted-foreground"> {formatDuration(seconds.value)}{caveat(seconds)}</span>
            )}
            {waits?.value != null && seconds?.value == null && (
              <Note>time <em>unknown</em> · {reasonsText(seconds?.unknown_reasons ?? [])}</Note>
            )}
            {waits?.value != null && (middle !== null || longest !== null) && (
              <Note>median {spread(middle)} · longest {spread(longest)}</Note>
            )}
            {waits?.value != null && seconds?.value != null && seconds.coverage !== "full" && (
              <Note>time: {reasonsText(seconds.unknown_reasons)}</Note>
            )}
          </>
        )}
      </Tile>
    </>
  );
}

export function CampaignTiles({ snapshot, teamWide = false }: { snapshot: CampaignSnapshot; teamWide?: boolean }) {
  const cost = snapshot.cost ?? { value_usd: null, coverage: "unavailable" as const, members_total: null, members_known: null,
    unknown_members: [], prices_as_of: null, reasons: ["cost_not_recorded"] };
  return (
    <Section id="campaign-overview" title="Overview" surface="bare">
      <div role="group" aria-label="Headline" className="grid grid-cols-2 gap-3 xl:grid-cols-5">
        <Merged snapshot={snapshot} />
        <ItemTime snapshot={snapshot} />
        <Cost cost={cost} teamWide={teamWide} />
        <Friction snapshot={snapshot} />
      </div>
    </Section>
  );
}
