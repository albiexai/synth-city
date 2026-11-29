import { Link } from "react-router-dom";
import { Bar, BarChart, CartesianGrid, ReferenceLine, XAxis, YAxis } from "recharts";
import { ChartContainer } from "@/components/ui/chart";
import { formatServerTime, parseServerTime } from "@/lib/serverTime";
import type { CampaignSnapshot, SnapshotFlow, SnapshotMarkerSide } from "@/types/factory";
import { formatDuration } from "../../auditSummary";
import { anchor, panel } from "../styles";

const WEEK_MS = 7 * 24 * 60 * 60 * 1000;
const weekLabel = (time: number) => new Intl.DateTimeFormat(undefined, {
  day: "numeric", month: "short", timeZone: "UTC",
}).format(time);
const chartConfig = { merges: { label: "Merges", color: "hsl(var(--chart-1))" } };

function Throughput({ flow }: { flow: SnapshotFlow }) {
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
          </BarChart>
        </ChartContainer>
        {flow.markers.length > 0 && <figcaption className="text-xs text-muted-foreground">Dashed lines mark configuration changes.</figcaption>}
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

export function CampaignChangeComparisons({ markers }: { markers: SnapshotFlow["markers"] }) {
  return markers.map(({ at, source, fields, before, after, straddling, unknown }) => (
    <div key={`${at}-${source}-${fields.join()}`} className="space-y-2 rounded border p-3 text-sm">
      <h6 className="font-medium wrap-anywhere">{fields.join(", ").replaceAll("_", " ")}</h6>
      <p className="text-xs text-muted-foreground">{formatServerTime(at)} · Median item time</p>
      <dl className="grid grid-cols-2 gap-2">
        <Comparison label="Before" side={before} />
        <Comparison label="After" side={after} />
      </dl>
      <p className="text-xs text-muted-foreground">Excluded {straddling} across the change and {unknown} with unknown time.</p>
    </div>
  ));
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
          <Throughput flow={flow} />
          <h5 className="text-sm font-semibold">Before and after each change</h5>
          {flow.marker_coverage !== "full" && <p className="text-sm text-muted-foreground">Change marker coverage is {flow.marker_coverage}.</p>}
          {flow.markers.length === 0 && <p className="text-sm text-muted-foreground">No configuration changes recorded.</p>}
          <CampaignChangeComparisons markers={flow.markers} />
        </>
      )}
    </section>
  );
}
