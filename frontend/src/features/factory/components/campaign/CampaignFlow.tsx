import { useState } from "react";
import { Link } from "react-router-dom";
import { Bar, BarChart, CartesianGrid, ReferenceArea, ReferenceLine, XAxis, YAxis } from "recharts";
import { Button } from "@/components/ui/button";
import { ChartContainer } from "@/components/ui/chart";
import { formatServerTime, parseServerTime } from "@/lib/serverTime";
import type {
  CampaignSnapshot, SnapshotFieldChange, SnapshotFieldValue, SnapshotFlow, SnapshotMarkerSide, SnapshotPausedSpan,
} from "@/types/factory";
import { formatDuration } from "../../auditSummary";
import { anchor, panel } from "../styles";

const WEEK_MS = 7 * 24 * 60 * 60 * 1000;
const weekLabel = (time: number) => new Intl.DateTimeFormat(undefined, {
  day: "numeric", month: "short", timeZone: "UTC",
}).format(time);
const chartConfig = { merges: { label: "Merges", color: "hsl(var(--chart-1))" } };

function Throughput({ flow, asOf }: { flow: SnapshotFlow; asOf: string }) {
  const weeks = flow.weeks.map((week) => ({ ...week, midpoint: Date.parse(week.week_start) + WEEK_MS / 2 }));
  if (flow.coverage === "unavailable" || weeks.length === 0) {
    return <p className="text-sm text-muted-foreground">Weekly merges are unknown.</p>;
  }
  const start = weeks[0].midpoint - WEEK_MS / 2;
  const end = weeks[weeks.length - 1].midpoint + WEEK_MS / 2;
  return (
    <>
      <figure aria-label="Weekly merges with configuration change markers">
        <ChartContainer config={chartConfig} className="aspect-auto h-44 w-full">
          <BarChart data={weeks} accessibilityLayer>
            <CartesianGrid vertical={false} />
            <XAxis type="number" dataKey="midpoint" domain={[start, end]} allowDataOverflow
              ticks={weeks.map((week) => week.midpoint)} tickFormatter={(time) => weekLabel(time - WEEK_MS / 2)} />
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
        </ChartContainer>
        {(flow.markers.length > 0 || (flow.paused ?? []).length > 0) && (
          <figcaption className="text-xs text-muted-foreground">
            {[flow.markers.length > 0 && "Dashed lines mark configuration changes.",
              (flow.paused ?? []).length > 0 && "Shaded spans mark when the team was paused."].filter(Boolean).join(" ")}
          </figcaption>
        )}
      </figure>
      <details className="text-sm">
        <summary className="w-fit cursor-pointer">Weekly merge counts</summary>
        <ul className="mt-1 grid gap-1 sm:grid-cols-2">
          {weeks.map((week) => (
            <li key={week.week_start}>
              {weekLabel(Date.parse(week.week_start))} · {week.merges} observed {week.merges === 1 ? "merge" : "merges"}
              {week.partial && " · partial week"}
            </li>
          ))}
        </ul>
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
const value = (recorded: SnapshotFieldValue) => {
  if (recorded === null || (Array.isArray(recorded) && recorded.length === 0)) return "none";
  if (typeof recorded === "boolean") return recorded ? "on" : "off";
  return Array.isArray(recorded) ? recorded.join(", ") : String(recorded);
};
/** "Max concurrent dispatched: 4 → 3". A snapshot from before the values were carried names only the field. */
const changeText = (field: string, change?: SnapshotFieldChange) =>
  change === undefined ? fieldName(field)
    : `${fieldName(field)}: ${change.recorded ? `${value(change.before)} → ${value(change.after)}` : "value not recorded"}`;

export function CampaignChangeComparisons({ markers }: { markers: Marker[] }) {
  return markers.map((marker) => {
    const { at, fields, changes, before, after, straddling, unknown } = marker;
    return (
      <li key={markerKey(marker)} className="space-y-2 rounded border p-3 text-sm">
        <h6 className="font-medium wrap-anywhere">
          {fields.map((field) => (
            <span key={field} className="block">{changeText(field, changes?.find((change) => change.field === field))}</span>
          ))}
        </h6>
        <p className="text-xs text-muted-foreground">{formatServerTime(at)} · Median item time</p>
        <dl className="grid grid-cols-2 gap-2">
          <Comparison label="Before" side={before} />
          {after.items === 0 ? (
            <div>
              <dt className="font-medium">After</dt>
              <dd className="text-muted-foreground">No item dispatched since</dd>
            </div>
          ) : <Comparison label="After" side={after} />}
        </dl>
        <p className="text-xs text-muted-foreground">Excluded {straddling} across the change and {unknown} with unknown time.</p>
      </li>
    );
  });
}

const PAUSED: Record<string, string> = { autonomy_enabled: "autonomy off", max_concurrent_dispatched: "dispatch limit 0" };

function PausedSpans({ spans, asOf }: { spans: SnapshotPausedSpan[]; asOf: string }) {
  return (
    <ul aria-label="Paused" className="space-y-1 text-sm">
      {spans.map(({ field, start, end }) => (
        <li key={`${field}-${start}`} className="rounded border border-dashed px-3 py-2 wrap-anywhere">
          Paused · {PAUSED[field] ?? field.replaceAll("_", " ")} · {end === null
            ? <>since {formatServerTime(start)} · still paused at the snapshot ({formatDuration((parseServerTime(asOf).getTime() - parseServerTime(start).getTime()) / 1000)})</>
            : <>{formatServerTime(start)} to {formatServerTime(end)} · {formatDuration((parseServerTime(end).getTime() - parseServerTime(start).getTime()) / 1000)}</>}
        </li>
      ))}
    </ul>
  );
}

/** A side under the small-sample threshold, or with no item, says little: such a change waits behind Show all. */
const small = (side: SnapshotMarkerSide) => side.small_sample || side.items === 0;

function Changes({ markers }: { markers: Marker[] }) {
  const [all, setAll] = useState(false);
  const shown = all ? markers : markers.filter((marker) => !small(marker.before) && !small(marker.after));
  const hidden = markers.length - markers.filter((marker) => !small(marker.before) && !small(marker.after)).length;
  return (
    <>
      {shown.length > 0 && <ul aria-label="Changes" className="space-y-2"><CampaignChangeComparisons markers={shown} /></ul>}
      {hidden > 0 && (
        <div className="flex flex-wrap items-center gap-2 text-sm text-muted-foreground">
          {!all && <span>{hidden} {hidden === 1 ? "change" : "changes"} with fewer than 5 items on a side {hidden === 1 ? "is" : "are"} hidden.</span>}
          <Button variant="outline" size="sm" className="min-h-11" onClick={() => setAll((value) => !value)}>
            {all ? "Show fewer" : markers.length === 1 ? "Show the change" : `Show all ${markers.length} changes`}
          </Button>
        </div>
      )}
    </>
  );
}

export function CampaignFlow({ snapshot, teamId }: { snapshot: CampaignSnapshot; teamId?: number }) {
  const { flow } = snapshot;
  const audit = teamId === undefined ? null : new URLSearchParams({
    campaignTeam: String(teamId), campaignFrom: snapshot.started_at, campaignTo: snapshot.as_of,
  });
  return (
    <section aria-labelledby="campaign-flow" className={`${panel} min-w-0`}>
      <h4 id="campaign-flow" className="font-semibold">Flow</h4>
      {flow == null ? <p className="text-sm text-muted-foreground">Unknown · flow was not recorded in this snapshot.</p> : (
        <>
          <div className="flex flex-wrap items-baseline justify-between gap-x-3 text-sm">
            <p>{flow.coverage === "unavailable" ? "Unknown" : `${flow.merges} observed merges`} · {flow.coverage} coverage</p>
            {audit && <Link className={anchor} to={`/insights/audit?${audit}#events`}>Audit log for configuration changes</Link>}
          </div>
          {flow.unknown_merges > 0 && (
            <p className="text-sm text-muted-foreground">
              {flow.unknown_merges} {flow.unknown_merges === 1 ? "merge" : "merges"} without a recorded week.
            </p>
          )}
          {flow.unknown_reasons.length > 0 && (
            <p className="text-sm text-muted-foreground wrap-anywhere">{flow.unknown_reasons.join(", ").replaceAll("_", " ")}</p>
          )}
          <Throughput flow={flow} asOf={snapshot.as_of} />
          <h5 className="text-sm font-semibold">Before and after each change</h5>
          {flow.marker_coverage !== "full" && <p className="text-sm text-muted-foreground">Change marker coverage is {flow.marker_coverage}.</p>}
          {flow.markers.length === 0 && <p className="text-sm text-muted-foreground">No configuration changes recorded.</p>}
          <Changes markers={flow.markers} />
          {(flow.paused ?? []).length > 0 && <PausedSpans spans={flow.paused ?? []} asOf={snapshot.as_of} />}
        </>
      )}
    </section>
  );
}
