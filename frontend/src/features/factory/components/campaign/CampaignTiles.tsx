import type { CampaignCost, CampaignSnapshot, CampaignSuiteGrowth, RepositoryGrowth, SnapshotMetric, SuiteCount, SuiteCountUnit, SuiteGrowthTotal } from "@/types/factory";
import { parseServerTime } from "@/lib/serverTime";
import { formatDuration } from "../../auditSummary";
import { formatUsd } from "./campaignFormat";
import { reasonsText, Unknown } from "./campaignReasons";
import { bandSummary, Coverage, CostDetails, ItemTimeBands, Note } from "./CampaignMeasures";
import { Section } from "./SectionShell";

// #1491 (#1253 piece 2): the five headline tiles of the live campaign page (design section 8). The page only shows
// what the snapshot records. A number that is not recorded reads "unknown" with its reason, never zero.

/** #1571 part 3: a tile is a group with one spoken name, "Merged against scope: 144 of 145, partial". */
function Tile({ name, figure, children, className = "" }: { name: string; figure: string; children: React.ReactNode; className?: string }) {
  return (
    <div role="group" aria-label={`${name}: ${figure}`} className={`min-w-0 space-y-1 rounded-lg border bg-card p-3 ${className}`}>
      <p className="text-xs font-medium text-muted-foreground">{name}</p>
      {children}
    </div>
  );
}

/** What a figure's own sample says about it: a partial one gives how many outcomes are unknown. */
const caveat = (metric: SnapshotMetric) =>
  metric.coverage === "full" ? "" : ` (${metric.coverage}${metric.unknown_count > 0 ? `, ${metric.unknown_count} unknown` : ""})`;

const named = (snapshot: CampaignSnapshot, name: string) => snapshot.metrics.find((metric) => metric.name === name) ?? null;

/**
 * What a tile says aloud: its figure, or "unknown" (never zero), then the coverage of each part that is not full. A part
 * after the first names itself ("time partial"), so the listener knows which number is partial.
 */
const spoken = (figure: string | null, ...parts: [label: string, coverage: string | undefined][]) =>
  figure === null ? "unknown"
    : [figure, ...parts.filter(([, coverage]) => coverage && coverage !== "full").map(([label, coverage]) => `${label} ${coverage}`.trim())].join(", ");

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

function Merged({ snapshot, className }: { snapshot: CampaignSnapshot; className?: string }) {
  const merged = named(snapshot, "merged");
  const scope = named(snapshot, "issues_in_scope");
  const deferred = named(snapshot, "deferred");
  const closed = named(snapshot, "closed_without_delivery");
  const theirs = named(snapshot, "with_another_factory");
  const known = merged?.value != null && scope?.value != null;
  const percent = known && merged.coverage === "full" && scope.coverage === "full" && scope.value! > 0
    ? `${Math.round((merged.value! * 100) / scope.value!)}%` : null;
  const unknown = merged?.unknown_count ?? 0;
  const parts = [
    percent,
    deferred?.value != null ? `${deferred.value} deferred${caveat(deferred)}` : "deferred: unknown",
    closed?.value != null ? `${closed.value} closed without delivery${caveat(closed)}` : "closed without delivery: unknown",
    theirs?.value != null && `${theirs.value} with another factory, not counted${caveat(theirs)}`,
  ].filter(Boolean);
  return (
    <Tile className={className} name="Merged against scope" figure={spoken(merged?.value == null ? null
      : `${merged.value} of ${scope?.value ?? "an unknown scope"}`, ["", merged?.coverage], ["scope", scope?.value == null ? undefined : scope.coverage])}>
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

function ItemTime({ snapshot, className }: { snapshot: CampaignSnapshot; className?: string }) {
  const item = snapshot.item_time;
  const occupied = item?.bands.filter((row) => row.items > 0 || row.timed > 0) ?? [];
  return (
    <Tile className={className} name="Item time, dispatch to merge" figure={spoken(!item || occupied.length === 0 ? null : bandSummary(item), ["", item?.coverage],
      ["some bands", item?.coverage === "full" ? occupied.find((row) => row.coverage !== "full")?.coverage : undefined])}>
      {!item || occupied.length === 0 ? (
        <Unknown reasons={item ? (item.unknown_reasons.length ? item.unknown_reasons : ["no_timed_items"]) : ["snapshot_without_item_time"]} />
      ) : (
        <ItemTimeBands item={item} headline="text-lg" surface="tile" fallbackReasons={item.unknown_reasons} coverageBadge collapse />
      )}
    </Tile>
  );
}

/** The cost headline (#1488) adds a ``cost`` section. Without it the tile reads unknown, with the reason. */
function Cost({ cost, teamWide, className }: { cost: CampaignCost; teamWide: boolean; className?: string }) {
  return (
    <Tile className={className} name="Cost so far (API-equivalent)" figure={spoken(cost.value_usd === null ? null : `about ${formatUsd(cost.value_usd)}`, ["", cost.coverage])}>
      <CostDetails cost={cost} headline="text-2xl" surface="tile" teamWide={teamWide} unknown={<Unknown reasons={cost.reasons} />} />
    </Tile>
  );
}

function Friction({ snapshot, className }: { snapshot: CampaignSnapshot; className?: string }) {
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
      <Tile className={className} name="Hand merges" figure={spoken(hand?.value == null ? null
        : `${hand.value} of ${hand.sample_count} classified pull requests were merged by hand`, ["", hand?.coverage])}>
        {friction === null ? none : (
          <>
            <Count metric={hand} />
            {hand?.value != null && (
              <span className="text-sm text-muted-foreground"> of {hand.sample_count} classified pull requests were merged by hand</span>
            )}
            {hand?.value != null && hand.unknown_count > 0 && <Note>{hand.unknown_count} unknown · {reasonsText(hand.unknown_reasons)}</Note>}
            <Note>merged outside Synth City, by a person or a bot</Note>
          </>
        )}
      </Tile>
      <Tile className={className} name="Waits on a decision" figure={spoken(waits?.value == null ? null
        : `${waits.value} waits, ${seconds?.value == null ? "time unknown" : formatDuration(seconds.value)}`, ["", waits?.coverage],
        ["time", seconds?.value == null ? undefined : seconds.coverage])}>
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

// #1924: the headline CI figures come from the snapshot's suite growth. A figure that is not recorded reads "Unknown", never zero.
const number = new Intl.NumberFormat("en-GB");
const UNIT: Record<SuiteCountUnit, string> = { test_cases: "test cases", test_definitions: "test definitions" };
const SOURCE: Record<SuiteCount["source"], string> = { report: "from test reports", check_output: "from check output", source: "counted from source" };
const sign = (value: number) => (value > 0 ? "+" : value < 0 ? "−" : "");
const signed = (value: number) => `${sign(value)}${number.format(Math.abs(value))}`;
const minutes = (seconds: number | null | undefined) => (seconds == null ? "Unknown" : (seconds / 60).toFixed(1));

/** A repository whose suite list is empty for any reason but "nothing configured": its suites are unknown, not absent. */
const unreadable = (row: RepositoryGrowth) => row.suites.length === 0 && !row.unknown_reasons?.includes("suites_not_configured");
const repositoriesText = (count: number) => `${count} ${count === 1 ? "repository" : "repositories"}`;

/** The sources of one unit's counts: only the same-unit start and end counts of suites that have both, the pairs that make the change. */
function sourcesOf(growth: CampaignSuiteGrowth, unit: SuiteCountUnit): string {
  const sources = new Set<string>();
  for (const row of growth.repositories) {
    for (const { start, end } of row.suites) {
      if (start && end && start.unit === unit && end.unit === unit) { sources.add(SOURCE[start.source]); sources.add(SOURCE[end.source]); }
    }
  }
  return sources.size === 0 ? "source not recorded" : [...sources].join(", ");
}

type Change = { text: string; source: string; unknown: string | null };

/** The campaign tests change in one unit: "+1,662 (+28.9%) test definitions", with the sources of its counts. #2113: when only some
 * suites have both counts, the change is theirs alone: it names them ("−34 (−2.4%) test cases in 1 of 5 suites") and says how many are
 * unknown, so one suite's change never reads as the whole campaign's. */
function change(growth: CampaignSuiteGrowth, total: SuiteGrowthTotal): Change | null {
  if (total.change === null) return null;
  const percent = total.change_percent === null ? "" : ` (${sign(total.change_percent)}${Math.abs(total.change_percent).toFixed(1)}%)`;
  const partial = total.known_suites < total.expected_suites;
  return {
    text: `${signed(total.change)}${percent} ${UNIT[total.unit]}${partial ? ` in ${total.known_suites} of ${total.expected_suites} suites` : ""}`,
    source: sourcesOf(growth, total.unit),
    unknown: partial ? `partial: change unknown for ${total.expected_suites - total.known_suites} of ${total.expected_suites} suites` : null,
  };
}

type CiHeadline = { figure: string; changes: Change[]; slowest: string; partial: string; measured: string | null };

/** The slowest required suite by its CI time in the last two days, with its first two days beside it. "No required suite" only when every
 * repository was read. With a repository that could not be read, the slowest observed suite stays and the note says how many are missing. */
function slowestRequired(growth: CampaignSuiteGrowth): { text: string; partial: string } {
  const missing = growth.repositories.filter(unreadable).length;
  const unread = missing ? ` · ${repositoriesText(missing)} could not be read` : "";
  const required = growth.repositories.flatMap((row) => row.suites.filter((suite) => suite.required));
  if (required.length === 0) return missing ? { text: "Unknown", partial: unread } : { text: "no required suite", partial: "" };
  const timed = required.filter((suite) => suite.last_two_days?.median_seconds != null);
  if (timed.length === 0) return { text: "Unknown", partial: unread };
  const slowest = timed.reduce((a, b) => (b.last_two_days!.median_seconds! > a.last_two_days!.median_seconds! ? b : a));
  return {
    text: `${slowest.name} ${minutes(slowest.first_two_days?.median_seconds)} → ${minutes(slowest.last_two_days!.median_seconds)} min${missing ? " (slowest observed)" : ""}`,
    partial: `${timed.length < required.length ? ` · timed for ${timed.length} of ${required.length} required suites` : ""}${unread}`,
  };
}

/** Null when the snapshot has no suite growth at all, so an older snapshot shows no tile. */
function ciHeadline(growth: CampaignSuiteGrowth | null | undefined): CiHeadline | null {
  if (!growth) return null;
  const changes = growth.size.flatMap((total) => change(growth, total) ?? []);
  const measured = growth.expected_repositories > 1 && growth.repositories_with_counts < growth.expected_repositories
    ? `${growth.repositories_with_counts} of ${growth.expected_repositories} repositories measured` : null;
  const { text: slowest, partial } = slowestRequired(growth);
  const said = changes.length ? changes.map(({ text, source, unknown }) => `${text}, ${source}${unknown ? `, ${unknown}` : ""}`).join("; ") : "Unknown";
  return { figure: `${said}, slowest required suite ${slowest}${partial.replaceAll(" · ", ", ")}${measured ? `, ${measured}` : ""}`, changes, slowest, partial, measured };
}

/** #2114: the first and the last two days are the same period for a campaign of two days or less, so the trend compares a window with itself.
 * A snapshot without usable times keeps the trend note. */
function ranTwoDaysOrLess(snapshot: CampaignSnapshot) {
  if (!snapshot.started_at || !snapshot.as_of) return false;
  const length = parseServerTime(snapshot.as_of).getTime() - parseServerTime(snapshot.started_at).getTime();
  return Number.isFinite(length) && length <= 2 * 24 * 3600 * 1000;
}

/** #1924: the tests change and the slowest required suite's CI time. No tile for a snapshot without suite growth. */
function Tests({ snapshot }: { snapshot: CampaignSnapshot }) {
  const headline = ciHeadline(snapshot.ci?.suite_growth);
  if (!headline) return null;
  return (
    <Tile name="Tests" figure={headline.figure} className="xl:col-span-2">
      {headline.changes.length === 0 ? <Unknown reasons={["suite_counts_not_recorded"]} /> : headline.changes.map(({ text, source, unknown }) => (
        <div key={text}>
          <p className="wrap-anywhere"><span className="text-sm font-semibold">{text}</span> <span className="text-xs text-muted-foreground">· {source}</span></p>
          {unknown && <Note>{unknown}</Note>}
        </div>
      ))}
      <Note>slowest required suite: {headline.slowest}</Note>
      <Note>{ranTwoDaysOrLess(snapshot)
        ? "The campaign ran two days or less, so the first and last two days are the same period."
        : "median CI time of job runs, first two days → last two days"}</Note>
      {headline.partial && <Note>{headline.partial.replace(/^ · /, "")}</Note>}
      {headline.measured && <Note>{headline.measured}</Note>}
    </Tile>
  );
}

/** ``hideTitle``: the Overview tab already names the section. A pinned snapshot has no tabs and keeps the heading in view. */
export function CampaignTiles({ snapshot, teamWide = false, hideTitle = false }: { snapshot: CampaignSnapshot; teamWide?: boolean; hideTitle?: boolean }) {
  const cost = snapshot.cost ?? { value_usd: null, coverage: "unavailable" as const, members_total: null, members_known: null,
    unknown_members: [], prices_as_of: null, reasons: ["cost_not_recorded"] };
  const tall = snapshot.ci?.suite_growth ? "xl:row-span-2" : "";
  // Below xl the Tests tile sits beside the tall Cost tile (it fits in the space under it) and the two Friction tiles follow it.
  const after = snapshot.ci?.suite_growth ? "order-1 xl:order-none" : "";
  return (
    <Section id="campaign-overview" title="Overview" surface="bare" hideTitle={hideTitle}>
      {/* #1924: the Tests tile sits under Hand merges and Waits (two columns wide), and the three taller tiles span both rows, so the
          row keeps its height and the Size heading stays in the first screen. Without suite growth the grid is as before. */}
      <div role="group" aria-label="Headline" className="grid grid-cols-2 gap-3 xl:grid-cols-5">
        <Merged snapshot={snapshot} className={tall} />
        <ItemTime snapshot={snapshot} className={tall} />
        <Cost cost={cost} teamWide={teamWide} className={tall} />
        <Friction snapshot={snapshot} className={after} />
        <Tests snapshot={snapshot} />
      </div>
    </Section>
  );
}
