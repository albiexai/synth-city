import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { Bar, BarChart, CartesianGrid, ReferenceArea, ReferenceLine, XAxis, YAxis } from "recharts";
import { Button } from "@/components/ui/button";
import { ChartContainer } from "@/components/ui/chart";
import { parseServerTime } from "@/lib/serverTime";
import type {
  CampaignSnapshot, SnapshotFieldChange, SnapshotFieldValue, SnapshotFlow, CampaignSuiteGrowth, SnapshotMarkerShareSide, SnapshotMarkerSide,
  SnapshotMarkerStage, SnapshotMarkerStageSide, SnapshotPausedSpan, SnapshotQueueMeasure, SnapshotQueueSplit,
} from "@/types/factory";
import { formatDuration } from "../../auditSummary";
import { anchor } from "../styles";
import { Coverage } from "./CampaignMeasures";
import { reasonsText, Unknown } from "./campaignReasons";
import { formatCampaignTime } from "./campaignFormat";
import { Section } from "./SectionShell";
import { DailyTrend } from "./CampaignSuiteTrend";

const DAY_MS = 24 * 60 * 60 * 1000;
const WEEK_MS = 7 * DAY_MS;
// #1565 audit F1: a campaign shorter than three weeks is counted per day, a longer one per week.
const DAILY_UNDER_MS = 21 * DAY_MS;
const dateLabel = (time: number) => new Intl.DateTimeFormat(undefined, {
  day: "numeric", month: "short", timeZone: "UTC",
}).format(time);
const chartConfig = { merges: { label: "Merges", color: "hsl(var(--chart-1))" } };
type Bucket = { key: string; start: number; midpoint: number; merges: number; partial: boolean };

/** The buckets the chart draws: per UTC day for a campaign under three weeks when the snapshot counts days (v14 and
 * later), per UTC ISO week otherwise. */
function buckets(flow: SnapshotFlow, startedAt: string, asOf: string) {
  const length = parseServerTime(asOf).getTime() - parseServerTime(startedAt).getTime();
  const daily = (flow.days?.length ?? 0) > 0 && length < DAILY_UNDER_MS;
  const width = daily ? DAY_MS : WEEK_MS;
  const rows: Bucket[] = daily
    ? (flow.days ?? []).map(({ day, merges, partial }) => ({ key: day, start: Date.parse(day), midpoint: Date.parse(day) + width / 2, merges, partial }))
    : flow.weeks.map(({ week_start, merges, partial }) => ({ key: week_start, start: Date.parse(week_start), midpoint: Date.parse(week_start) + width / 2, merges, partial }));
  return { daily, width, rows, name: daily ? "Daily" : "Weekly", unit: daily ? "day" : "week" };
}

/** #2037: the page keeps the tabs that are not shown mounted and hidden, and a chart in one has no size, so recharts warns of
 * a width(0) and height(0). The chart mounts when its box has a width and leaves when the box has none. */
function SizedChart({ children }: { children: ReactNode }) {
  const box = useRef<HTMLDivElement>(null);
  const [sized, setSized] = useState(false);
  useEffect(() => {
    const node = box.current;
    if (!node) return;
    const measure = () => setSized(node.clientWidth > 0);
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(node);
    return () => observer.disconnect();
  }, []);
  return <div ref={box} className="h-44 w-full">{sized && children}</div>;
}

function Throughput({ flow, startedAt, asOf, suiteGrowth }: { flow: SnapshotFlow; startedAt: string; asOf: string; suiteGrowth?: CampaignSuiteGrowth | null }) {
  const { width, rows, name, unit } = buckets(flow, startedAt, asOf);
  if (flow.coverage === "unavailable" || rows.length === 0) {
    // The suite measurements do not depend on the merge counts, so the trend stays reachable.
    return <><p className="text-sm text-muted-foreground">{name} merges are unknown.</p><DailyTrend growth={suiteGrowth} /></>;
  }
  const start = rows[0].start;
  const end = rows[rows.length - 1].start + width;
  return (
    <>
      <figure aria-label={`${name} merges with configuration change markers`}>
        <SizedChart><ChartContainer config={chartConfig} className="aspect-auto h-44 w-full">
          <BarChart data={rows} accessibilityLayer>
            <CartesianGrid vertical={false} />
            <XAxis type="number" dataKey="midpoint" domain={[start, end]} allowDataOverflow
              ticks={rows.map((row) => row.midpoint)} tickFormatter={(time) => dateLabel(time - width / 2)} />
            <YAxis allowDecimals={false} width={36} domain={[0, (max: number) => Math.max(1, max)]} />
            <Bar dataKey="merges" fill="var(--color-merges)" isAnimationActive={false} maxBarSize={40} />
            {flow.markers.map(({ at, source, fields }) => (
              <ReferenceLine key={`${at}-${source}-${fields.join()}`} x={parseServerTime(at).getTime()}
                stroke="hsl(var(--chart-4))" strokeWidth={2} strokeDasharray="4 3" />
            ))}
            {(flow.paused ?? []).map(({ field, start, end }) => (
              <ReferenceArea key={`${field}-${start}`} x1={parseServerTime(start).getTime()} x2={parseServerTime(end ?? asOf).getTime()}
                fill="hsl(var(--muted-foreground))" fillOpacity={0.15} ifOverflow="hidden" />
            ))}
          </BarChart>
        </ChartContainer></SizedChart>
        {(flow.markers.length > 0 || (flow.paused ?? []).length > 0) && (
          <figcaption className="text-xs text-muted-foreground">
            {[flow.markers.length > 0 && "Dashed lines mark configuration changes.",
              (flow.paused ?? []).length > 0 && "Shaded spans mark when the team was paused."].filter(Boolean).join(" ")}
          </figcaption>
        )}
      </figure>
      <details className="text-sm">
        <summary className="w-fit cursor-pointer">{name} merge counts{suiteGrowth?.daily?.length ? ", test suites" : ""}</summary>
        <ul className="mt-1 grid gap-1 sm:grid-cols-2">
          {rows.map((row) => (
            <li key={row.key}>
              {dateLabel(row.start)} · {row.merges} observed {row.merges === 1 ? "merge" : "merges"}
              {row.partial && ` · partial ${unit}`}
            </li>
          ))}
        </ul>
        {/* #1924: the daily test suite trend sits inside this closed details, so Analysis gets no longer. */}
        <DailyTrend growth={suiteGrowth} />
      </details>
    </>
  );
}

function Comparison({ label, side }: { label: string; side: SnapshotMarkerSide }) {
  return (
    <div>
      <dt className="font-medium">{label}</dt>
      <dd>{side.median_seconds === null ? "Unknown" : formatDuration(side.median_seconds)} · n = {side.items}</dd>
      {side.small_sample && <dd className="text-muted-foreground">Small sample</dd>}
    </div>
  );
}

type Marker = SnapshotFlow["markers"][number];
const markerKey = ({ at, source, fields }: Marker) => `${at}-${source}-${fields.join()}`;
const fieldName = (field: string) => `${field.charAt(0).toUpperCase()}${field.slice(1).replaceAll("_", " ")}`;
// #2037: what an unset (null) setting means. A scope setting with a fixed default in the code reads as that value, marked as
// the default: DEFAULT_PLAN_ESTIMATE_MINUTES, every continuable escalation reason (CONTINUABLE_ESCALATIONS) and
// DEFAULT_HEAD_VERIFIER_ROLES in the backend. A team work setting, and the Supervisor grace, are unset when they inherit
// the installation's configuration (app/config.py, which the environment can override) or a value worked out at the time.
// The audit records the unset value and not what it was, so these read "unknown (not set)", never "none".
const SCOPE_DEFAULTS: Record<string, SnapshotFieldValue> = {
  max_plan_estimate_minutes: 60,
  continuation_allowed_reasons: [
    "retry_count_exhausted", "plan_blocked", "owner_idle_timeout", "owner_offline", "leader_offline", "leader_ack_timeout",
    "continuation_revision_exhausted", "amendment_budget_exhausted", "integration_update_conflict",
  ],
  verifier_roles: ["verifier"],
};
const UNSET_UNKNOWN = new Set([
  "mail_request_unanswered_seconds", "github_team_idle_timeout_seconds", "github_publish_summaries_enabled",
  "github_owner_idle_timeout_seconds", "github_nudge_grace_seconds", "wake_followup_enabled", "wake_followup_delay_seconds",
  "supervisor_grace_seconds",
]);
const text = (recorded: SnapshotFieldValue) => {
  if (recorded === null || (Array.isArray(recorded) && recorded.length === 0)) return "none";
  if (typeof recorded === "boolean") return recorded ? "on" : "off";
  return Array.isArray(recorded) ? recorded.join(", ") : String(recorded);
};
const value = (recorded: SnapshotFieldValue, field?: string) => {
  if (recorded !== null || field === undefined) return text(recorded);
  if (field in SCOPE_DEFAULTS) return `${text(SCOPE_DEFAULTS[field])} (default)`;
  return UNSET_UNKNOWN.has(field) ? "unknown (not set)" : text(recorded);
};
/** "Max concurrent dispatched: 4 → 3". A snapshot from before the values were carried names only the field. */
const changeText = (field: string, change?: SnapshotFieldChange) =>
  change === undefined ? fieldName(field)
    : `${fieldName(field)}: ${change.recorded ? `${value(change.before, field)} → ${value(change.after, field)}` : "value not recorded"}`;

// #1570: the ranked stages a marker compares. Every stage stays in the snapshot; a marker shows the ones that moved past
// the threshold or that the changed setting is about.
const STAGE_NAMES: Record<string, string> = {
  review: "Review", required_check: "Required checks", decision: "Decisions", rework: "Rework",
};
const NO_ITEM: Record<string, string> = {
  no_item_merged_before: "no item merged before", no_item_dispatched_and_merged_since: "no item dispatched and merged since",
};

/** A side as recorded: its value (observed from an incomplete sample under partial coverage, which can move either way:
 * V1 review 6149310325), no item, or not recorded with why; never 0. */
function sideText(value: string | null, side: SnapshotMarkerStageSide | SnapshotMarkerShareSide) {
  if (value !== null) return side.coverage === "partial" ? `${value} (observed, partial coverage)` : value;
  const reasons = side.unknown_reasons ?? [];
  const empty = reasons.find((reason) => reason in NO_ITEM);
  return empty ? NO_ITEM[empty] : `not recorded (${reasonsText(reasons)})`;
}

/** "Review · median 30 min → 10 min (n 2 → 2)"; one "not recorded" when neither side has a value, with its counts kept
 * (V1 review 6149310325): "Rework · not recorded (stage not recorded) · n 0 → 0". */
function compared(name: string, before: string, after: string, items: [number, number], measure = "") {
  if (before === after && before.startsWith("not recorded")) return `${name} · ${before} · n ${items[0]} → ${items[1]}`;
  return `${name} · ${measure}${before} → ${after} (n ${items[0]} → ${items[1]})`;
}

// V1 review 6149310325: a frozen older snapshot reads back with stages [] and ci_share null; only entries make it v19
const hasStages = (marker: Marker) => (marker.stages?.length ?? 0) > 0 || marker.ci_share != null;

/** v19 (#1883): the time, the item time and its exclusions on one line, so the stage waits fit the Analysis length target
 * (#1848). */
function ItemTimeLine({ marker }: { marker: Marker }) {
  const { at, before, after, straddling, unknown } = marker;
  const side = (value: SnapshotMarkerSide) => (value.median_seconds === null ? "unknown" : formatDuration(value.median_seconds));
  const small = before.small_sample || after.small_sample ? " · small sample" : "";
  return (
    <p className="wrap-anywhere">
      <span className="text-xs text-muted-foreground">{formatCampaignTime(at)} · </span>
      Item time · median {side(before)} → {after.items === 0 ? "no item dispatched and merged since" : side(after)} (n {before.items} → {after.items}){small}
      <span className="text-xs text-muted-foreground"> · excluded {straddling} across the change and {unknown} with unknown time</span>
    </p>
  );
}

const markerStageName = (stage: string) => STAGE_NAMES[stage] ?? fieldName(stage);

function stageComparison({ stage, before, after }: SnapshotMarkerStage) {
  const duration = (side: SnapshotMarkerStageSide) =>
    sideText(side.median_seconds === null ? null : formatDuration(side.median_seconds), side);
  return compared(markerStageName(stage), duration(before), duration(after), [before.items, after.items], "median ");
}

function shareComparison({ before, after }: NonNullable<Marker["ci_share"]>) {
  const percent = (side: SnapshotMarkerShareSide) =>
    sideText(side.share === null ? null : `${Math.round(side.share * 100)}%`, side);
  return compared("CI share", percent(before), percent(after), [before.items, after.items]);
}

function MarkerStages({ marker }: { marker: Marker }) {
  const shown = (marker.stages ?? []).filter((stage) => stage.shown);
  const share = marker.ci_share;
  const count = shown.length + (share ? 1 : 0);
  if (!count) return null;
  return (
    <details className="text-xs">
      <summary className="cursor-pointer">Stage waits and CI share ({count})</summary>
      <ul aria-label="Stage waits and CI share" className="mt-1 space-y-0.5 wrap-anywhere">
        {shown.map((stage) => <li key={stage.stage}>{stageComparison(stage)}</li>)}
        {share && <li>{shareComparison(share)}</li>}
      </ul>
    </details>
  );
}

// #1570: what a marker cannot show yet, said beside the comparison
const LIMITS: Record<string, string> = {
  required_check_changes_not_marker_sources: "Required-check changes are not recorded as change markers yet.",
  decision_waits_share_pause_overlap: "A decision wait shares any overlap with a pause.",
};

function markerEvidence(marker: Marker, disclosures: string[]) {
  const stages = marker.stages ?? [];
  const share = marker.ci_share;
  const mapped = stages.filter((stage) => stage.mapped).map((stage) => markerStageName(stage.stage));
  return [
    `Change · ${formatCampaignTime(marker.at)}`,
    ...marker.fields.map((field) => changeText(field, marker.changes?.find((change) => change.field === field))),
    ...stages.map((stage) => `${stageComparison(stage)} · coverage ${stage.before.coverage} → ${stage.after.coverage}`),
    share ? `${shareComparison(share)} · coverage ${share.before.coverage} → ${share.after.coverage}` : "CI share · not recorded",
    `Mapped stage · ${mapped.length ? mapped.join(", ") : "not recorded"}`,
    ...disclosures,
  ].join("\n");
}

function CopyMarkerEvidence({ marker, disclosures }: { marker: Marker; disclosures: string[] }) {
  const [result, setResult] = useState<"Copied" | "Could not copy" | null>(null);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(markerEvidence(marker, disclosures));
      setResult("Copied");
    } catch {
      setResult("Could not copy");
    }
  };
  return (
    <div className="flex shrink-0 items-center gap-1">
      <Button type="button" variant="link" size="sm" className="h-5 px-1 leading-5" onClick={() => void copy()}>
        Copy evidence
      </Button>
      {result && <span role="status" className="text-xs text-muted-foreground">{result}</span>}
    </div>
  );
}

export function CampaignChangeComparisons({ markers, disclosures }: { markers: Marker[]; disclosures?: string[] }) {
  return markers.map((marker) => {
    const { at, fields, changes, before, after, straddling, unknown } = marker;
    return (
      <li key={markerKey(marker)} className="space-y-2 border-t pt-3 text-sm">
        <div className="flex items-start gap-2">
          <h5 className="min-w-0 flex-1 font-medium wrap-anywhere">
            {fields.map((field) => (
              <span key={field} className="block">{changeText(field, changes?.find((change) => change.field === field))}</span>
            ))}
          </h5>
          {disclosures && <CopyMarkerEvidence marker={marker} disclosures={disclosures} />}
        </div>
        {hasStages(marker) ? (
          <>
            <ItemTimeLine marker={marker} />
            <MarkerStages marker={marker} />
          </>
        ) : (
          <>
            <p className="text-xs text-muted-foreground">{formatCampaignTime(at)} · Median item time</p>
            <dl className="grid grid-cols-2 gap-2">
              <Comparison label="Before" side={before} />
              {after.items === 0 ? (
                <div>
                  <dt className="font-medium">After</dt>
                  <dd className="text-muted-foreground">No item dispatched and merged since</dd>
                </div>
              ) : <Comparison label="After" side={after} />}
            </dl>
            <p className="text-xs text-muted-foreground">Excluded {straddling} across the change and {unknown} with unknown time.</p>
          </>
        )}
      </li>
    );
  });
}

// #1854: the queue before dispatch and its split (#1852). A recorded zero reads "0 min", never "under 1 min"; unknown time
// has its own plain row, never styled as either side of the limit.
const queueTime = (seconds: number | null) =>
  seconds === null ? "unknown" : seconds === 0 ? "0 min" : formatDuration(seconds);
const SPLIT_ROWS: [keyof Omit<SnapshotQueueSplit, "unknown_reasons">, string][] = [
  ["at_limit_seconds", "At the dispatch limit"], ["below_limit_seconds", "Below the limit (a builder was free)"],
  ["paused_seconds", "Paused"],
];

function QueuedBeforeDispatch({ queued }: { queued: SnapshotQueueMeasure }) {
  const { split } = queued;
  return (
    <details className="text-sm">
      <summary className="cursor-pointer wrap-anywhere">
        Queued before dispatch · median {queueTime(queued.median_seconds)} · p85 {queueTime(queued.p85_seconds)} · n {queued.items}
        {queued.small_sample ? " · small sample" : ""} · outside item time
      </summary>
      <div className="mt-1 space-y-1 text-xs">
        <p>
          {queued.open} still queued at the snapshot, not in the median · {queued.unknown} with unknown queue time ·{" "}
          <Coverage coverage={queued.coverage} /> coverage
        </p>
        {queued.unknown_reasons.length > 0 && <p className="text-muted-foreground wrap-anywhere">{reasonsText(queued.unknown_reasons)}</p>}
        {queued.basis && <p className="text-muted-foreground">Measured {queued.basis}.</p>}
        {split && (
          <ul aria-label="Queue split" className="space-y-0.5">
            {SPLIT_ROWS.map(([key, label]) => <li key={key}>{label} · {queueTime(split[key])}</li>)}
            <li className="text-muted-foreground wrap-anywhere">
              Unknown · {queueTime(split.unknown_seconds)}
              {split.unknown_reasons.length > 0 && <> ({reasonsText(split.unknown_reasons)})</>}
            </li>
          </ul>
        )}
      </div>
    </details>
  );
}

const PAUSED: Record<string, string> = { autonomy_enabled: "autonomy off", max_concurrent_dispatched: "dispatch limit 0" };

function PausedSpans({ spans, asOf }: { spans: SnapshotPausedSpan[]; asOf: string }) {
  return (
    <ul aria-label="Paused" className="space-y-1 text-sm">
      {spans.map(({ field, start, end }) => (
        <li key={`${field}-${start}`} className="border-t border-dashed pt-2 wrap-anywhere">
          Paused · {PAUSED[field] ?? field.replaceAll("_", " ")} · {end === null
            ? <>since {formatCampaignTime(start, { seconds: true })} · still paused at the snapshot ({formatDuration((parseServerTime(asOf).getTime() - parseServerTime(start).getTime()) / 1000)})</>
            : <>{formatCampaignTime(start, { seconds: true })} to {formatCampaignTime(end, { seconds: true })} · {formatDuration((parseServerTime(end).getTime() - parseServerTime(start).getTime()) / 1000)}</>}
        </li>
      ))}
    </ul>
  );
}

/** A side under the small-sample threshold, or with no item, says little: such a change waits behind Show all. */
const small = (side: SnapshotMarkerSide) => side.small_sample || side.items === 0;
/** The list starts with this many changes (#1848). Show all opens the rest. */
const SHOWN = 3;

function Changes({ markers, disclosures }: { markers: Marker[]; disclosures: string[] }) {
  const [all, setAll] = useState(false);
  const listId = useId();
  const listed = markers.filter((marker) => !small(marker.before) && !small(marker.after));
  const first = listed.slice(0, SHOWN);
  const shown = all ? markers : first;
  const hidden = markers.length - first.length;
  const smallOnes = markers.length - listed.length;
  const overflow = listed.length - first.length;
  const why = overflow === 0
    ? `${hidden} ${hidden === 1 ? "change" : "changes"} with fewer than 5 items on a side ${hidden === 1 ? "is" : "are"} hidden.`
    : smallOnes === 0 ? `${hidden} more ${hidden === 1 ? "change is" : "changes are"} hidden.`
      : `${hidden} changes are hidden, ${smallOnes} of them with fewer than 5 items on a side.`;
  // The control sits above the list: the list grows and shrinks below it, so a focused button stays where it is (#1848).
  return (
    <>
      {hidden > 0 && (
        <div className="flex flex-wrap items-center gap-2 text-sm text-muted-foreground">
          {!all && <span>{why}</span>}
          <Button variant="outline" size="sm" className="min-h-11" aria-expanded={all} aria-controls={listId} onClick={() => setAll((value) => !value)}>
            {all ? "Show fewer" : markers.length === 1 ? "Show the change" : `Show all ${markers.length} changes`}
          </Button>
        </div>
      )}
      {shown.length > 0 && <ul id={listId} aria-label="Changes" className="space-y-2"><CampaignChangeComparisons markers={shown} disclosures={disclosures} /></ul>}
    </>
  );
}

export function CampaignFlow({ snapshot, teamId }: { snapshot: CampaignSnapshot; teamId?: number }) {
  const { flow } = snapshot;
  const disclosures = (flow?.marker_limits ?? []).map((limit) => LIMITS[limit] ?? fieldName(limit));
  const audit = teamId === undefined ? null : new URLSearchParams({
    campaignTeam: String(teamId), campaignFrom: snapshot.started_at, campaignTo: snapshot.as_of,
  });
  return (
    <Section id="campaign-flow" title="Flow">
      {flow == null ? <><p className="text-sm"><Unknown reasons={["snapshot_without_flow"]} /></p><DailyTrend growth={snapshot.ci?.suite_growth} /></> : (
        <>
          <div className="flex flex-wrap items-baseline justify-between gap-x-3 text-sm">
            <p>{flow.coverage === "unavailable" ? "Unknown" : `${flow.merges} observed merges`} · <Coverage coverage={flow.coverage} /> coverage</p>
            {audit && <Link className={anchor} to={`/insights/audit?${audit}#events`}>Audit log for configuration changes</Link>}
          </div>
          {flow.unknown_merges > 0 && (
            <p className="text-sm text-muted-foreground">
              {flow.unknown_merges} {flow.unknown_merges === 1 ? "merge" : "merges"} without a recorded week.
            </p>
          )}
          {flow.unknown_reasons.length > 0 && (
            <p className="text-sm text-muted-foreground wrap-anywhere">{reasonsText(flow.unknown_reasons)}</p>
          )}
          <Throughput flow={flow} startedAt={snapshot.started_at} asOf={snapshot.as_of} suiteGrowth={snapshot.ci?.suite_growth} />
          {flow.queued && <QueuedBeforeDispatch queued={flow.queued} />}
          <h4 className="text-sm font-semibold">Before and after each change</h4>
          {flow.marker_coverage !== "full" && <p className="text-sm text-muted-foreground">Change marker coverage is {flow.marker_coverage}.</p>}
          {disclosures.length > 0 && <p className="text-xs text-muted-foreground">{disclosures.join(" ")}</p>}
          {flow.markers.length === 0 && <p className="text-sm text-muted-foreground">No configuration changes recorded.</p>}
          <Changes markers={flow.markers} disclosures={disclosures} />
          {(flow.paused ?? []).length > 0 && <PausedSpans spans={flow.paused ?? []} asOf={snapshot.as_of} />}
        </>
      )}
    </Section>
  );
}
