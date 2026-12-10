import { Fragment, useId } from "react";
import { Link } from "react-router-dom";
import type { HealthCoverage, SnapshotTimeWent, TimeWentStage } from "@/types/factory";
import { actorText, type ActorLabels } from "../../actorNames";
import { formatDuration } from "../../auditSummary";
import { anchor } from "../styles";
import { formatPercent } from "./campaignFormat";
import { Section } from "./SectionShell";

const GROUPS = [
  { key: "waiting", label: "Waiting on someone", color: "bg-amber-500 dark:bg-amber-400" },
  { key: "process", label: "Process", color: "bg-sky-600 dark:bg-sky-400" },
  { key: "active", label: "Active", color: "bg-teal-600 dark:bg-teal-400" },
] as const;
const REMAINDER = { label: "Unaccounted", color: "bg-slate-500 dark:bg-slate-400" };
const STAGES: Record<string, string> = {
  dispatch: "Waiting for dispatch",
  effort: "Effort approval",
  ceiling: "Scope ceiling",
  required_check: "Required checks",
  provider_blocked: "Provider wait",
  approval_request: "Preparing approval request",
};
const ACTORS: Record<string, string> = { dispatch: "Synth City", owner: "Owner", unknown: "Unknown" };

function words(value: string) {
  return value.replaceAll("_", " ");
}

function sentence(value: string) {
  return value.charAt(0).toUpperCase() + words(value.slice(1));
}

function actorLabel(actor: string, labels?: ActorLabels) {
  return ACTORS[actor] ?? (/^[a-z_]+$/.test(actor) ? sentence(actor) : actorText(actor, labels));
}

function stageLabel(row: TimeWentStage, labels?: ActorLabels) {
  if (row.stage === "decision") {
    return row.actor === "unknown" ? "Decision wait" : `${actorLabel(row.actor, labels)} decisions`;
  }
  return STAGES[row.stage] ?? sentence(row.stage);
}

function duration(seconds: number) {
  return seconds === 0 ? "0 s" : formatDuration(seconds);
}

function timeLabel(seconds: number | null, coverage: HealthCoverage) {
  if (seconds === null || coverage === "unavailable") return "Unknown";
  if (coverage === "partial") return seconds === 0 ? "Partial · no time recorded" : `${duration(seconds)} (partial)`;
  return duration(seconds);
}

// #1563: the totals are sums over the timed items, so each one also shows its average per item, which a reader can't
// take for calendar time. An unknown total has no average, and a partial one stays a lower bound.
function perItem(seconds: number | null, coverage: HealthCoverage, items: number) {
  if (seconds === null || coverage === "unavailable" || items <= 0 || (coverage === "partial" && seconds === 0)) return null;
  const average = `${duration(seconds / items)} per item`;
  return coverage === "partial" ? `${average} (partial)` : average;
}

function share(seconds: number | null, total: number | null) {
  if (seconds === null || total === null || total <= 0) return "—";
  return formatPercent(100 * seconds / total);
}

// #2114: a table share is taken against the recorded total, also when that total is partial, and then it says so: it is a
// partial share of the recorded time, not a bound on the true share. A stage whose own time is unknown still has no share.
function tableShare(seconds: number | null, coverage: HealthCoverage, total: number | null, totalCoverage: HealthCoverage) {
  const value = share(coverage === "unavailable" ? null : seconds, totalCoverage === "unavailable" ? null : total);
  return value !== "—" && (coverage !== "full" || totalCoverage !== "full") ? `${value} (partial)` : value;
}

function Swatch({ color }: { color: string }) {
  return <span aria-hidden="true" className={`mr-1.5 inline-block size-2.5 shrink-0 rounded-sm ${color}`} />;
}

function TimeBreakdown({ time, labels }: { time: SnapshotTimeWent; labels?: ActorLabels }) {
  const groups = GROUPS.map((group) => {
    const coverage = time.coverage === "unavailable" ? time.coverage : time.group_coverage?.[group.key] ?? time.coverage;
    const seconds = coverage === "unavailable" ? null : time.groups[group.key] ?? null;
    const stages = time.stages.filter((row) => row.group === group.key).map((row) => ({
      ...row,
      seconds: seconds === null || row.coverage === "unavailable" ? null : row.share_seconds,
    }));
    return { ...group, coverage, seconds, stages, average: perItem(seconds, coverage, time.items) };
  });
  const total = time.coverage === "unavailable" ? null : time.total_seconds;
  const remainder = { ...REMAINDER, seconds: total === null ? null : time.unaccounted_seconds, coverage: "full" as const };
  // #1845: why the unaccounted time is unaccounted (#1564), largest first. Never a stage: no bar, share or average.
  const reasons = total === null ? [] : Object.entries(time.unaccounted_by_reason ?? {})
    .sort(([a, x], [b, y]) => y - x || a.localeCompare(b));
  const segments = [...groups, remainder];
  const plotted = segments.reduce((sum, segment) => sum + (segment.seconds ?? 0), 0);
  const exactTotal = time.coverage === "full" ? total : null;
  const maxStage = groups.reduce((max, group) => group.stages.reduce(
    (longest, row) => Math.max(longest, row.seconds ?? 0), max,
  ), 0);

  return (
    <>
      {total !== null && <figure className="space-y-2">
        <ul className="flex flex-wrap gap-x-4 gap-y-1 text-sm">
          {segments.map(({ label, color, seconds, coverage }) => {
            const average = perItem(seconds, coverage, time.items);
            return (
              <li key={label}><Swatch color={color} /><strong>{label}</strong> {timeLabel(seconds, coverage)}
                {exactTotal !== null && exactTotal > 0 && coverage === "full" && seconds !== null
                  && <span className="text-muted-foreground"> · {share(seconds, exactTotal)}</span>}
                {average && <span className="text-muted-foreground"> · {average}</span>}
              </li>
            );
          })}
        </ul>
        {total > 0 && plotted > 0 && (
          <div role="img" aria-label="Recorded item time by group" className="flex h-3 overflow-hidden rounded bg-muted">
            {segments.map(({ label, color, seconds }) => seconds !== null && seconds > 0 && (
              <span key={label} className={`shrink-0 ${color}`} style={{ width: `${100 * seconds / total}%` }} />
            ))}
          </div>
        )}
        {plotted > 0 && total - plotted > 0.001 && (
          <figcaption className="text-xs text-muted-foreground">The unfilled part of the bar has unavailable stage attribution.</figcaption>
        )}
      </figure>}
      <table className="w-full table-fixed text-sm [&_td]:align-top [&_th]:align-top">
        <caption className="pb-2 text-left text-xs text-muted-foreground">Times are summed across items. Stage bars share one scale across groups.</caption>
        <thead>
          <tr className="border-b text-xs text-muted-foreground">
            <th scope="col" className="w-[34%] pb-2 pr-2 text-left sm:w-[23%]">Stage</th>
            <th scope="col" className="hidden w-[23%] pb-2 pr-2 text-left sm:table-cell">Who had to act</th>
            <th scope="col" aria-hidden="true" className="w-[13%] pb-2 pr-2 sm:w-[15%]"><span className="sr-only">Time, drawn</span></th>
            <th scope="col" className="w-[30%] pb-2 pr-2 text-right sm:w-[16%]">Time</th>
            <th scope="col" className="hidden w-[13%] pb-2 pr-2 text-right sm:table-cell">Share</th>
            <th scope="col" className="w-[23%] pb-2 text-right wrap-anywhere sm:w-[10%]">Attempts</th>
          </tr>
        </thead>
        {groups.map(({ key, label, color, seconds, coverage, stages, average }) => (
          <tbody key={key}>
            <tr className="bg-muted/50">
              <th scope="rowgroup" colSpan={6} className="px-2 py-1.5 text-left">
                <Swatch color={color} />{label}<span className="ml-2 font-normal text-muted-foreground">
                  {timeLabel(seconds, coverage)}{average && ` · ${average}`}
                </span>
              </th>
            </tr>
            {stages.map((row) => (
              <Fragment key={JSON.stringify([row.stage, row.actor])}>
                <tr className="wrap-anywhere sm:border-b">
                  <th scope="row" className="py-1.5 pr-2 text-left font-medium">{stageLabel(row, labels)}</th>
                  <td className="hidden py-1.5 pr-2 text-muted-foreground sm:table-cell">{actorLabel(row.actor, labels)}</td>
                  <td aria-hidden="true" className="py-3 pr-2">
                    {row.seconds !== null && row.seconds > 0 && (
                      <span className={`block h-2 rounded-sm ${color}`} style={{ width: `${100 * row.seconds / maxStage}%` }} />
                    )}
                  </td>
                  <td className="py-1.5 pr-2 text-right tabular-nums">{timeLabel(row.seconds, row.coverage)}</td>
                  <td className="hidden py-1.5 pr-2 text-right tabular-nums whitespace-nowrap sm:table-cell">{tableShare(row.seconds, row.coverage, total, time.coverage)}</td>
                  <td className="py-1.5 text-right tabular-nums">{row.attempts}</td>
                </tr>
                <tr className="border-b sm:hidden">
                  <td colSpan={6} className="pb-1.5 text-xs text-muted-foreground wrap-anywhere">{actorLabel(row.actor, labels)}</td>
                </tr>
              </Fragment>
            ))}
          </tbody>
        ))}
        <tfoot>
          <tr>
            <th scope="row" className="py-1.5 pr-2 text-left font-medium wrap-anywhere">{REMAINDER.label}</th>
            <td className="hidden sm:table-cell" />
            <td />
            <td className="py-1.5 pr-2 text-right tabular-nums">{timeLabel(remainder.seconds, remainder.coverage)}</td>
            <td className="hidden py-1.5 pr-2 text-right tabular-nums whitespace-nowrap sm:table-cell">{tableShare(remainder.seconds, remainder.coverage, total, time.coverage)}</td>
            <td className="py-1.5 text-right">—</td>
          </tr>
          {reasons.map(([reason, seconds]) => (
            <tr key={reason} className="text-xs text-muted-foreground">
              <th scope="row" className="py-1 pl-4 pr-2 text-left font-normal wrap-anywhere">{sentence(reason)}</th>
              <td className="hidden sm:table-cell" />
              <td />
              <td className="py-1 pr-2 text-right tabular-nums">{duration(seconds)}</td>
              <td className="hidden sm:table-cell" />
              <td />
            </tr>
          ))}
        </tfoot>
      </table>
    </>
  );
}

export function CampaignTimeWent({ time, labels }: { time?: SnapshotTimeWent | null; labels?: ActorLabels }) {
  const heading = useId();
  const total = time?.total_seconds;
  const known = total != null && time?.coverage !== "unavailable";
  return (
    <Section id={heading} title="Where the time went" summary={<Link className={anchor} to="/insights/audit">Audit log</Link>}>
      {known && time ? (
        <p className="text-sm text-muted-foreground">
          {duration(total)} of recorded item time, summed across {time.items} {time.items === 1 ? "item" : "items"}
          {time.items > 0 && ` · ${duration(total / time.items)} per item on average`}
          {" · "}{time.attempts} {time.attempts === 1 ? "attempt" : "attempts"}
        </p>
      ) : (
        <p className="text-sm text-muted-foreground">Unknown · {time ? "no item time was recorded" : "the snapshot has no item time breakdown"}.</p>
      )}
      {time && time.coverage !== "full" && (
        <p className="text-sm text-muted-foreground wrap-anywhere">
          {time.coverage === "partial" && "Partial coverage."}
          {time.unknown_items > 0 && ` ${time.unknown_items} ${time.unknown_items === 1 ? "item has" : "items have"} unknown time.`}
          {time.unknown_reasons.length > 0 && ` ${time.unknown_reasons.map(sentence).join(" · ")}.`}
        </p>
      )}
      {time && <TimeBreakdown time={time} labels={labels} />}
      {time && time.stages.some((row) => row.stage === "review") && (
        <p className="text-sm text-muted-foreground">
          {time.changes_required == null
            ? "Changes required in review: unknown, not counted in this snapshot."
            : `Review asked for changes ${time.changes_required} ${time.changes_required === 1 ? "time" : "times"} in ${time.attempts} ${time.attempts === 1 ? "attempt" : "attempts"}.`}
        </p>
      )}
    </Section>
  );
}
